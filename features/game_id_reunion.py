"""Short-lived, card-bound exchanges for people observed together in voice.

Keep only simultaneous sets, never infer a pair from two separate observations.
This does not award the 120-second outcome milestone or alter attendance.
"""
from dataclasses import dataclass, replace
import time
from types import SimpleNamespace
import uuid

import discord

import config
from core.private_source import Source, SourceUnavailable, fresh_access, visible_people
from core.squad_modes import GAME_LABELS
from features import game_id_ui

CONTROL = 'squad-reunion-game-ids'
WINDOW = 24 * 60 * 60
MAX_GROUPS = 128
MAX_PEOPLE = 100


def observe(channel, session):
    """Called synchronously on the current voice snapshot, never session['participants']."""
    if (not isinstance(channel, discord.VoiceChannel) or channel.guild.id != config.GUILD_ID
            or channel.guild.unavailable or session.get('ended') is not None):
        return
    people = {m.id for m in channel.members if not m.bot and m.voice and m.voice.channel == channel}
    if not 2 <= len(people) <= MAX_PEOPLE:
        return
    proof = session.setdefault('game_id_overlap', dict(voice=channel.id, groups=[]))
    groups = proof['groups']
    if proof['voice'] != channel.id or any(people.issubset(group) for group in groups):
        return
    # A later superset is direct evidence too. Never combine disjoint samples.
    kept = [group for group in groups if not people.issuperset(group)]
    if len(kept) < MAX_GROUPS and len(people.union(*kept)) <= MAX_PEOPLE:
        proof['groups'] = kept + [sorted(people)]


def active(record):
    return bool(record and record['guild'] == config.GUILD_ID
                and 0 <= time.time() - record['ended'] < WINDOW)


def closing_record(session, destination):
    proof = session.get('game_id_overlap')
    if not proof or not proof['groups'] or session.get('destination') != destination:
        return None
    game = session.get('game') or session.get('last_game_label', '')
    profile = session.get('profile') or next((k for k, v in GAME_LABELS.items() if v == game), '')
    record = dict(proof, guild=config.GUILD_ID, channel=destination, id=session['id'],
                  ended=session['ended'], game=game, profile=profile)
    return record if active(record) else None


def lookup(cog, channel, message):
    record = cog.state.get('game_id_reunions', {}).get(str(message))
    if active(record) and record['channel'] == channel:
        return record


def prune(cog):
    records = cog.state.get('game_id_reunions', {})
    expired = {key: record for key, record in records.items() if not active(record)}
    # An uncertain card edit can keep a closed session pending indefinitely.
    # Its delivery evidence can outlive the 24-hour exchange window.
    cutoff = time.time() - WINDOW
    stale = [(session, session['game_id_overlap'])
             for session in cog.state.get('sessions', {}).values()
             if 'game_id_overlap' in session and session.get('ended') is not None
             and session['ended'] <= cutoff]
    if not (expired or stale):
        return
    for session, _ in stale:
        del session['game_id_overlap']
    for key in expired:
        del records[key]
    try:
        cog.save()
    except OSError:
        # Leave the cleanup pending for the next tick if the atomic write failed.
        records.update(expired)
        for session, proof in stale:
            session['game_id_overlap'] = proof
        raise


def peers(record, owner):
    return {uid for group in record['groups'] if owner in group for uid in group if uid != owner}


@dataclass(frozen=True)
class ReunionTicket:
    cog: object
    source: Source
    session: dict
    boot: str
    post_game = True

    @property
    def key(self):
        return str(self.session['voice'])

    @property
    def ended(self):
        return self.session['ended']

    @property
    def deadline(self):
        return self.ended + WINDOW

    def scope(self, partner):
        # The consent store also keys by guild, sorted pair and provider.
        return f'footprint:{self.boot}:{self.source.message}:{self.session["id"]}'

    def current(self, i, ids):
        source = self.source
        if (i.user.id != source.owner or i.user.bot or i.guild_id != source.guild or source.guild != config.GUILD_ID
                or i.channel_id != source.channel or i.guild is None or i.guild.id != source.guild
                or i.guild.unavailable or not self.cog.bot.is_ready()
                or self.cog._game_id_boot != self.boot
                or lookup(self.cog, source.channel, source.message) is not self.session):
            raise SourceUnavailable()
        channel = i.guild.get_channel_or_thread(source.channel)
        if (not isinstance(channel, (discord.TextChannel, discord.Thread))
                or channel.guild.id != source.guild or channel.id != source.channel):
            raise SourceUnavailable()
        others = peers(self.session, source.owner)
        if not others or ids[0] != source.owner or not others.issuperset(ids[1:]):
            raise SourceUnavailable()
        for uid in ids:
            member = i.guild.get_member(uid)
            if member is None or member.bot:
                raise SourceUnavailable()
            permissions = channel.permissions_for(member)
            if not permissions.view_channel or not permissions.read_message_history:
                raise SourceUnavailable()
        return channel

    async def resolve(self, i, partner=None):
        source = self.source
        ids = [source.owner] + ([partner] if partner is not None else [])
        self.current(i, ids)
        member, channel = await fresh_access(i.guild, source.owner, source.channel)
        if (member.id != source.owner or channel.id != source.channel
                or not isinstance(channel, (discord.TextChannel, discord.Thread))):
            raise SourceUnavailable()
        # Only offer teammates still allowed to read the original conversation.
        others = peers(self.session, source.owner)
        def readable(member):
            if member.id not in others or not channel.permissions_for(member).read_message_history:
                return False
            if isinstance(channel, discord.Thread):
                if not channel.parent:
                    return False
                permissions = channel.parent.permissions_for(member)
                return permissions.view_channel and permissions.read_message_history
            return True
        people = await visible_people(i.guild, channel, others, eligible=readable)
        self.current(i, ids)
        members = [i.guild.get_member(uid) for uid, _ in people]
        members = [m for m in members if m and not m.bot]
        if not members or (partner is not None and not any(m.id == partner for m in members)):
            raise SourceUnavailable()
        message = await channel.fetch_message(source.message)
        self.current(i, ids)
        if (message.id != source.message or message.author.id != self.cog.bot.user.id
                or message.author.id != i.client.user.id or not message.embeds
                or message.embeds[0].title != '🎟️ 本局紀念票 · 已結束'
                or not any(getattr(item, 'custom_id', None) == CONTROL
                           for row in message.components for item in row.children)):
            raise SourceUnavailable()
        return SimpleNamespace(members=members)

    async def for_recipient(self, i, inviter):
        if inviter != self.source.owner or i.message.id != self.source.message:
            raise SourceUnavailable()
        ticket = replace(self, source=replace(self.source, owner=i.user.id))
        await ticket.resolve(i, inviter)
        return ticket


async def open_exchange(cog, i):
    await i.response.defer(ephemeral=True, thinking=True)
    record = lookup(cog, i.channel_id, i.message.id)
    if not record or not peers(record, i.user.id):
        await game_id_ui.private(i, '只有本局曾同時在語音房的隊友，才可在結束後 24 小時內互加好友。', view=None)
        return
    if not getattr(cog, '_game_id_boot', None):
        cog._game_id_boot = uuid.uuid4().hex
    source = Source(i.user.id, i.guild_id, i.channel_id, i.message.id)
    await game_id_ui.Exchange(ReunionTicket(cog, source, record, cog._game_id_boot)).render(i)
