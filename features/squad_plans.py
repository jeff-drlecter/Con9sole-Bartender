"""Scheduled squads; declared friends are separate from Discord RSVPs."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from threading import RLock
from pathlib import Path
from zoneinfo import ZoneInfo

from core.json_storage import atomic_write_json
from features import plan_assembly_state as assembly_state
from features.community_directory import public_text, stable_key
from features.community_game import same_game
from features.squad_interest_card_state import InterestState, validate_interests

HK = ZoneInfo('Asia/Hong_Kong')


def tonight_end(now: float) -> int:
    """Exclusive 04:00 Hong Kong boundary; midnight keeps the current night."""
    local = datetime.fromtimestamp(now, HK)
    end = local.replace(hour=4, minute=0, second=0, microsecond=0)
    if local >= end:
        end += timedelta(days=1)
    return int(end.timestamp())


ACTIVE = {'open', 'due', 'gathering', 'live'}
PLAY_STYLES = {'beginner': '🌱 新手友善', 'casual': '☕ 輕鬆玩', 'competitive': '🏆 認真競技'}


def validate_play_style(value):
    if value is not None and (not isinstance(value, str) or value not in PLAY_STYLES):
        raise ValueError('約局風格無效，請重新選擇。')
    return value


COMMUNICATION = {'cantonese': '廣東話', 'mandarin': '國語（普通話）', 'either': '廣東話／國語皆可'}
PREFERENCES = {'text': '文字亦可', 'welcome': '歡迎首次參加', 'ranked': '專注上分', 'mic': '可不開麥'}


def game_detail(game):
    if game in ('EA SPORTS FC', 'FC', 'FC27', 'EA SPORTS FC 27'):
        return '招募位置'
    if game in ('Monster Hunter', 'Monster Hunter Wilds', '魔物獵人'):
        return '任務進度'
    return None


def validate_context(context, game, style):
    """These optional public labels never grant access or change signup rules."""
    if context is None:
        return
    if not isinstance(context, dict) or context.keys() - {'voice', 'tags', 'server', 'detail'}:
        raise ValueError('組隊偏好無效。')
    tags = context.get('tags', [])
    if (not isinstance(tags, list) or any(not isinstance(t, str) or t not in PREFERENCES for t in tags)
            or len(set(tags)) != len(tags)
            or ('voice' in context and (not isinstance(context['voice'], str) or context['voice'] not in COMMUNICATION))):
        raise ValueError('請重新選擇組隊偏好。')
    if 'ranked' in tags and style in ('casual', 'beginner'):
        raise ValueError('「專注上分」與目前風格不符，請先移除其中一項。')
    if 'detail' in context and not game_detail(game):
        raise ValueError('遊戲已變更，請重新填寫組隊偏好。')
    for field in ('server', 'detail'):
        if field in context:
            value = context[field]
            if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff ／/＋+()-]{0,17}', value):
                raise ValueError('請用中英文字、數字、空格或／、＋、-、()，以文字或數字開頭。')


def context_line(plan):
    context = plan.get('team_context')
    if not context:
        return ''
    parts = [COMMUNICATION.get(context.get('voice'))]
    parts.extend(label for key, label in PREFERENCES.items() if key in context.get('tags', []))
    if 'server' in context:
        parts.append(f"伺服器／跨平台：{context['server']}")
    if 'detail' in context:
        parts.append(f"{game_detail(plan['game'])}：{context['detail']}")
    return ' · '.join(filter(None, parts))


def confirmed(plan):
    return [uid for uid in plan['members'] if uid not in plan.get('unconfirmed', [])]


def can_mark_on_time(plan, user, now):
    return bool(plan and plan.get('message') and plan['status'] == 'open'
                and type(plan.get('revision')) is int and plan['revision'] >= 0
                and not plan.get('instant') and now < plan['start']
                and assembly_state.unopened(plan) and not plan['assembly']['due']
                and user != plan['owner'] and user in confirmed(plan)
                and user in plan.get('late', ()))


def deadline(plan):
    return plan['start'] + (6 * 3600 if plan.get('instant') else 2 * 3600)


def linked(plan):
    return bool(plan and plan.get('voice') and plan['status'] in {'gathering', 'live'})


def require_live(plan, expected, actor, now):
    fields = ('id', 'guild', 'channel', 'message', 'owner', 'status', 'voice', 'session', 'revision')
    if (not linked(plan) or actor != plan['owner'] or not plan.get('message')
            or plan['status'] == 'gathering' and now > deadline(plan)
            or any(plan.get(k) != expected.get(k) for k in fields)):
        raise ValueError('本局或名單已變更，請從原卡重新開啟房控。')


def queue_community_room(plan):
    room = plan.get('voice')
    if room and (plan.get('community_key') or plan.get('room_alias')):
        pending = plan.setdefault('community_rooms_pending', [])
        if room not in pending:
            pending.append(room)


def parse_start(value, now=None):
    now = now or datetime.now(HK)
    if now.tzinfo is None:
        raise ValueError('Time must include a timezone')
    now = now.astimezone(HK)
    value = value.strip().replace('：', ':')
    match = re.fullmatch(r'(?:(今晚|今天|今日|明晚|明天|聽日|\d{4}-\d{2}-\d{2})\s*)?(\d{1,2}):?(\d{2})', value)
    if not match:
        tomorrow = now.date() + timedelta(days=1)
        raise ValueError(f'今天只需填時間，例如「2130」或「21:30」。其他日子可填「明天 22:00」或「{tomorrow} 22:00」（香港／台灣時間）。')
    day, hour, minute = match.groups()
    try:
        date = now.date()
        if day in {'明晚', '明天', '聽日'}:
            date += timedelta(days=1)
        elif day and day[0].isdigit():
            date = datetime.strptime(day, '%Y-%m-%d').date()
        start = datetime(date.year, date.month, date.day, int(hour), int(minute), tzinfo=HK)
    except ValueError:
        raise ValueError('日期或時間無效；請用24小時制，例如22:00。') from None
    if start <= now and start.date() == now.date():
        raise ValueError(f'今天 {start:%H:%M} 已到或已過。請選稍後的時間；若想約明天，請填「明天 {start:%H:%M}」。')
    if not now < start <= now + timedelta(days=14):
        raise ValueError('請選未來 14 天內的時間。')
    return int(start.timestamp())


def counts(party, missing):
    try:
        party = int(str(party).strip() or '1')
        missing = None if not str(missing).strip() else int(str(missing).strip())
    except ValueError:
        raise ValueError('人數請填整數。') from None
    if not 1 <= party <= 99 or (missing is not None and not 1 <= missing <= 99):
        raise ValueError('已有人數（包括自己）及尚欠人數，請填1至99。')
    return party, None if missing is None else party + missing


class PlanBook(InterestState):
    def __init__(self, path, clock=time.time):
        self.path, self.clock, self.lock = Path(path), clock, RLock()
        from features.plan_positions import Positions
        self.positions = Positions()
        self.delivery_boot = uuid.uuid4().hex
        # Existing reservations must never be silently replaced with an empty book.
        raw = self.path.read_bytes() if self.path.exists() else None
        state = json.loads(raw) if raw is not None else {'plans': {}, 'schema': 2}
        self.validate_loaded(state)
        self.state = state
        from features.plan_position_store import restore
        restore(self)
        if state.get('schema', 1) < 2:
            backup = self.path.with_suffix(self.path.suffix + '.before-unified-v2')
            if raw is not None and backup.exists() and backup.read_bytes() != raw:
                backup = backup.with_suffix(backup.suffix + '.' + uuid.uuid4().hex)
            if raw is not None and not backup.exists():
                with backup.open('xb') as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
            state = copy.deepcopy(state)
            for p in state['plans'].values():
                if p['status'] == 'started':
                    p['status'] = 'due' if self.clock() <= deadline(p) else 'history'
                p['dirty'] = bool(p.get('message'))
            state['schema'] = 2
            self._write(state)

    @staticmethod
    def validate_loaded(state):
        """Validate and normalise a decoded snapshot in memory, without opening or migrating a store."""
        if not isinstance(state, dict) or not isinstance(state.get('plans'), dict):
            raise ValueError('Invalid squad plan book; original file preserved')
        if type(state.get('schema', 1)) is not int or state.get('schema', 1) not in (1, 2):
            raise ValueError('Unsupported squad plan schema; original file preserved')
        for key, p in state['plans'].items():
            if not isinstance(p, dict) or p.get('id') != key:
                raise ValueError('Invalid squad plan identity; original file preserved')
            for name in ('guild', 'channel', 'owner', 'party'):
                if type(p.get(name)) is not int or p[name] <= 0:
                    raise ValueError('Invalid squad plan fields; original file preserved')
            if type(p.get('start')) not in (int, float) or not math.isfinite(p['start']) or p['start'] <= 0:
                raise ValueError('Invalid squad plan time; original file preserved')
            if (not isinstance(p.get('members'), list)
                    or any(type(uid) is not int or uid <= 0 for uid in p['members'])
                    or len(set(p['members'])) != len(p['members'])
                    or p.get('status') not in ACTIVE | {'posting', 'started', 'history', 'expired', 'ended', 'cancelled'}):
                raise ValueError('Invalid squad plan state; original file preserved')
            if (not isinstance(p.get('game'), str) or not p['game'].strip()
                    or not isinstance(p.get('mode'), str)
                    or p.get('message') is not None and (type(p['message']) is not int or p['message'] <= 0)
                    or p.get('capacity') is not None and (type(p['capacity']) is not int or p['capacity'] <= p['party'])):
                raise ValueError('Invalid squad plan content; original file preserved')
            if 'live_edits' in p and (not isinstance(p['live_edits'], list)
                    or any(not isinstance(edit, dict) for edit in p['live_edits'])):
                raise ValueError('Invalid live edit history; original file preserved')
            if 'room_alias' in p:
                public_text(p['room_alias'], '房名', 50)
            withdrawn = p.get('withdrawn', [])
            if not isinstance(withdrawn, list) or any(type(uid) is not int or uid <= 0 for uid in withdrawn):
                raise ValueError('Invalid squad reminder withdrawals; original file preserved')
            for field in ('late', 'unconfirmed', 'reminders'):
                values = p.get(field, [])
                if not isinstance(values, list) or any(type(uid) is not int or uid not in p['members'] for uid in values):
                    raise ValueError('Invalid squad plan RSVP state; original file preserved')
            closed = p.pop('closed_at_party', None)
            if closed == [p['party'], p.get('revision')] and p.get('live_edits') and not confirmed(p):
                p['capacity'] = p['party']
            if 'assembly' in p:
                assembly_state.validate_assembly(p)
            if 'community_key' in p:
                stable_key(p['community_key'])
            pending = p.get('community_rooms_pending', [])
            if not isinstance(pending, list) or any(type(room) is not int or room <= 0 for room in pending):
                raise ValueError('Invalid pending community room IDs; original file preserved')
            if 'delivery' in p:
                from features.plan_delivery import validate_delivery
                validate_delivery(p)
            validate_play_style(p.get('play_style'))
            # A rolled-back writer can edit a plan while preserving unknown fields.
            # Never reinterpret the old public snapshot or invalidate unrelated plans.
            if ('team_context' in p or 'recruit_rank' in p) and p.get('recruit_scope') != [p['game'], p['mode']]:
                for field in ('team_context', 'recruit_rank', 'recruit_scope'):
                    p.pop(field, None)
            validate_context(p.get('team_context'), p['game'], p.get('play_style'))
        validate_interests(state)

    def _write(self, state, *, selections=None):
        # Schema 2 readers require capacity > party. Keep the last valid target
        # on disk and scope a zero-extra-slots override to this exact revision.
        plans = state['plans'].copy()
        for key, plan in plans.items():
            if plan.get('live_edits') and plan.get('capacity') == plan['party']:
                fallback = next((edit.get('capacity') for edit in reversed(plan['live_edits'])
                                 if edit.get('capacity') != plan['party']), None)
                plans[key] = dict(plan, capacity=fallback, closed_at_party=[plan['party'], plan['revision']])
        from features.plan_position_store import commit
        commit(self, state, plans, selections, atomic_write_json)

    def get(self, key):
        with self.lock:
            return copy.deepcopy(self.state['plans'].get(key))

    def all(self):
        with self.lock:
            return copy.deepcopy(list(self.state['plans'].values()))

    def _recent_scheduled_starts(self, guild, now):
        since = datetime.combine(now.date() - timedelta(days=29), datetime.min.time(), HK).timestamp()
        cutoff = now.timestamp()
        with self.lock:
            for plan in self.state['plans'].values():
                if (plan['guild'] == guild and plan.get('message') and not plan.get('instant')
                        and not any(plan.get(flag) for flag in ('analytics_test', 'test', 'is_test'))
                        and plan['status'] not in {'posting', 'cancelled'}
                        and since <= plan['start'] <= cutoff):
                    yield plan, datetime.fromtimestamp(plan['start'], HK)

    @staticmethod
    def _frequent(groups):
        # One vote per local calendar day. Break ties by recency, then stable key.
        return sorted((key for key, days in groups.items() if len(days) >= 2),
                      key=lambda key: (-len(groups[key]), -max(groups[key]).toordinal(), key))

    def frequent_channels(self, guild, owner, eligible):
        days = defaultdict(set)
        for plan, local in self._recent_scheduled_starts(guild, datetime.fromtimestamp(self.clock(), HK)):
            if plan['owner'] == owner and plan['channel'] in eligible:
                days[plan['channel']].add(local.date())
        return self._frequent(days)[:3]

    def start_suggestions(self, guild, channel, owner, *, game=''):
        now = datetime.fromtimestamp(self.clock(), HK)
        times, setups = defaultdict(set), defaultdict(set)
        for plan, local in self._recent_scheduled_starts(guild, now):
            if plan['channel'] != channel:
                continue
            times[(local.hour, local.minute)].add(local.date())
            if plan['owner'] == owner and plan['mode'] and (not game or plan['game'] == game):
                setups[(plan['game'], plan['mode'])].add(local.date())

        starts = []
        for hour, minute in self._frequent(times)[:3]:
            start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            starts.append(start if start > now else start + timedelta(days=1))
        personal = self._frequent(setups)
        return starts, personal[0] if personal else None

    def create(self, *, guild, channel, owner, game, mode, start, party, capacity, instant=False,
               analytics_test=False, delivery_options=None, owner_label=None, assembly_host=None, community_key=None,
               play_style=None, team_context=None):
        with self.lock:
            plan = self._prepare_plan(
                guild=guild, channel=channel, owner=owner, game=game, mode=mode, start=start,
                party=party, capacity=capacity, instant=instant, analytics_test=analytics_test,
                delivery_options=delivery_options, owner_label=owner_label, assembly_host=assembly_host,
                community_key=community_key, play_style=play_style, team_context=team_context,
            )
            state = copy.deepcopy(self.state)
            state['plans'][plan['id']] = plan
            self._write(state)
            return copy.deepcopy(plan)

    def _prepare_plan(self, *, guild, channel, owner, game, mode, start, party, capacity, instant=False,
               analytics_test=False, delivery_options=None, owner_label=None, assembly_host=None, community_key=None,
               play_style=None, team_context=None):
        validate_play_style(play_style)
        validate_context(team_context, game, play_style)
        if instant:
            start = int(self.clock())
        self._validate(start, party, capacity, instant=instant)
        if not instant and sum(p['guild'] == guild and p['owner'] == owner and p['status'] in {'posting', 'open'} and p['start'] > self.clock()
               for p in self.state['plans'].values()) + self.pending_interest_count(guild, owner) >= 3:
            raise ValueError('你已有3個尚未開始的約局，請先修改或取消舊約局。')
        if instant and any(p['guild'] == guild and p['owner'] == owner
                and p['status'] in ACTIVE | {'posting'} and p['start'] <= self.clock()
                and (p['status'] == 'live' or self.clock() <= deadline(p)) for p in self.state['plans'].values()):
            raise ValueError('你已有正在召集的約局，請先從「我的約局」繼續或取消。')
        key = uuid.uuid4().hex
        plan = dict(id=key, guild=guild, channel=channel, owner=owner,
                    game=game, mode=mode, start=start, party=party,
                    capacity=capacity, members=[], status='posting', message=None, dirty=False,
                    instant=instant, late=[], unconfirmed=[], reminders=[], withdrawn=[], revision=0)
        if not instant and assembly_host is not None:
            plan['assembly'] = assembly_state.new_assembly(assembly_host)
        if owner_label:
            plan['owner_label'] = owner_label
        if community_key is not None:
            plan['community_key'] = stable_key(community_key)
        if play_style is not None:
            plan['play_style'] = play_style
        if team_context:
            plan['team_context'] = copy.deepcopy(team_context)
            plan['recruit_scope'] = [game, mode]
        plan.update(created_at=self.clock(), analytics_test=bool(analytics_test), origin='instant' if instant else 'scheduled')
        if delivery_options is not None:
            from features.plan_delivery import options, new_delivery
            validated = options(party, capacity, instant=instant,
                minimum=delivery_options['minimum'], auto=delivery_options['auto_event'],
                notices=delivery_options['host_notices'])
            plan['delivery'] = new_delivery(validated)
        return plan

    def publish(self, key, message, *, recruit_rank=None):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'][key]
            if recruit_rank is not None:
                from features.recruit_rank import describe, ladder, remember
                if (p['status'] != 'posting' or p.get('message') or type(message) is not int or message <= 0
                        or not describe(recruit_rank, ladder(p['game'], p['mode']))):
                    raise ValueError('排位或招募狀態已變更。')
                p['recruit_rank'] = copy.deepcopy(recruit_rank)
                p['recruit_scope'] = [p['game'], p['mode']]
                remember(state, p['guild'], p['owner'], p['recruit_rank'])
            p.update(message=message, status='due' if p['start'] <= self.clock() else 'open')
            self._write(state)

    def _validate(self, start, party, capacity, *, instant=False):
        if not instant and not self.clock() < start <= self.clock() + 14 * 86400:
            raise ValueError('請選未來14日內的時間。')
        if not 1 <= party <= 99 or (capacity is not None and not party < capacity <= party + 99):
            raise ValueError('人數無效。')

    def act(self, key, user, action, *, admin=False, changes=None, generation=None):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'].get(key)
            if p is None or p['status'] not in ACTIVE or (p['status'] != 'live' and self.clock() > deadline(p)):
                raise ValueError('此約局已結束，請重新約一局。')
            if generation is not None:
                assembly_state.occurrence(p, generation)
            p.setdefault('late', [])
            p.setdefault('unconfirmed', [])
            p.setdefault('reminders', [])
            p.setdefault('withdrawn', [])
            if action in {'edit', 'cancel'}:
                if p['status'] == 'live':
                    raise ValueError('本局已在進行中；請從語音房管理目前場次。')
                if user != p['owner'] and not (action == 'cancel' and admin):
                    raise ValueError('只有發起人可以修改；管理員可以取消。')
                if action == 'cancel':
                    queue_community_room(p)
                    p['status'] = 'cancelled'
                    if 'assembly' in p:
                        assembly_state.close(p['assembly'])
                else:
                    if set(changes or {}) != {'game', 'mode', 'start', 'party', 'capacity'}:
                        raise ValueError('約局資料不完整。')
                    instant = p.get('instant', False) and changes['start'] == p['start']
                    self._validate(changes['start'], changes['party'], changes['capacity'], instant=changes['start'] == p['start'])
                    material = any(changes[k] != p[k] for k in ('game', 'mode', 'start'))
                    if any(changes[k] != p[k] for k in ('game', 'mode')):
                        p.pop('recruit_rank', None)
                        p.pop('team_context', None)
                        p.pop('recruit_scope', None)
                    if changes['capacity'] is not None and not material and changes['party'] + len(confirmed(p)) > changes['capacity']:
                        raise ValueError('目標人數不可少於現有參加人數。')
                    if material:
                        queue_community_room(p)
                        if changes['game'] != p['game'] and not same_game(p['game'], changes['game']):
                            p.pop('community_key', None)
                        p.setdefault('changes', []).append({k: copy.deepcopy(p[k]) for k in ('game', 'mode', 'start', 'members')})
                        p['unconfirmed'] = list(p['members'])
                        p.pop('voice', None)
                        p.pop('session', None)
                        if 'assembly' in p:
                            p['assembly'] = assembly_state.next_occurrence(p['assembly'])
                    if p.get('delivery'):
                        settings = p['delivery']['settings']
                        if settings['minimum'] is not None and settings['minimum'] == p['capacity']:
                            settings['minimum'] = changes['capacity']
                            if settings['minimum'] is None:
                                settings['auto_event'] = False
                        elif changes['capacity'] is not None and settings['minimum'] is not None and settings['minimum'] > changes['capacity']:
                            raise ValueError('最高人數不可少於成局門檻，請先修改成局人數。')
                    p.update(changes)
                    p['instant'] = instant
                    if material or p['status'] != 'gathering':
                        p['status'] = 'due' if p['start'] <= self.clock() else 'open'
            elif action in {'remind_on', 'remind_off'}:
                if user not in confirmed(p):
                    raise ValueError('請先報名或重新確認此約局。')
                if action == 'remind_on':
                    if p['status'] == 'live':
                        raise ValueError('本局已開始；不會補發開局提醒。')
                    p['reminders'] = sorted(set(p['reminders']) | {user})
                    p['withdrawn'] = [uid for uid in p['withdrawn'] if uid != user]
                else:
                    p['reminders'] = [uid for uid in p['reminders'] if uid != user]
                    p['withdrawn'] = sorted(set(p['withdrawn']) | {user})
            elif action in {'join', 'late', 'join_due', 'join_only'}:
                choice = action in {'join_due', 'join_only'}
                if choice and 'assembly' not in p:
                    raise ValueError('此約局未有集合提醒，請從原卡報名。')
                if action == 'join_due':
                    assembly_state.require_future_reminder(p, self.clock())
                if user == p['owner']:
                    raise ValueError('你已計入「已有人數」，無需重複加入。')
                existing = user in p['members'] and user not in p['unconfirmed']
                if choice and existing:
                    assembly_state.set_consent(p['assembly'], user, action == 'join_due')
                    if p != self.state['plans'][key]:
                        self._write(state)
                    return copy.deepcopy(p)
                if existing and ((action == 'late') == (user in p['late'])):
                    raise ValueError('你已加入。')
                if not existing and p['capacity'] is not None and p['party'] + len(confirmed(p)) >= p['capacity']:
                    raise ValueError('此約局已滿人。')
                newly_registered = user not in p['members']
                if newly_registered:
                    p['members'].append(user)
                p['unconfirmed'] = [uid for uid in p['unconfirmed'] if uid != user]
                p['late'] = [uid for uid in p['late'] if uid != user]
                if action == 'late':
                    p['late'].append(user)
                if choice:
                    assembly_state.set_consent(p['assembly'], user, action == 'join_due')
                from features.plan_delivery import record_join
                record_join(p, user, new=newly_registered, clock=self.clock(), boot=self.delivery_boot)
            elif action == 'leave':
                if user not in p['members']:
                    raise ValueError('你尚未按卡加入；發起人可修改原有隊伍人數。')
                p['members'].remove(user)
                if 'assembly' in p:
                    assembly_state.remove_member(p['assembly'], user)
                p['reminders'] = [uid for uid in p['reminders'] if uid != user]
                p['withdrawn'] = sorted(set(p['withdrawn']) | {user})
                p['late'] = [uid for uid in p['late'] if uid != user]
                p['unconfirmed'] = [uid for uid in p['unconfirmed'] if uid != user]
            else:
                raise ValueError('Unknown action')
            p['dirty'] = True
            p['revision'] = p.get('revision', 0) + 1
            self._write(state)
            return copy.deepcopy(p)

    def mark_on_time(self, checked, user):
        """Change only an existing RSVP. Never join, release a slot or change consent."""
        with self.lock:
            key = checked['id']
            state = copy.deepcopy(self.state)
            p = state['plans'].get(key)
            fields = ('guild', 'channel', 'message', 'owner', 'game', 'mode', 'start', 'revision')
            now = self.clock()
            if (not can_mark_on_time(checked, user, now) or not can_mark_on_time(p, user, now)
                    or any(p.get(k) != checked.get(k) for k in fields)):
                raise ValueError('約局或報名已變更，請從原卡重新開啟名單。')
            assembly_state.occurrence(p, checked['assembly']['generation'])
            # Due reminder preferences can change without a revision bump.
            p['late'] = [uid for uid in p['late'] if uid != user]
            p.update(dirty=True, revision=p['revision'] + 1)
            self._write(state)
            return copy.deepcopy(p)

    def assembly_action(self, key, user, action, generation):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'].get(key)
            if not p:
                raise ValueError('找不到此約局。')
            assembly_state.apply_action(p, user, action, generation, self.clock(), deadline(p))
            if p != self.state['plans'][key]:
                if action in {'wait', 'nudge', 'host_on', 'host_off'}:
                    p.update(dirty=True, revision=p.get('revision', 0) + 1)
                self._write(state)
            return copy.deepcopy(p)

    def assembly_receipt(self, key, generation, kind, expected, new, **fields):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'].get(key)
            if not p or type(generation) is not int or p.get('assembly', {}).get('generation') != generation:
                return False
            if not assembly_state.transition(p, kind, expected, new, fields, self.clock(), deadline(p)):
                return False
            self._write(state)
            return True

    def assembly_retire_done(self, key, message_id):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'].get(key)
            retired = p.get('assembly', {}).get('retired', []) if p else []
            if type(message_id) is not int or message_id not in retired:
                return False
            retired.remove(message_id)
            self._write(state)
            return True

    def delivery_settings(self, key, user, settings, *, expected_revision):
        from features.plan_delivery import options, new_delivery
        with self.lock:
            p = self.get(key)
            if not p or p['owner'] != user or p['status'] not in {'open', 'due', 'gathering', 'live'}:
                raise ValueError('只有發起人可修改目前約局設定。')
            if p.get('revision', 0) != expected_revision:
                raise ValueError('約局已更新，請重新開啟設定。')
            validated = options(p['party'], p['capacity'], instant=p.get('instant', False),
                minimum=settings['minimum'], auto=settings['auto_event'], notices=settings['host_notices'])
            if 'delivery' not in p:
                p['delivery'] = new_delivery(validated)
                p['delivery']['seen'] = list(p['members'])
            d = p['delivery']
            d['settings'] = validated
            if not validated['host_notices']:
                for item in d['notices']:
                    if item['state'] == 'queued':
                        item['state'] = 'skipped_disabled'
            p.update(dirty=True, revision=p.get('revision', 0) + 1)
            state = copy.deepcopy(self.state); state['plans'][key] = p; self._write(state)
            return copy.deepcopy(p)

    def set_reminder(self,key,user,enabled,*,expected_revision):
        with self.lock:
            p=self.get(key)
            if p['revision']!=expected_revision: raise ValueError('revision_changed')
            if enabled:return self.act(key,user,'remind_on')
            if user not in p['members']:raise ValueError('not_registered')
            p['reminders']=[u for u in p.get('reminders',[]) if u!=user]
            p['withdrawn']=sorted(set(p.get('withdrawn',[]))|{user})
            p['revision']+=1
            state=copy.deepcopy(self.state);state['plans'][key]=p;self._write(state)
            return p

    def availability(self,key,value):
        with self.lock:
            state=copy.deepcopy(self.state);p=state['plans'][key]
            p['availability']=value
            if value in {'card_deleted','denied','unknown_result'}:p['dirty']=False
            self._write(state)

    def clean(self, key, revision=None):
        with self.lock:
            if revision is not None and self.state['plans'][key].get('revision', 0) != revision:
                return
            state = copy.deepcopy(self.state)
            state['plans'][key]['dirty'] = False
            self._write(state)

    def for_voice(self, voice):
        return next((p for p in self.all() if p.get('voice') == voice and p['status'] in {'gathering', 'live'}), None)

    def edit_live(self, expected, actor, *, mode=None, missing=None, alias=None):
        """Change this occurrence in place. Never re-arm delivery or assembly."""
        with self.lock:
            p = self.get(expected['id'])
            require_live(p, expected, actor, self.clock())
            capacity = p['capacity']
            if mode is None:
                mode = p['mode']
            else:
                if mode != p['mode']:
                    mode = public_text(mode, '玩法', 80) if mode.strip() else ''
                available = 99 - len(confirmed(p))
                if missing is not None and (type(missing) is not int or not 0 <= missing <= available):
                    raise ValueError(f'最多再招募 {max(0, available)} 人，或留空表示不限。')
                capacity = None if missing is None else p['party'] + len(confirmed(p)) + missing
            if alias is None:
                alias = p.get('room_alias')
            else:
                alias = public_text(alias, '房名', 50) if alias.strip() else None
            before = dict(mode=p['mode'], capacity=p['capacity'], room_alias=p.get('room_alias'))
            if before == dict(mode=mode, capacity=capacity, room_alias=alias):
                return p
            if p.get('delivery') and capacity is not None:
                settings = p['delivery']['settings']
                if settings['minimum'] is not None and settings['minimum'] > capacity:
                    if (settings['minimum'] != p['capacity']
                            or settings['auto_event'] and p['status'] == 'gathering' and self.clock() < p['start']):
                        raise ValueError('新目標低於成局門檻，請先到「活動／報名提醒」修改成局人數。')
                    before['minimum'] = settings['minimum']
                    settings['minimum'] = capacity
            if mode != p['mode']:
                # A rank / team preference was published for the previous mode only.
                for field in ('recruit_rank', 'team_context', 'recruit_scope'):
                    if field in p:
                        before[field] = p.pop(field)
            if alias != p.get('room_alias') or mode != p['mode'] and not alias:
                queue_community_room(p)
                if alias:
                    p['room_alias'] = alias
                else:
                    p.pop('room_alias', None)
                queue_community_room(p)
            p.setdefault('live_edits', []).append(dict(before, at=self.clock()))
            p.update(mode=mode, capacity=capacity, dirty=True, revision=p.get('revision', 0) + 1)
            state = copy.deepcopy(self.state)
            state['plans'][p['id']] = p
            self._write(state)
            return copy.deepcopy(p)

    def set_community(self, key, user, community_key, *, expected, community_staff=False):
        with self.lock:
            p = self.get(key)
            staff = (community_staff and p and p.get('voice') and p['status'] in {'gathering', 'live'})
            if (not p or (p['owner'] != user and not staff) or p['status'] not in ACTIVE
                    or p['status'] != 'live' and self.clock() > deadline(p)):
                raise ValueError('只有發起人可以修改進行中約局的公會。')
            if any(p.get(k) != expected.get(k) for k in ('owner', 'message', 'channel', 'voice', 'game', 'community_key')):
                raise ValueError('本局已更新，請重新開啟公會選單。')
            if p.get('community_key') == community_key:
                return p
            queue_community_room(p)
            if community_key is None:
                p.pop('community_key', None)
            else:
                p['community_key'] = stable_key(community_key)
                queue_community_room(p)
            p.update(dirty=True, revision=p.get('revision', 0) + 1)
            state = copy.deepcopy(self.state)
            state['plans'][key] = p
            self._write(state)
            return copy.deepcopy(p)

    def community_room_synced(self, key, room, expected):
        with self.lock:
            p = self.get(key)
            if (not p or room not in p.get('community_rooms_pending', [])
                    or any(p.get(k) != expected.get(k) for k in ('voice', 'status', 'community_key', 'room_alias', 'mode'))):
                return
            p['community_rooms_pending'].remove(room)
            if not p['community_rooms_pending']:
                del p['community_rooms_pending']
            state = copy.deepcopy(self.state)
            state['plans'][key] = p
            self._write(state)

    def link_voice(self, key, user, voice):
        with self.lock:
            p = self.get(key)
            if not p or p['owner'] != user or p['status'] not in {'open', 'due', 'gathering'}:
                raise ValueError('只有發起人可為尚未開始的約局連接語音。')
            if self.clock() > deadline(p):
                raise ValueError('此約局已逾時，請重新約一局。')
            other = self.for_voice(voice)
            if other and other['id'] != key:
                raise ValueError('此語音房已連接另一個約局。')
            p.update(voice=voice, status='gathering', dirty=True, revision=p.get('revision', 0) + 1)
            queue_community_room(p)
            if 'assembly' in p:
                p['assembly']['opened'] = True
                if self.clock() >= p['start']:
                    p['assembly']['card_due'] = True
                assembly_state.skip_nudge(p['assembly'])
            p.pop('voice_attempt', None)
            state = copy.deepcopy(self.state)
            state['plans'][key] = p
            self._write(state)
            return p

    def begin_voice_attempt(self, key, user):
        """Unknown channel creation results require review, never blind recreation."""
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'][key]
            if p['owner'] != user or p['status'] not in {'open', 'due', 'gathering'} or self.clock() > deadline(p):
                raise ValueError('此約局已無法開局，請重新開啟原卡。')
            if p.get('voice_attempt'):
                raise ValueError('上次建立語音房的結果尚未確認，請由管理員核對；不會重複建房。')
            p['voice_attempt'] = self.clock()
            self._write(state)

    def sync_session(self, key, voice, session, *, ended=False, footprint=None):
        with self.lock:
            p = self.get(key)
            if not p or p.get('voice') != voice or p['status'] not in {'gathering', 'live'}:
                return None
            if p.get('session') not in (None, session):
                return None
            if p.get('session') == session and p['status'] == 'live' and not ended:
                return p
            p.update(status='ended' if ended else 'live', session=session, dirty=True,
                     revision=p.get('revision', 0) + 1)
            if ended:
                queue_community_room(p)
                if 'assembly' in p:
                    assembly_state.close(p['assembly'])
                p['footprint'] = footprint
            state = copy.deepcopy(self.state)
            state['plans'][key] = p
            self._write(state)
            return p

    def release_voice(self, key):
        with self.lock:
            state = copy.deepcopy(self.state)
            p = state['plans'][key]
            if p['status'] != 'gathering':
                return
            queue_community_room(p)
            p.pop('voice', None)
            p.pop('room_alias', None)
            p.update(status='due' if p['start'] <= self.clock() else 'open', dirty=True,
                     revision=p.get('revision', 0) + 1)
            self._write(state)

    def expire(self):
        with self.lock:
            state = copy.deepcopy(self.state)
            changed = False
            now = self.clock()
            for p in state['plans'].values():
                overdue = now > deadline(p)
                if overdue and 'assembly' in p and not p['assembly'].get('closed'):
                    assembly_state.close(p['assembly'])
                    changed = True
                status = 'expired' if overdue else 'due'
                if p['status'] in {'open', 'due'} and p['start'] <= now and p['status'] != status:
                    p.update(status=status, dirty=True, revision=p.get('revision', 0) + 1)
                    changed = True
                elif ('assembly' in p and p['status'] in {'gathering', 'live'} and p.get('voice')
                        and now >= p['start'] and not p['assembly'].get('card_due')):
                    # The room keeps its status at the RSVP cutoff, but its original card changes controls.
                    p['assembly']['card_due'] = True
                    p.update(dirty=True, revision=p.get('revision', 0) + 1)
                    changed = True
            if changed:
                self._write(state)
            elif not self.positions.unavailable:
                kept = self.positions.retained(state['plans'], now)
                from features.plan_position_store import needs_cleanup
                if needs_cleanup(self.positions, kept, state['plans']):
                    self._write(state)
                else:
                    self.positions.entries = kept


def reminder_recipients(plan):
    """Explicit consent, confirmed for the current revision; old records default off."""
    return set(confirmed(plan)) & set(plan.get('reminders', [])) - set(plan.get('withdrawn', []))


def notification_exclusions(plan):
    return set(plan.get('withdrawn', [])) | set(plan.get('unconfirmed', []))


def public_status(plan):
    """02 read-only summary: no identities, roster, or consent data."""
    return dict(id=plan['id'], status=plan['status'], game=plan['game'], mode=plan['mode'],
                start=plan['start'], registered=len(confirmed(plan)), party=plan['party'],
                capacity=plan['capacity'], attendance=None, revision=plan.get('revision', 0),
                play_style=plan.get('play_style'))
