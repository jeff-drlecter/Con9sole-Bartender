"""03 source-authorized queries and personal consent API; no browsing telemetry."""
from copy import copy
import math
from types import SimpleNamespace
import discord
import config
from features.squad_plans import (ACTIVE, confirmed, context_line, deadline, public_status,
                                  tonight_end, validate_context)


class AccessError(Exception):
    def __init__(self, reason): self.reason = reason


async def fresh_source(guild, actor, channel_id, *, community_staff=False):
    from cogs.squad_plans import can_read
    if guild.id != config.GUILD_ID: raise AccessError('wrong_guild')
    try:
        member = copy(await guild.fetch_member(actor))
    except (discord.NotFound,discord.Forbidden): raise AccessError('denied')
    except (discord.HTTPException,OSError):raise AccessError('temporary_failure')
    try:
        channel = copy(await guild.fetch_channel(channel_id))
        if channel.guild.id!=guild.id:raise AccessError('denied')
        snapshot = copy(guild)
        snapshot._roles = {r.id:r for r in await guild.fetch_roles()}
        member.guild = snapshot; channel.guild = snapshot
        from core.permissions import is_admin_or_helper
        staff_read = (community_staff and isinstance(channel, discord.TextChannel)
                      and is_admin_or_helper(member)
                      and channel.permissions_for(member).view_channel
                      and channel.permissions_for(member).read_message_history)
        if member.bot or not (can_read(SimpleNamespace(guild_id=guild.id,user=member,channel=channel)) or staff_read):
            raise AccessError('denied')
        return member, channel
    except discord.NotFound: raise AccessError('source_deleted')
    except discord.Forbidden: raise AccessError('denied')
    except (discord.HTTPException, OSError): raise AccessError('temporary_failure')


async def source(cog, guild, actor, plan, *, community_staff=False, check_platform=False):
    if not plan or plan['guild'] != guild.id: raise AccessError('not_found')
    member, channel = await fresh_source(guild, actor, plan['channel'], **({'community_staff': True} if community_staff else {}))
    if not plan.get('message'): raise AccessError('unknown_result')
    try:
        message = await channel.fetch_message(plan['message'])
        if message.author.id != cog.bot.user.id: raise AccessError('source_mismatch')
    except discord.NotFound: raise AccessError('card_deleted')
    except discord.Forbidden: raise AccessError('denied')
    except (discord.HTTPException, OSError): raise AccessError('temporary_failure')
    if check_platform:
        return member, channel, _posted_platform(plan, message)
    return member, channel


def _fc_platform(plan):
    """Bind a validated self-report to the exact game, mode and plan revision."""
    game, mode = plan['game'], plan['mode']
    context = plan.get('team_context')
    if (game not in ('EA SPORTS FC', 'FC', 'FC27', 'EA SPORTS FC 27')
            or mode not in ('Clubs 球會', 'Clubs Rush')
            or plan.get('recruit_scope') != [game, mode]
            or type(plan.get('revision')) is not int or plan['revision'] < 0
            or not isinstance(context, dict) or 'server' not in context):
        return None
    try:
        validate_context(context, game, plan.get('play_style'))
    except ValueError:
        return None
    return game, mode, plan['revision'], plan['start'], context['server']


def _posted_platform(plan, message):
    # Use the card already fetched for authorization. Never copy arbitrary
    # embed text, or show a preference not yet published on the original.
    expected = _fc_platform(plan)
    if (not expected or getattr(message, 'id', None) != plan['message']
            or getattr(getattr(message, 'channel', None), 'id', None) != plan['channel']
            or len(getattr(message, 'embeds', ())) != 1):
        return None
    embed = message.embeds[0]
    if (not (embed.title or '').startswith(f"📅 {plan['game']} · ")
            or not (embed.description or '').startswith(f"🕙 <t:{plan['start']}:F> · ")
            or f"🎮 平台／模式：{plan['mode']}" not in (embed.description or '').splitlines()
            or [f.value for f in embed.fields if f.name == '組隊偏好'] != [context_line(plan)]):
        return None
    return expected


