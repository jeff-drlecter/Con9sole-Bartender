"""Pure roster mutations. Caller checks access and Twitch, locks, and saves a copy."""
from __future__ import annotations

from secrets import token_hex

from core.twitch_alerts import MAX_STREAMERS, normalize_login

_STALE = '資料已更改，請重新開啟直播名單。'
_DUPLICATE = '這個 Twitch 帳號已有紀錄，請聯絡管理員核對。'


def _key(uid):
    if type(uid) is not int or uid <= 0:
        raise ValueError('請核對會員資料。')
    return str(uid)


def owned(s: dict, uid: int) -> str:
    _key(uid)
    return next((name for name, row in s['entries'].items() if row.get('owner_id') == uid), '')


def _application(s, uid):
    return s.get('applications', {}).get(_key(uid), {})


def _close(app, status):
    # Only approved receipts need the Twitch identity. Never retain form details.
    receipt = dict(id=app['id'], status=status, login='', display='', games='',
                   language='', bio='', old='', twitch_id='')
    if status == 'approved':
        receipt.update(login=app['login'], twitch_id=app['twitch_id'])
    app.clear()
    app.update(receipt)


def _known_id(row):
    stream = (row.get('pending') or {}).get('stream') or row.get('stream') or {}
    return str(row.get('twitch_id') or stream.get('user_id') or '')


def _available(s, uid, login, twitch_id, skip):
    for name, row in s['entries'].items():
        if name == skip:
            continue
        if name == login or (twitch_id and _known_id(row) == twitch_id):
            raise ValueError(_DUPLICATE)
    for key, app in s.get('applications', {}).items():
        if key != str(uid) and app['status'] == 'pending' and (
                app['login'] == login or (twitch_id and app['twitch_id'] == twitch_id)):
            raise ValueError(_DUPLICATE)


def _check_target(s, uid, login, twitch_id, old):
    if owned(s, uid) != old or login == old:
        raise ValueError(_STALE)
    if old and not s['entries'][old].get('binding_id'):
        raise ValueError(_STALE)
    if not old and len(s['entries']) >= MAX_STREAMERS:
        raise ValueError('直播名單已滿，請稍後再試。')
    _available(s, uid, login, twitch_id, old)


def submit(s, uid, login, display, games, language, bio, twitch_id, *, old='') -> dict:
    login = normalize_login(login)
    if _application(s, uid).get('status') == 'pending':
        raise ValueError('已有待審申請，請先撤回。')
    if not isinstance(twitch_id, str) or not twitch_id.strip():
        raise ValueError('請重新核對 Twitch 帳號。')
    twitch_id = twitch_id.strip()
    _check_target(s, uid, login, twitch_id, old)
    fields = (display, games, language, bio)
    if not all(isinstance(v, str) for v in fields):
        raise ValueError('請核對直播資料。')
    # Keep the exact Twitch display name for the prefix check at review.
    games, language, bio = (v.strip() for v in (games, language, bio))
    if not display.strip() or not language or len(display) > 100 or len(games) > 80 or len(language) > 40 or len(bio) > 100:
        raise ValueError('請核對直播資料及字數，顯示名稱和語言必須填寫。')
    app = dict(id=token_hex(12), login=login, display=display, games=games,
               language=language, bio=bio, old=old, status='pending', twitch_id=twitch_id)
    if old:
        app['old_binding_id'] = s['entries'][old]['binding_id']
    s.setdefault('applications', {})[str(uid)] = app
    return app


def review(s, uid, app_id, decision) -> dict:
    app = _application(s, uid)
    if app.get('status') != 'pending' or app['id'] != app_id:
        raise ValueError(_STALE)
    if decision == 'rejected':
        _close(app, decision)
    elif decision == 'changes':
        app['status'] = decision
    elif decision in ('member', 'partner'):
        login, old = app['login'], app['old']
        _check_target(s, uid, login, app['twitch_id'], old)
        entries = s['entries']
        prior = entries.get(old, {})
        if old and prior['binding_id'] != app.get('old_binding_id'):
            raise ValueError(_STALE)
        # Never transfer a pending send, old card or live session to a new login.
        # The caller classifies the newly verified account, even for a switch.
        row = dict(group=decision, enabled=prior.get('enabled', True),
                   owner_id=uid, binding_id=token_hex(12), show_on_card=False, twitch_id=app['twitch_id'],
                   self_applied=prior.get('self_applied', not old), initialized=False, last_check=0,
                   stream_id=None, started_at=None, message_id=None, message_channel=None, pending=None)
        if old:
            del entries[old]
        entries[login] = row
        _close(app, 'approved')
    else:
        raise ValueError('請重新選擇審核結果。')
    return app


def bind(s, login, uid, *, twitch_id='') -> dict:
    login = normalize_login(login)
    row = s['entries'].get(login)
    if not row or row.get('owner_id') is not None or owned(s, uid):
        raise ValueError(_STALE)
    if _application(s, uid).get('status') in ('pending', 'changes'):
        raise ValueError('會員須先撤回現有申請。')
    if not isinstance(twitch_id, str):
        raise ValueError('請重新核對 Twitch 帳號。')
    known = _known_id(row)
    twitch_id = twitch_id.strip()
    if twitch_id and known and twitch_id != known:
        raise ValueError(_STALE)
    twitch_id = twitch_id or known
    _available(s, uid, login, twitch_id, login)
    row.pop("owner_departed", None)
    row.update(owner_id=uid, binding_id=token_hex(12), self_applied=False, show_on_card=False)
    if twitch_id:
        row['twitch_id'] = twitch_id
    return row


def admin_remove(s, login) -> dict:
    login = normalize_login(login)
    if login not in s['entries']:
        raise ValueError(_STALE)
    for app in s.get('applications', {}).values():
        if ((app['status'] != 'changes' and app['login'] == login)
                or (app['status'] in ('pending', 'changes') and app['old'] == login)):
            _close(app, 'cancelled')
    return s['entries'].pop(login)


def cancel(s, uid, login, app_id, *, binding_id=''):
    """Confirm the exact listing, application, or both before mutating either."""
    app = _application(s, uid)
    if app_id and (app.get('status') not in ('pending', 'changes') or app['id'] != app_id):
        raise ValueError(_STALE)
    if login:
        row = s['entries'].get(login)
        if not row or owned(s, uid) != login or not binding_id or row.get('binding_id') != binding_id:
            raise ValueError(_STALE)
        if (not app_id and app.get('status') == 'pending') or (app_id and app['old'] != login):
            raise ValueError(_STALE)
        if app.get('status') in ('approved', 'pending', 'changes'):
            _close(app, 'cancelled')
        del s['entries'][login]
    elif app_id:
        _close(app, 'cancelled')
    else:
        raise ValueError(_STALE)


def leave(s, uid) -> bool:
    login = owned(s, uid)
    app = _application(s, uid)
    if app.get('status') in ('pending', 'changes', 'approved'):
        _close(app, 'cancelled')
    elif not login:
        return False
    if login:
        row = s['entries'][login]
        row['show_on_card'] = False
        if row['group'] == 'partner':
            row['owner_departed'] = True
        if row.get('self_applied'):
            row.update(enabled=False, initialized=False, last_check=0, pending=None, binding_id=token_hex(12))
        else:
            row.pop('owner_id')
            row.pop('binding_id', None)
    return True
