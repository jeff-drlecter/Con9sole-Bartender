"""Read-only aggregate preflight on the existing machine; never log in a Bot.

No migrations, data writes, credential output, member IDs or private activity details.
A successful inspection is not deployment approval or live account acceptance.
"""
import hashlib
import json
import re
import time
import os
from pathlib import Path
import sqlite3
import sys
from contextlib import closing


def inspect_legacy_activity(root, environ, app_root):
    """Check the running image only while it still loads the retired cog.

    Fly runs the candidate inspection inline with python -c in Docker WORKDIR
    /app, so __file__ would describe neither this script nor the running image.
    Once the running image has no legacy cog, old JSON is archival only.
    """
    cogs = (Path(app_root) / 'cogs').resolve(strict=True)
    if not cogs.is_dir():
        raise ValueError('Running image cog directory unavailable')
    legacy = cogs / 'activity_reminder.py'
    if legacy.is_symlink():
        raise ValueError('Running legacy cog must not be a symlink')
    if not legacy.exists():
        return dict(legacy_activity_state='retired')
    if not legacy.is_file():
        raise ValueError('Running legacy cog unavailable')
    path = Path(environ.get('ACTIVITY_REMINDER_PATH') or root / 'activity_reminders.json').resolve(strict=True)
    path.relative_to(root)
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get('activities'), list) or not isinstance(raw.get('sent_cache'), dict):
        raise ValueError('Invalid legacy activity store')
    slots = 0
    for activity in raw['activities']:
        if not isinstance(activity, dict) or not isinstance(activity.get('schedules'), list):
            raise ValueError('Invalid legacy activity schedules')
        if any(not isinstance(slot, dict) for slot in activity['schedules']):
            raise ValueError('Invalid legacy activity schedule')
        slots += len(activity['schedules'])
    return dict(legacy_activity_state='checked_read_only',
                legacy_activity_records=len(raw['activities']), legacy_activity_slots=slots)


def quiet_instant(key, plan, now):
    """Only untouched instant cards with one host and no scheduled work can resume."""
    required = set('id guild channel owner game mode start party capacity members status message '
                   'dirty instant late unconfirmed reminders withdrawn revision created_at '
                   'analytics_test origin delivery'.split())
    # Future plan features must explicitly opt in after a restart review.
    if not required <= plan.keys() <= required | {'owner_label', 'play_style'}:
        return False
    if not (isinstance(key, str) and re.fullmatch('[0-9a-f]{32}', key) and key == plan['id']
            and all(type(plan[k]) is int and plan[k] > 0 for k in ('guild', 'owner', 'channel', 'message', 'party'))
            and plan['party'] == 1 and plan['instant'] is True and plan['origin'] == 'instant'
            and plan['analytics_test'] is False and plan['dirty'] is False
            and plan['status'] == 'due' and type(plan['revision']) is int and plan['revision'] == 0
            and all(plan[k] == [] for k in ('members', 'late', 'reminders', 'unconfirmed', 'withdrawn'))
            and type(plan['start']) is int and plan['start'] + 300 <= now < plan['start'] + 6*3600 - 300
            and type(plan['created_at']) in (int, float) and abs(plan['created_at'] - plan['start']) <= 5
            and all(isinstance(plan[k], str) for k in ('game', 'mode')) and plan['game'].strip()
            and plan.get('play_style') in (None, 'beginner', 'casual', 'competitive')
            and isinstance(plan.get('owner_label', ''), str)):
        return False
    capacity = plan['capacity']
    if capacity is not None and not (type(capacity) is int and 2 <= capacity <= 100):
        return False
    delivery = plan['delivery']
    if not (isinstance(delivery, dict) and delivery.keys() == {'event', 'notices', 'seen', 'settings'}
            and delivery['event'] == {} and delivery['notices'] == [] and delivery['seen'] == []):
        return False
    settings = delivery['settings']
    if not (isinstance(settings, dict) and settings.keys() == {'minimum', 'auto_event', 'host_notices'}
            and settings['auto_event'] is False and type(settings['host_notices']) is bool):
        return False
    n = settings['minimum']
    return n is None or (type(n) is int and 1 <= n <= (capacity or 198))


# Reserve the whole deploy job timeout even after the build. Re-evaluate against the clock at cutover.
SCHEDULED_MARGIN = 30 * 60