def _still_readable(guild, actor, viewer, channel, channel_id):
    """Recheck the latest viewer and cached overwrites after later card lookups."""
    from cogs.squad_plans import can_read
    try:
        current = guild.get_channel(channel_id)
        member = guild.get_member(actor)
        if (guild.unavailable is not False or current.guild is not guild or member.guild is not guild
                or channel.guild.id != guild.id or viewer.guild.id != guild.id
                or channel.id != channel_id or current.id != channel_id):
            return False
        for person in (member, viewer):
            if person.id != actor or person.bot is not False or person.pending is not False:
                return False
            for source_channel in (channel, current):
                target = copy(source_channel)
                target.guild = person.guild
                if not can_read(SimpleNamespace(guild_id=guild.id, user=person, channel=target)):
                    return False
        return True
    except (KeyError, AttributeError, TypeError, ValueError, RuntimeError, discord.DiscordException):
        return False


def contract(p):
    return dict(guild=p['guild'],plan=p['id'],session=p.get('session'),
        source=dict(channel=p['channel'],message=p.get('message')),
        origin=p.get('origin','legacy'),created_at=p.get('created_at'),test=p.get('analytics_test'))


class PersonalReminders:
    version = 1
    def __init__(self,cog): self.cog=cog

    def _read_checked(self,guild,actor,checked):
        """Build a current row without yielding, bound to the source just authorized."""
        try:
            p=self.cog.book.get(checked['id'])
            if not p or p['guild']!=guild.id:raise AccessError('not_found')
            if (p['guild'],p['channel'],p.get('message')) != (checked['guild'],checked['channel'],checked.get('message')):
                raise AccessError('source_mismatch')
            if actor not in p['members']:raise AccessError('not_registered')
            active=p['status'] in {'open','due','gathering'} and self.cog.book.clock() <= deadline(p)
            enabled=actor in p.get('reminders',[])
            return dict(status='ok',row=dict(id=p['id'],game=p['game'],start=p['start'],
                status='unconfirmed' if actor in p.get('unconfirmed',[]) else p['status'],
                enabled=enabled,can_enable=active and actor in confirmed(p),can_disable=enabled,
                version=str(p.get('revision',0)),url=f"https://discord.com/channels/{guild.id}/{p['channel']}/{p['message']}"))
        except AccessError as e:return dict(status='denied' if e.reason in {'not_registered','not_found'} else 'unavailable',reason=e.reason)

    async def read_for_member(self,guild,actor,key):
        p=self.cog.book.get(key)
        if not p:return dict(status='denied',reason='not_found')
        try:
            await source(self.cog,guild,actor,p)
            return self._read_checked(guild,actor,p)
        except AccessError as e:return dict(status='denied' if e.reason in {'denied','wrong_guild','not_registered','not_found'} else 'unavailable',reason=e.reason)
        except (discord.HTTPException,OSError):return dict(status='unavailable',reason='temporary_failure')

    async def list_for_member(self,guild,actor):
        if guild.id!=config.GUILD_ID:return dict(complete=False,rows=[],reason='wrong_guild')
        try:
            member=await guild.fetch_member(actor)
            if member.bot:return dict(complete=False,rows=[],reason='denied')
        except (discord.HTTPException,OSError):return dict(complete=False,rows=[],reason='unavailable')
        def relevant(plan):
            return (plan and plan['guild']==guild.id and actor in plan['members']
                    and (plan['status'] not in {'ended','expired','cancelled','history'}
                         or actor in plan.get('reminders',[])))

        checked=[]
        for p in self.cog.book.all():
            if not relevant(p):continue
            # Earlier source requests may have ended this plan or withdrawn consent.
            p=self.cog.book.get(p['id'])
            if not relevant(p):continue
            try:
                await source(self.cog,guild,actor,p)
            except AccessError as e:
                if e.reason in {'denied','wrong_guild','not_registered','not_found'}:continue
                return dict(complete=False,rows=[],reason=e.reason)
            except (discord.HTTPException,OSError):return dict(complete=False,rows=[],reason='temporary_failure')
            checked.append(p)
        # No await below: later card checks may have changed an earlier membership,
        # consent, lifecycle or source. Replacement cards require a new source check.
        rows=[]
        for p in checked:
            if not relevant(self.cog.book.get(p['id'])):continue
            result=self._read_checked(guild,actor,p)
            if result['status']=='ok':rows.append(result['row'])
            elif result['status']=='unavailable':
                return dict(complete=False,rows=[],reason=result.get('reason','unknown_result'))
        return dict(complete=True,rows=rows)

    async def set_for_member(self,guild,actor,key,*,enabled,expected_version):
        if type(enabled) is not bool:return dict(status='denied',reason='invalid_choice')
        async with self.cog.lock:
            result=await self.read_for_member(guild,actor,key)
            if result['status']!='ok':return result
            row=result['row']
            if row['version']!=expected_version:return dict(status='conflict',reason='revision_changed')
            if row['enabled']==enabled:return dict(status='updated',reason='unchanged',version=row['version'])
            if not row['can_enable' if enabled else 'can_disable']:return dict(status='denied',reason='state_changed')
            try:
                p=self.cog.book.set_reminder(key,actor,enabled,expected_revision=int(expected_version))
            except ValueError as e:return dict(status='conflict',reason=str(e))
            return dict(status='updated',reason='saved',version=str(p['revision']))


