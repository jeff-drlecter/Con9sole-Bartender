"""Durable per-prompt intent; deliberately outside formal plan/outcome queries."""
from __future__ import annotations

import copy
import hashlib
import math

from core.squad_modes import PLAN_MODES


def valid_interest_mode(game, mode):
    return mode is None or isinstance(mode, str) and mode in PLAN_MODES.get(game, ())


def valid_context(mode, focus, needed):
    if needed is not None and (not mode or type(needed) is not int or not 1 <= needed <= 99):
        return False
    if focus is None:
        return True
    if not mode or not isinstance(focus, str):
        return False
    if focus == '不開麥':
        return True
    focus = focus.removesuffix(' · 不開麥')
    if focus == '希望有人帶領':
        return True
    detail = focus.removesuffix(' · 希望有人帶領')
    return (mode == 'Clubs 球會' and detail == '守門員'
            or mode == '積分聯賽' and detail in ('銅牌', '銀牌', '金牌', '白金', '鑽石', '大師', '頂獵'))


def validate_interests(state):
    rows = state.get('interests', {})
    if not isinstance(rows, dict):
        raise ValueError('Invalid squad interests; original file preserved')
    for key, row in rows.items():
        if (not isinstance(row, dict) or row.get('id') != key
                or row.get('status') not in {'posting', 'open', 'converting', 'converted', 'expired'}
                or any(type(row.get(field)) is not int or row[field] <= 0
                       for field in ('guild', 'channel', 'owner', 'prompt', 'expires'))
                or not isinstance(row.get('game'), str) or not row['game'].strip()
                or not valid_context(row.get('mode'), row.get('focus'), row.get('needed'))
                # Existing cards may predate modes or a later change in presets.
                or 'mode' in row and (not isinstance(row['mode'], str) or not row['mode'].strip()
                                      or len(row['mode']) > 80)
                or not isinstance(row.get('members'), list)
                or any(type(uid) is not int or uid <= 0 or uid == row['owner'] for uid in row['members'])
                or len(set(row['members'])) != len(row['members'])
                or type(row.get('revision')) is not int or row['revision'] < 0
                or type(row.get('created_at')) not in (int, float) or not math.isfinite(row['created_at'])
                or row.get('message') is not None and (type(row['message']) is not int or row['message'] <= 0)):
            raise ValueError('Invalid squad interest state; original file preserved')
        if row['status'] in {'open', 'converting', 'converted'} and not row.get('message'):
            raise ValueError('Missing squad interest card; original file preserved')
        if row['status'] == 'converting':
            plan = row.get('pending')
            if (not isinstance(plan, dict) or plan.get('id') != key
                    or any(plan.get(field) != row[field] for field in ('guild', 'channel', 'owner', 'message', 'game'))
                    or plan.get('status') != 'open' or plan.get('members') != []
                    or type(plan.get('start')) is not int or not 0 < plan['start'] < row['expires']
                    or type(plan.get('party')) is not int or not 1 <= plan['party'] <= 99
                    or not isinstance(plan.get('mode'), str)
                    or plan.get('capacity') is not None and (type(plan['capacity']) is not int
                        or not plan['party'] < plan['capacity'] <= plan['party'] + 99)
                    or any(plan.get(field) for field in ('assembly', 'delivery', 'voice', 'reminders'))):
                raise ValueError('Invalid interest conversion; original file preserved')
        if row['status'] == 'converted' and key not in state['plans']:
            raise ValueError('Missing converted plan; original file preserved')