def installed_scheduled_policy(app_root):
    """Inline checks come from the candidate. Only the running image may opt in."""
    scripts = (Path.cwd() if app_root is None else Path(app_root)) / 'scripts'
    policy = scripts / 'scheduled_restart.version'
    return (not scripts.is_symlink() and not policy.is_symlink() and policy.is_file()
            and policy.read_bytes() == b'durable-plan-v3\n')


def emergency_schedule_installed(app_root):
    # The image being replaced must already support the combined check.
    scripts = (Path.cwd() if app_root is None else Path(app_root)) / 'scripts'
    marker = scripts / 'emergency_scheduled.version'
    return (not scripts.is_symlink() and not marker.is_symlink() and marker.is_file()
            and marker.read_bytes() == b'emergency-scheduled-v1\n')


def verify_emergency_occupancy(previous, context):
    """Extra veto for P0 releases. A live count alone never permits cutover."""
    import subprocess
    candidate, machine, attempt = context
    try:
        probe = subprocess.run(
            [sys.executable, '-m', 'core.voice_probe_ipc', '--phase', 'compare',
             '--candidate', candidate, '--running', previous, '--machine', machine,
             '--attempt', attempt], capture_output=True, timeout=5, check=True)
    except subprocess.SubprocessError:
        raise ValueError('Emergency voice evidence unavailable') from None
    if not re.fullmatch(rb'\{"covered":true,"humans":[1-9][0-9]{0,18}\}\r?\n?', probe.stdout):
        raise ValueError('Emergency voice evidence unavailable')


def has_picker(plan, now):
    # The roster cannot establish that private, memory-only choices are empty.
    from features.plan_positions import eligible
    return bool(eligible(plan, plan['owner'], now))


def quiet_occurrence(p, now):
    start = p['start']
    if p['instant'] is True:
        return (p['origin'] == 'instant' and p['status'] == 'due' and 'assembly' not in p
                and p.get('availability') == 'available' and p['revision'] > 0 and bool(p['members'])
                and abs(p['created_at'] - start) <= 5 and start + 300 <= now
                and now + SCHEDULED_MARGIN < start + 6 * 3600)
    if p['instant'] is not False or p['origin'] != 'scheduled' or 'assembly' not in p:
        return False
    a = p['assembly']
    if (a.keys() != {'generation', 'host', 'members', 'waiting', 'due', 'nudge', 'retired'}
            or a['generation'] != 1 or a['nudge'] or a['retired']):
        return False
    if p['status'] == 'open':
        return (not a['waiting'] and not a['due']
                and now + SCHEDULED_MARGIN < start <= now + 14 * 86400)
    # Only a confirmed, already posted assembly. Its message ID is validated
    # by the installed reader and checked for collisions across the book.
    return (p['status'] == 'due' and start + 300 < now and now + SCHEDULED_MARGIN < start + 7200
            and p['created_at'] < start and p.get('availability') == 'available'
            and a['due'].keys() == {'state', 'message'} and a['due']['state'] == 'sent')


def durable_card(key, p, now):
    """Called only after validating the complete book with the installed reader."""
    required = set('id guild channel owner game mode start party capacity members status message '
                   'dirty instant late unconfirmed reminders withdrawn revision created_at '
                   'analytics_test origin delivery'.split())
    if not required <= p.keys() <= required | {'owner_label', 'play_style', 'community_key', 'availability', 'assembly'}:
        return False
    if not (re.fullmatch('[0-9a-f]{32}', key) and p['status'] in {'open', 'due'}
            and p['message'] and p['dirty'] is False and p['analytics_test'] is False
            and type(p['revision']) is int and p['revision'] >= 0
            and type(p['created_at']) in (int, float) and 0 < p['created_at'] <= now
            and type(p['start']) is int and quiet_occurrence(p, now)
            and p['party'] <= 99 and p['owner'] not in p['members'] and not p['unconfirmed']
            and (p['capacity'] is None or p['party'] + len(p['members']) <= p['capacity'] <= p['party'] + 99)
            and isinstance(p.get('owner_label', ''), str)):
        return False
    # Newly published cards acquire availability only on their first refresh.
    if p.get('availability') != 'available' and (
            'availability' in p or p['revision'] or p['members']):
        return False
    if (set(p['reminders']) & set(p['withdrawn'])
            or any(len(p[field]) != len(set(p[field])) for field in ('reminders','withdrawn','late'))):
        return False
    d = p['delivery']
    settings = d['settings']
    if (d.keys() != {'settings', 'event', 'notices', 'seen'} or d['event']
            or settings.keys() != {'auto_event', 'minimum', 'host_notices'}
            or type(settings['auto_event']) is not bool
            or p['instant'] and settings['auto_event']
            or not set(p['members']).issubset(d['seen'])
            or settings['auto_event'] and p['party'] + len(p['members']) >= settings['minimum']):
        return False
    fields = set('id state boot due users created attempted recipients message delivered'.split())
    for notice in d['notices']:
        if not notice.keys() <= fields:
            return False
        if notice['state'] == 'sent':
            if (type(notice.get('message')) is not int or notice['message'] <= 0
                    or notice.get('recipients') != [p['owner']]
                    or any(type(notice.get(k)) not in (int, float) or not 0 < notice[k] <= now
                           for k in ('created', 'attempted', 'delivered'))):
                return False
        elif notice['state'] not in {'failed', 'skipped', 'skipped_disabled', 'skipped_restart', 'skipped_access'}:
            return False
    return True