def tonight_candidate(plan, actor, now, end):
    # Cheap exclusions only. Never authorize a card without checking its source.
    start = plan.get('start')
    if (type(start) not in (int, float) or not math.isfinite(start) or not now < start < end
            or plan['status'] not in {'open', 'due', 'gathering'} or not plan.get('message')
            or any(plan.get(flag) for flag in ('analytics_test', 'test', 'is_test', 'unavailable'))
            or actor == plan['owner'] or actor in plan['members'] or 'capacity' not in plan):
        return False
    return plan['capacity'] is None or plan['party'] + len(confirmed(plan)) < plan['capacity']


def one_away_minimum(plan, total, guild, actor, viewer, source_channel):
    """Only advertise a threshold when all counted signups are still verifiable locally."""
    from cogs.squad_plans import allowed, can_read

    try:
        minimum = plan['delivery']['settings']['minimum']
        capacity = plan['capacity']
        if (type(minimum) is not int or not 2 <= minimum <= 198 or minimum != total + 1
                or type(plan['party']) is not int or not 1 <= plan['party'] <= 99
                or capacity is not None and (type(capacity) is not int or not minimum <= capacity <= 198)
                or plan.get('instant') or guild.unavailable is not False):
            return None
        # Member roles are guild-wide. A later lookup in another channel can
        # supersede the earlier snapshot even if both original cards were readable.
        source_channel = copy(source_channel)
        if viewer.guild.id != guild.id or source_channel.guild.id != guild.id:
            return None
        source_channel.guild = viewer.guild
        current = guild.get_channel(plan['channel'])
        if (viewer.id != actor or viewer.bot is not False or viewer.pending is not False
                or current.guild is not guild or current.id != plan['channel']
                or source_channel.id != current.id
                or not isinstance(source_channel, discord.TextChannel)):
            return None
        latest = copy(current)
        latest.guild = viewer.guild
        for channel in (latest, source_channel):
            check = SimpleNamespace(guild_id=guild.id, user=viewer, channel=channel)
            if allowed(check) is not True or can_read(check) is not True:
                return None
        # Event delivery fetches confirmed members. Browsing must not issue such
        # requests or expose a different count when eligibility is uncertain.
        roster = confirmed(plan)
        if len(set(roster)) != len(roster) or plan['owner'] in roster:
            return None
        for uid in [actor, *roster]:
            member = guild.get_member(uid)
            if (not isinstance(member, discord.Member) or member.id != uid or member.guild is not guild
                    or member.bot is not False or member.pending is not False):
                return None
            for channel in (current, latest, source_channel):
                participant = copy(member)
                participant.guild = channel.guild
                check = SimpleNamespace(guild_id=guild.id, user=participant, channel=channel)
                if allowed(check) is not True or (uid == actor and can_read(check) is not True):
                    return None
        return minimum
    except (KeyError, AttributeError, TypeError, ValueError, RuntimeError, discord.DiscordException):
        return None