class InterestState:
    """Mixin for PlanBook: one atomic file for intent and its eventual formal plan."""
    def interest(self, key):
        with self.lock:
            return copy.deepcopy(self.state.get('interests', {}).get(key))

    def interests(self, *, statuses=None, dirty_only=False):
        with self.lock:
            return [copy.deepcopy(row) for row in self.state.get('interests', {}).values()
                    if (statuses is None or row['status'] in statuses) and (not dirty_only or row.get('dirty'))]

    def begin_interest(self, *, guild, channel, owner, prompt, game, mode=None, analytics_test=False,
                       focus=None, needed=None):
        from features.squad_plans import tonight_end
        if not valid_interest_mode(game, mode) or not valid_context(mode, focus, needed):
            raise ValueError('請重新選擇本遊戲的玩法。')
        with self.lock:
            key = hashlib.sha256(f'{guild}:{channel}:{owner}:{prompt}'.encode()).hexdigest()[:32]
            old = self.interest(key)
            if old:
                return old, False
            state = copy.deepcopy(self.state)
            row = dict(id=key, guild=guild, channel=channel, owner=owner, prompt=prompt, game=game,
                status='posting', message=None, members=[], revision=0, dirty=False,
                created_at=self.clock(), expires=tonight_end(self.clock()), analytics_test=bool(analytics_test))
            if mode is not None:
                row['mode'] = mode
            if focus:
                row['focus'] = focus
            if needed:
                row['needed'] = needed
            state.setdefault('interests', {})[key] = row
            self._write(state)  # Reserve before send; an uncertain send is never repeated.
            return copy.deepcopy(row), True

    def publish_interest(self, key, message):
        with self.lock:
            state = copy.deepcopy(self.state)
            row = state['interests'][key]
            if row['status'] != 'posting' or row['message'] is not None:
                raise ValueError('意向卡已處理。')
            row.update(message=message, status='expired' if self.clock() >= row['expires'] else 'open')
            row['dirty'] = row['status'] == 'expired'
            self._write(state)

    def _active_interest(self, state, key):
        row = state.get('interests', {}).get(key)
        if not row or row['status'] != 'open' or self.clock() >= row['expires']:
            raise ValueError('此意向卡已結束或正在轉為約局，請查看原卡。')
        return row

    def respond_interest(self, key, actor, *, join):
        with self.lock:
            state = copy.deepcopy(self.state)
            row = self._active_interest(state, key)
            if actor == row['owner']:
                raise ValueError('發起人已計入人數；有人表態後可設定時間。')
            present = actor in row['members']
            if present != join:
                if join:
                    row['members'].append(actor)
                else:
                    row['members'].remove(actor)
                row.update(revision=row['revision'] + 1, dirty=True)
                self._write(state)
            return copy.deepcopy(row)

    def reserve_interest_plan(self, key, actor, revision, changes, *, owner_label=None, recruit_rank=None):
        with self.lock:
            state = copy.deepcopy(self.state)
            row = self._active_interest(state, key)
            if actor != row['owner']:
                raise ValueError('只有原發起人可以設定時間。')
            if row['revision'] != revision or not row['members']:
                raise ValueError('興趣人數已改變；請重新設定時間及確認。')
            if changes['start'] >= row['expires']:
                raise ValueError('此意向卡只約今晚；請選截止前的時間，或另開約局。')
            plan = self._prepare_plan(guild=row['guild'], channel=row['channel'], owner=row['owner'],
                game=row['game'], mode=changes['mode'], start=changes['start'], party=changes['party'],
                capacity=changes['capacity'], owner_label=owner_label, analytics_test=row['analytics_test'])
            plan.update(id=key, message=row['message'], status='open')
            if recruit_rank is not None:
                from features.recruit_rank import describe, ladder
                if not describe(recruit_rank, ladder(plan['game'], plan['mode'])):
                    raise ValueError('請重新選擇排位。')
                plan['recruit_rank'] = copy.deepcopy(recruit_rank)
                plan['recruit_scope'] = [plan['game'], plan['mode']]
            row.update(status='converting', pending=plan, dirty=True)
            self._write(state)
            return copy.deepcopy(row)

    def finish_interest_plan(self, key):
        with self.lock:
            state = copy.deepcopy(self.state)
            row = state['interests'][key]
            if row['status'] == 'converted':
                return copy.deepcopy(state['plans'][key])
            if row['status'] != 'converting':
                raise ValueError('意向卡目前無法轉為約局。')
            if self.clock() >= row['pending']['start'] or self.clock() >= row['expires']:
                raise ValueError('設定時間已過，未轉為正式約局；請查看原卡。')
            plan = row.pop('pending')
            if plan.get('recruit_rank'):
                from features.recruit_rank import remember
                remember(state, plan['guild'], plan['owner'], plan['recruit_rank'])
            state['plans'][key] = plan
            row.update(status='converted', dirty=False, members=[])
            self._write(state)
            return copy.deepcopy(plan)

    def clean_interest(self, key, revision, *, unavailable=None):
        with self.lock:
            state = copy.deepcopy(self.state)
            row = state['interests'][key]
            if row['revision'] == revision:
                row['dirty'] = False
                if unavailable:
                    row['unavailable'] = unavailable
                self._write(state)

    def pending_interest_count(self, guild, owner):
        # A reserved conversion owns a slot until completed or expired, including lost responses.
        return sum(row['guild'] == guild and row['owner'] == owner and row['status'] == 'converting'
                   for row in self.state.get('interests', {}).values())

    def expire_interests(self):
        with self.lock:
            def expired(row):
                return (row['status'] in {'open', 'posting', 'converting'}
                        and (self.clock() >= row['expires'] or row['status'] == 'converting'
                             and self.clock() >= row['pending']['start']))
            # No active work: avoid copying or writing the entire book on every tick.
            if not any(expired(row) for row in self.state.get('interests', {}).values()):
                return
            state = copy.deepcopy(self.state)
            for row in state.get('interests', {}).values():
                if expired(row):
                    row.update(status='expired', dirty=bool(row['message']), members=[], revision=row['revision'] + 1)
                    row.pop('pending', None)
            self._write(state)