def scheduled_snapshot(book, current, now):
    # Loading the cog also registers historical cards and expires interests.
    check_delivery_records(book)
    horizon = now + SCHEDULED_MARGIN
    if any(row['status'] == 'open' and row['expires'] <= horizon
           for row in book.get('interests', {}).values()):
        return False
    messages = set()

    def unique(mid):
        if mid is None:
            return True
        if type(mid) is not int or mid <= 0 or mid in messages:
            return False
        messages.add(mid)
        return True

    for key, row in book.get('interests', {}).items():
        if row['status'] == 'converted':
            # Conversion edits the same message. The inactive alias has no view.
            target = book['plans'][key]
            if (row['members'] or any(row[k] != target[k] for k in ('guild', 'channel', 'owner', 'message'))):
                return False
        elif not unique(row.get('message')):
            return False
    for key, p in book['plans'].items():
        if ('capacity' not in p or 'message' not in p or p.get('dirty') is not False
                or not re.fullmatch('[0-9a-f]{32}', key)):
            return False
        if (not unique(p['message']) or not unique(p.get('assembly', {}).get('due', {}).get('message'))
                or any(not unique(n.get('message')) for n in p.get('delivery', {}).get('notices', []))):
            return False
        if ('assembly' in p and not p['assembly'].get('closed')
                and p['start'] + 7200 <= horizon):
            return False
    return all(durable_card(k, p, now)
               or (quiet_instant(k, p, now) and p['start'] + 6 * 3600 > horizon)
               for k, p in current)


def check_voice_records(cards):
    """Do not promote a truncated or unrecognised row to verified active voice."""
    if any(cards.get(key, {}) != {} for key in (
            'voice_invite_cleanup_pending', 'voice_invite_uncertain', 'community_name_updates')):
        raise ValueError('Unresolved voice operation')
    seen = set()
    for key, row in cards['sessions'].items():
        if not (re.fullmatch('[1-9][0-9]*', key) and isinstance(row, dict)
                and re.fullmatch('[0-9a-f]{32}', row.get('id', '')) and row['id'] not in seen
                and type(row.get('started')) in (int, float) and 0 < row['started'] <= time.time()
                and type(row.get('destination')) is int and row['destination'] > 0
                and isinstance(row.get('participants'), dict)
                and all(re.fullmatch('[1-9][0-9]*', uid) and isinstance(label, str)
                        for uid, label in row['participants'].items())):
            raise ValueError('Voice session evidence unavailable')
        if (row.get('share_waiting') or any(field in row and row[field]['state'] != 'done'
                for field in ('voice_cleanup', 'voice_scope_cleanup'))
                or 'voice_invite' in row and row['voice_invite']['state'] not in {
                    'expired', 'denied', 'revoked'}):
            raise ValueError('Unresolved voice invite or cleanup')
        seen.add(row['id'])
        end = row.get('ended')
        if end is not None and not (type(end) in (int, float) and row['started'] <= end <= time.time()):
            raise ValueError('Voice session end unavailable')