async def query(cog, guild, actor, *, mine=False, game='', channel_id=None, tonight=False, beginner=False,
                one_away=False, fc_platform=False):
    needle = (game or "").casefold()
    now = cog.book.clock() if tonight and not mine else None
    end = tonight_end(now) if now is not None else None

    def checked_time():
        current = cog.book.clock()
        if tonight_end(current) != end:
            raise AccessError('temporary_failure')
        return current

    def matches(plan):
        if (not plan or plan['guild'] != guild.id or needle not in plan['game'].casefold()
                or (channel_id is not None and plan['channel'] != channel_id)):
            return False
        if mine:
            return actor == plan['owner'] or actor in plan['members']
        if end is not None:
            return ((not beginner or plan.get('play_style') == 'beginner')
                    and tonight_candidate(plan, actor, now, end))
        return plan['status'] in ACTIVE and (plan['status'] == 'live' or cog.book.clock() <= deadline(plan))

    checked = []
    # Keep the latest local permission snapshot per channel, never on the returned row.
    viewer, access = None, {}
    for plan in cog.book.all():
        if not matches(plan):
            continue
        if end is not None:
            # Another card lookup may have crossed the cutoff or changed this plan.
            now = checked_time()
            plan = cog.book.get(plan['id'])
            if not matches(plan):
                continue
        availability = 'available'
        platform = None
        try:
            if end is not None and fc_platform and _fc_platform(plan):
                member, channel, platform = await source(cog, guild, actor, plan, check_platform=True)
                snapshot = (member, channel)
            else:
                snapshot = await source(cog, guild, actor, plan)
            if end is not None and (one_away or fc_platform):
                if isinstance(snapshot, tuple) and len(snapshot) == 2:
                    viewer, access[plan['channel']] = snapshot
                else:
                    access.clear()
        except AccessError as error:
            # Even a missing card can mask a newer permissions result. Never
            # reuse earlier evidence after an inconclusive source lookup.
            access.clear()
            if error.reason == 'temporary_failure':
                raise
            if not mine or error.reason in {'denied', 'wrong_guild', 'not_found'}:
                continue
            availability = error.reason
        checked.append((plan['id'], plan['channel'], plan.get('message'), availability, platform))

    def involved(old):
        return (old.guild_id == guild.id and actor in {old.leader_id, *old.join_now, *old.join_later}
                and (channel_id is None or old.channel_id == channel_id))

    legacy = []
    teams = cog.bot.get_cog('Teams') if mine else None
    if teams and (not needle or needle in '舊版招募'):
        for message_id, old in list(teams.states.items()):
            if not involved(old) or old.message_id != message_id:
                continue
            source_channel_id = old.channel_id
            try:
                _, channel = await fresh_source(guild, actor, source_channel_id)
                message = await channel.fetch_message(message_id)
            except AccessError as error:
                if error.reason == 'temporary_failure':
                    raise
                continue
            except (discord.NotFound, discord.Forbidden):
                continue
            except (discord.HTTPException, OSError) as error:
                raise AccessError('temporary_failure') from error
            if message.author.id == cog.bot.user.id:
                legacy.append((message_id, source_channel_id, old))

    # No await below. Changes while fetching any of the cards must be reflected
    # in the final list, and a replacement message needs its own source check.
    rows = []
    if end is not None:
        now = checked_time()
    for key, source_channel_id, message_id, availability, platform in checked:
        plan = cog.book.get(key)
        if not matches(plan) or (plan['channel'], plan.get('message')) != (source_channel_id, message_id):
            continue
        if availability == 'source_deleted':
            rows.append(dict(id=key, game='約局來源', mode='', start=0, status=availability,
                             availability=availability, group=2, url=None))
            continue
        total = plan['party'] + len(confirmed(plan))
        row = public_status(plan)
        if end is not None:
            row['channel'] = source_channel_id
        row.update(total=total, remaining=None if plan['capacity'] is None else max(0, plan['capacity']-total),
                   availability=availability, group=0 if plan['status'] in {'live', 'gathering'} else
                   1 if plan['status'] in {'open', 'due'} else 2,
                   url=f"https://discord.com/channels/{guild.id}/{source_channel_id}/{message_id}"
                   if availability == 'available' else None)
        if end is not None and row['url']:
            context = plan.get('team_context')
            tags = context.get('tags') if isinstance(context, dict) else None
            row['mic_optional'] = isinstance(tags, list) and 'mic' in tags
            if (platform and platform == _fc_platform(plan)
                    and _still_readable(guild, actor, viewer, access.get(source_channel_id), source_channel_id)):
                row['server'] = platform[-1]
            if one_away:
                minimum = one_away_minimum(plan, total, guild, actor, viewer, access.get(source_channel_id))
                if minimum is not None:
                    row['one_away_minimum'] = minimum
        rows.append(row)
    for message_id, source_channel_id, old in legacy:
        if (teams.states.get(message_id) is not old or old.channel_id != source_channel_id
                or old.message_id != message_id or not involved(old)):
            continue
        ended = old.cancelled or teams.is_state_expired(old)
        rows.append(dict(id='legacy:'+str(message_id), game='舊版招募', mode=old.mode, start=0,
                         status='history' if ended else 'due', availability='available', group=2 if ended else 0,
                         url=f'https://discord.com/channels/{guild.id}/{source_channel_id}/{message_id}'))
    return sorted(rows, key=lambda r: (r['group'], r['start'] if r['group'] == 1 else -r['start'], r['id']))
