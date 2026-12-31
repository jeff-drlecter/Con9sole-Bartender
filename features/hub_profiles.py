"""Reviewed role-only ACLs of original game hubs. Never apply these to new rooms.

Each entry pins the original chat, game role and every channel overwrite,
including non-voice restrictions. The new parent must not sync permissions.
"""
import discord


def _bits(*names):
    return discord.Permissions(**dict.fromkeys(names, True)).value


_VIEW = _bits("view_channel")
_MEDIA = _bits("embed_links", "attach_files")
_HISTORY = _bits("read_message_history")
_CHAT = _bits("send_messages")
_INVITE = _bits("create_instant_invite")
_MENTION = _bits("mention_everyone")
_EVENTS = _bits("create_events")
_CONNECT = _bits("connect")
_PLAY = _VIEW | _CONNECT | _bits("speak")
_TALK = _PLAY | _CHAT | _HISTORY
_THREADS = _bits("send_messages_in_threads", "create_public_threads")
_PRIVATE = _bits("create_private_threads")
_RICH = _TALK | _EVENTS | _bits("stream", "use_soundboard", "send_polls")

# Existing non-game roles. Only the approved game role can grant a member entry.
_SHARED = {
    626379227473903632: (_MEDIA, 0),
    1279071042249162856: (_MEDIA, 0),
    1362785654492369280: (_VIEW | _HISTORY, 0),
    1279040517451022419: (_MEDIA, 0),
    1254796872078463026: (_MEDIA, 0),
    1279370342871339011: (_bits("attach_files"), 0),
    1299646320860200965: (_MEDIA, 0),
    1363086816827281569: (_bits("embed_links"), 0),
    1400830567653576717: (_bits("embed_links"), 0),
}


# Only these ten original hubs were audited. Adding a new profile must not
# opt it into the exception. Keep the full templates for rollout and rollback.
_AUDITED_HUBS = (
    1460576823178956834, 1401291349382398072, 1415844400759705752,
    1464858671178842309, 1433362452292042824, 1409812220778385408,
    1205610629055123566, 1464936613309186255, 1259031226015154226,
    1442541264951050301,
)
_MEDIA_BOTS = {
    1400830567653576717: 491614535812120596,   # Restream
    1363086816827281569: 268478587651358721,   # MonitoRSS
    1279370342871339011: 1104973139257081909,  # Viggle
    1299646320860200965: 1041679706988228639,  # Twitch Alerts
}
REVIEWED_MEDIA_REMOVALS = {
    (hub, role): bot for hub in _AUDITED_HUBS for role, bot in _MEDIA_BOTS.items()
}


def matches_hub_rows(channel, expected):
    rows = channel._overwrites
    actual = {row.id: (row.allow, row.deny) for row in rows}
    if (len(rows) != len(actual)
            or not all(row.is_role() and isinstance(channel.guild.get_role(row.id), discord.Role)
                       for row in rows)
            or any(expected.get(rid) != pair for rid, pair in actual.items())):
        return False
    for rid in expected.keys() - actual.keys():
        bot_id = REVIEWED_MEDIA_REMOVALS.get((channel.id, rid))
        role = channel.guild.get_role(rid)
        allow, deny = expected[rid]
        if (not bot_id or not role or not role.is_bot_managed() or role.tags.bot_id != bot_id
                or not role.managed or role.permissions.administrator
                or rid not in _SHARED or deny or not allow or allow & ~_MEDIA):
            return False
    return True


def _profile(chat, role, allow, *, deny=0, public_deny=0, moderate=True, extra=None):
    bartender = (_VIEW | _CONNECT | _MEDIA | _CHAT | _HISTORY
                 | _bits("manage_channels", "manage_roles", "move_members"))
    if moderate:
        # Eight category-synced hubs include grants absent from the voice editor.
        bartender |= _bits("manage_messages", "manage_threads") | _THREADS
    else:
        # Independent FC and MH hubs retain only the thread reply grant for the bot.
        bartender |= _bits("send_messages_in_threads")
    return chat, role, {
        **_SHARED,
        626378673523785731: (0, _VIEW | _MEDIA | _MENTION | public_deny),
        1417493340819292360: (bartender, 0),
        role: (allow, deny),
        **(extra or {}),
    }


PROFILES = {
    # GTA, EA SPORTS FC and NBA 2K currently use their series roles.
    1460576823178956834: _profile(1460576849741611116, 1460932913343496192, _VIEW | _HISTORY),
    1401291349382398072: _profile(1564314780989268048, 1460889317604986880, _RICH | _THREADS,
                                  deny=_INVITE | _MENTION, moderate=False),
    1415844400759705752: _profile(1564314696855724033, 1460917071549435978, _TALK | _EVENTS | _THREADS,
                                  public_deny=_INVITE, extra={
                                      1254802638256734278: (
                                          _bits("manage_channels", "manage_messages", "manage_events", "pin_messages"), 0),
                                  }),
    # Apex, Battlefield 6, Delta Force, Helldivers 2, MH, The First Descendant, WWM.
    1464858671178842309: _profile(1464858702065696882, 1464858658876690495, _RICH | _THREADS, deny=_INVITE),
    1433362452292042824: _profile(1564316495046246490, 1433362441005436938, _TALK | _THREADS | _PRIVATE, public_deny=_INVITE),
    1409812220778385408: _profile(1564316531129589810, 1409812209273667679, _TALK | _THREADS, public_deny=_INVITE),
    1205610629055123566: _profile(1205604775089938483, 1205603859725291590, _VIEW | _CONNECT,
                                  public_deny=_CONNECT),
    1464936613309186255: _profile(1345409820802547794, 1464936601825316878, _TALK | _THREADS | _PRIVATE,
                                  public_deny=_CHAT, moderate=False),
    1259031226015154226: _profile(1279062114429833218, 1279061780097925173, _VIEW | _CONNECT | _CHAT,
                                  public_deny=_CONNECT),
    1442541264951050301: _profile(1564316427341664306, 1440622020063662152, _TALK | _EVENTS | _THREADS,
                                  public_deny=_INVITE | _CHAT | _THREADS | _PRIVATE),
}