def check_delivery_records(book):
    if type(book.get('schema')) is not int or book['schema'] != 2:
        raise ValueError('Unsupported plan book')
    # Require a compatible validator in the running image. Never construct a
    # PlanBook on /data: its constructor can migrate a legacy file. Validate
    # only the captured bytes, leaving the snapshot used by every guard intact.
    import copy
    from features.squad_plans import PlanBook
    PlanBook.validate_loaded(copy.deepcopy(book))
    for plan in book['plans'].values():
        if plan['status'] == 'started' or plan.get('voice_attempt') or plan.get('community_rooms_pending'):
            raise ValueError('Unverified plan operation')


def inspect(root, environ=None, *, app_root=None, snapshot=False, emergency=False):
    environ = os.environ if environ is None else environ
    root = Path(root).resolve(strict=True)
    def path(name, override=None):
        result = Path(environ.get(override, root/name) if override else root/name).resolve(strict=True)
        result.relative_to(root)
        return result
    legacy = inspect_legacy_activity(root, environ, Path.cwd() if app_root is None else app_root)
    stats=path('community_stats.sqlite3','STATS_DB_PATH')
    with closing(sqlite3.connect(stats.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
            raise ValueError('Notification store integrity unavailable')
        columns={r[1] for r in db.execute('PRAGMA table_info(squad_interest_delivery)')}
        # Old receipts are unclassified even if today's preferences look similar.
        has_origins='origins' in columns
        sql="SELECT d.users,"+('d.origins' if has_origins else "'{}'")+",d.state FROM squad_interest_delivery d WHERE d.state IN ('pending','uncertain') AND NOT EXISTS (SELECT 1 FROM squad_ended_sessions e WHERE e.session_id=d.session_id)"
        unknown=False;uncertain=False;pending=False
        for users,raw,state in db.execute(sql):
            origins=json.loads(raw)
            if not isinstance(origins,dict):raise ValueError('Invalid receipt provenance')
            unknown |= any(not isinstance(origins.get(str(uid)),dict) or any(type(origins[str(uid)].get(k)) is not bool for k in ('game','plan')) for uid in json.loads(users))
            uncertain |= state=='uncertain';pending |= state=='pending'
        card_unknown=bool(db.execute("SELECT 1 FROM squad_card_posts WHERE state='uncertain' LIMIT 1").fetchone())
        if emergency:
            unfinished_close = db.execute("""
                SELECT 1 FROM squad_interest_delivery d JOIN squad_ended_sessions e
                  ON d.session_id=e.session_id
                WHERE d.state='sent' AND d.message_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM squad_closed_notices n WHERE n.session_id=d.session_id
                    AND n.scope=d.scope AND n.batch=d.batch AND n.message_id=d.message_id
                    AND n.compact=1) LIMIT 1""").fetchone()
            if (not has_origins or unfinished_close
                    or db.execute("SELECT 1 FROM squad_interest_delivery WHERE state IS NULL OR state NOT IN ('sent','cancelled') LIMIT 1").fetchone()
                    or db.execute("SELECT 1 FROM squad_card_posts WHERE state IS NULL OR state NOT IN ('sent','rejected') LIMIT 1").fetchone()):
                raise ValueError('Unverified notification state')
    payload = path('squad_plans.json').read_bytes()
    book = json.loads(payload)
    plans = book['plans']
    cards=json.loads(path('squad_cards.json','SQUAD_CARDS_PATH').read_text())
    sessions=cards['sessions']
    if not isinstance(plans,dict) or not isinstance(sessions,dict):raise ValueError('Invalid activity store')
    if emergency:
        check_voice_records(cards)
        check_delivery_records(book)
    interests = book.get('interests', {})
    if not isinstance(interests, dict):
        raise ValueError('Invalid interest store')
    interest_inflight = any(not isinstance(row, dict)
                            or row.get('status') not in ('open', 'converted', 'expired')
                            or 'pending' in row or row.get('dirty') is not False
                            for row in interests.values())
    active={'open','due','gathering','live'}
    evidence = {}
    if emergency:
        evidence['voice_records_verified'] = True
    if snapshot:
        known = active | {'posting', 'started', 'history', 'expired', 'ended', 'cancelled'}
        if any(p['status'] not in known for p in plans.values()):
            raise ValueError('Unknown plan status')
        current = [(k, p) for k, p in plans.items() if p['status'] in active]
        now = time.time()
        picker = any(has_picker(p, now) for _, p in current)
        installed = installed_scheduled_policy(app_root)
        # The v3 reader lives on the running image. Older installations cannot
        # attest to either the presence or absence of memory-only choices.
        memory_only_possible = picker and not installed
        if 'fc_choices_v1' in book:
            if not installed or not picker:
                raise ValueError('Private positions need reconciliation')
            from features.plan_position_store import load
            try:
                load(path('squad_plans.json'), book, now, margin=SCHEDULED_MARGIN + (5 if emergency else 0))
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                raise ValueError('Private positions need reconciliation') from None
        eligible = (book.get('schema') == 2 and bool(current) and not picker
                    and all(quiet_instant(k, p, now) for k, p in current))
        if emergency:
            evidence['emergency_schedule_installed'] = emergency_schedule_installed(app_root)
        scheduled = (bool(current) and not eligible and not memory_only_possible and installed
                     and (not emergency or (evidence['emergency_schedule_installed']
                          and all(p.get('instant') is False and p.get('origin') == 'scheduled'
                                  for _, p in current)))
                     and scheduled_snapshot(book, current, now)
                     # Reserve the entire runner round trip without relaxing
                     # any lower bound (e.g. an assembly already being due).
                     and (not emergency or scheduled_snapshot(book, current, now + 5)))
        if scheduled:
            check_voice_records(cards)
        evidence.update(resumable_scheduled=scheduled, plan_snapshot=hashlib.sha256(payload).hexdigest(),
                        resumable_instant_only=eligible,
                        plan_memory_only_possible=memory_only_possible,
                        plan_policy_installed=installed)
    return dict(**legacy, **evidence, inspection='completed_read_only',notification_store='integrity_checked',
        receipt_origin_column=has_origins,unclassified_active_receipts_present=unknown,
        pending_receipts_present=pending,uncertain_receipts_present=uncertain,
        uncertain_card_posts_present=card_unknown,
        active_plans_present=any(p['status'] in active for p in plans.values()),
        plan_posting_or_voice_attempt_present=interest_inflight or any(p['status']=='posting' or (p['status'] in active and p.get('voice_attempt')) for p in plans.values()),
        plan_event_unresolved_present=any(p.get('delivery',{}).get('event',{}).get('state') in {'creating','unknown','syncing','unknown_sync','conflict'} for p in plans.values()),
        host_notice_unresolved_present=any(n.get('state') in {'queued','sending','unknown'} for p in plans.values() for n in p.get('delivery',{}).get('notices',[])),
        assembly_delivery_unresolved_present=any(
            a.get('retired') or a.get('unresolved') or
            any(a.get(kind, {}).get('state') in {'requested', 'sending', 'unknown'} for kind in ('due', 'nudge'))
            for a in (p.get('assembly', {}) for p in plans.values())),
        persisted_active_voice_sessions_present=any(s.get('ended') is None for s in sessions.values()),
        voice_evidence='persisted Bot state; not a live Discord voice-state snapshot',
        legacy_receipt_policy='preserve and quarantine unclassified receipts; never guess origins or replay uncertain',
        deployment_approved=False)


def require_idle(result, *, preserve_instant=False, emergency=False):
    """A deployment guard, not a substitute for identity acceptance.

    Refuse even valid pending work: this release must not replace a dispatcher
    while delivery or a voice/plan operation is in progress. Missing evidence
    is blocked rather than interpreted as an empty store.
    """
    flags = ('unclassified_active_receipts_present', 'pending_receipts_present',
             'uncertain_receipts_present', 'uncertain_card_posts_present',
             'active_plans_present', 'plan_posting_or_voice_attempt_present',
             'plan_event_unresolved_present', 'host_notice_unresolved_present',
             'assembly_delivery_unresolved_present', 'persisted_active_voice_sessions_present')
    if preserve_instant and not re.fullmatch('[0-9a-f]{64}', result.get('plan_snapshot', '')):
        raise ValueError('Missing plan snapshot')
    if emergency and (not preserve_instant or result.get('receipt_origin_column') is not True
                      or result.get('voice_records_verified') is not True):
        raise ValueError('Missing emergency evidence')
    voice = 'persisted_active_voice_sessions_present'
    verified_active = emergency and result.get(voice) is True
    durable = (result.get('plan_policy_installed') is True and result.get('resumable_scheduled') is True)
    resumable = (preserve_instant and result.get('active_plans_present') is True
                 and result.get('plan_memory_only_possible') is False
                 and (durable or result.get('resumable_instant_only') is True))
    if emergency:
        if (not verified_active or result.get('emergency_occupied') is not True
                or result.get('emergency_schedule_installed') is not True
                or result.get('plan_policy_installed') is not True):
            raise ValueError('P0 requires installed recovery and both persisted and live occupied voice')
        resumable = (resumable and durable and verified_active
                     and result.get('resumable_instant_only') is False)
        if result.get('resumable_scheduled') is True and not resumable:
            raise ValueError('Incomplete emergency schedule evidence')
    blocked = [key for key in flags if result.get(key) is not False
               and not (key == voice and verified_active)
               and not (key == 'active_plans_present' and resumable)]
    legacy_state = result.get('legacy_activity_state')
    if legacy_state == 'checked_read_only':
        for key in ('legacy_activity_records', 'legacy_activity_slots'):
            if type(result.get(key)) is not int or result[key] != 0:
                blocked.append(key)
    elif legacy_state != 'retired':
        blocked.append('legacy_activity_state')
    if result.get('notification_store') != 'integrity_checked':
        blocked.append('notification_store')
    if result.get('inspection') != 'completed_read_only':
        blocked.append('inspection')
    if blocked:
        raise ValueError('Deployment held: ' + ', '.join(blocked))
    if verified_active:
        print('WARNING: approved emergency release with persisted active voice. Review shutdown/ready evidence.')


def confirm_emergency_schedule(root, result, previous, context):
    # IPC takes time. Recheck the complete book, eligibility horizon, persisted
    # sessions and outstanding deliveries after it, within the same five seconds.
    started = time.monotonic()
    verify_emergency_occupancy(previous, context)
    fresh = inspect(root, snapshot=True, emergency=True)
    if fresh != result or not 0 <= time.monotonic() - started < 5:
        raise ValueError('Stale emergency schedule evidence')
    return dict(fresh, emergency_occupied=True)


if __name__=='__main__':
    # Direct script execution must see the same installed readers as python -c.
    if '__file__' in globals() and Path(__file__).resolve().parent.name == 'scripts':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        args = sys.argv[1:]
        report = args == ['--report-plans']
        recording = args == ['--require-idle', '--record-plans']
        matching = len(args) == 3 and args[:2] == ['--require-idle', '--match-plans']
        if args and args != ['--require-idle'] and not (recording or matching or report):
            raise ValueError('Unknown inspection arguments')
        # Only the protected runner builds this inline script. Neither argv nor
        # the machine environment selects an emergency exception.
        previous = globals().get('_verified_previous_commit')
        emergency = previous is not None
        if emergency and (not (recording or matching) or not re.fullmatch('[a-f0-9]{40}', previous)
                          or os.environ.get('APP_COMMIT') != previous):
            raise ValueError('Unexpected deployed base')
        root = os.getenv('DRINK_DATA_DIR') or '/data'
        result=inspect(root, snapshot=recording or matching or report, emergency=emergency)
        if matching and result['plan_snapshot'] != args[2]:
            raise SystemExit('Plan book changed after preflight. Deployment held.')
        if emergency and result['persisted_active_voice_sessions_present']:
            result = confirm_emergency_schedule(root, result, previous, globals().get('_verified_emergency_probe'))
    except (OSError,sqlite3.Error,ValueError,KeyError,TypeError,AttributeError,ImportError):
        raise SystemExit('Readiness inspection unavailable; deployment remains unverified') from None
    if report:
        result.pop('plan_snapshot')
    if not (emergency and matching):
        print(json.dumps(result,ensure_ascii=False))
    if '--require-idle' in sys.argv:
        try:
            require_idle(result, preserve_instant=recording or matching, emergency=emergency)
            if emergency and matching:
                digest = result['plan_snapshot']
                print('emergency_checked=' + ':'.join((*globals()['_verified_emergency_probe'], digest,
                      digest if result['resumable_scheduled'] else 'none')))
            if recording:
                print('checked_plans=' + result['plan_snapshot'])
                print('scheduled_check=' + (result['plan_snapshot'] if result['resumable_scheduled'] else 'none'))
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
