"""A permanent public entry to a private board. No implicit signups or posts."""
import asyncio
from copy import copy

import discord
import config
from core.ui import SafeView
from features.community_outcomes import test_channel
from features.first_72h import GUIDE_ENTRY
from features.language_preferences import language
from features.menu_actions import is_private_component
from features.club_live_preferences import priorities
from features.plan_browse_ui import words
from features import plan_services
from features.squad_chat_prompt import configured_game
from features.squad_interest_card import FAILURES, NONE
from features.squad_plans import tonight_end


async def enter(i):
    from features.club_live import open_live
    cog = i.client.get_cog('SquadPlans')
    message = i.message
    if (not cog or i.guild is None or i.guild.id != config.GUILD_ID or i.guild_id != config.GUILD_ID
            or i.channel_id != config.WELCOME_CHANNEL_ID or i.user.bot
            or i.type != discord.InteractionType.component or not message or message.flags.ephemeral
            or message.channel.id != i.channel_id or message.author.id != i.client.user.id
            or message.webhook_id is not None):
        await i.response.send_message(words(i, '請從新成員頻道的歡迎卡重新開啟。',
            '請由新成員頻道嘅歡迎卡再開。'), ephemeral=True, allowed_mentions=NONE)
        return
    await open_live(cog, i, welcome=True)


def valid(i, source):
    return (is_private_component(i) and i.guild is not None and not i.user.bot
            and i.guild.id == i.guild_id == source.guild == config.GUILD_ID
            and i.channel_id == source.channel == config.WELCOME_CHANNEL_ID
            and i.user.id == source.owner)


async def reject(i):
    await i.response.send_message(words(i, '請重新開啟自己的私人看板。', '請重新開自己嘅私人看板。'),
                                  ephemeral=True, allowed_mentions=NONE)


def eligible_game(cog, channel, member):
    if (not isinstance(channel, discord.TextChannel) or channel.guild.id != member.guild.id
            or channel.id == config.SQUAD_TEST_CHANNEL_ID or test_channel(channel)):
        return ''
    # Resolve overwrites against the last role snapshot without modifying the cache.
    snapshot = copy(channel)
    snapshot.guild = member.guild
    perms = snapshot.permissions_for(member)
    if not (perms.view_channel and perms.read_message_history and perms.send_messages):
        return ''
    return configured_game(cog, snapshot)


async def gather(cog, i, source, *, refresh=False, verified_guide=False):
    # Some guilds contain channel kinds unknown to discord.py. Never deserialize
    # the entire guild for this picker. Re-fetch only configured text destinations.
    if not valid(i, source):
        await reject(i)
        return
    await i.response.defer(ephemeral=True, thinking=not refresh)
    try:
        async with asyncio.timeout(15):
            if not cog.bot.is_ready() or not cog.bot.get_cog('SquadCards'):
                raise plan_services.AccessError('unavailable')
            member, _ = await plan_services.fresh_source(i.guild, i.user.id, source.channel)
            if getattr(member, "pending", True):
                raise plan_services.AccessError('pending')
            ranks = priorities(cog, member, i.channel)
            targets = [ch.id for ch in i.guild.text_channels
                       if ch.id != config.SQUAD_TEST_CHANNEL_ID and configured_game(cog, ch)
                       and ch.permissions_for(member).view_channel]
            channels = []
            for cid in sorted(targets, key=ranks.rank)[:25]:
                try:
                    ch = await i.guild.fetch_channel(cid)
                except (discord.NotFound, discord.Forbidden):
                    continue
                if isinstance(ch, discord.TextChannel) and ch.guild.id == i.guild_id and ch.id == cid:
                    channels.append(ch)
            member, _ = await plan_services.fresh_source(i.guild, i.user.id, source.channel)
            if getattr(member, "pending", True) or not cog.bot.is_ready() or not cog.bot.get_cog('SquadCards'):
                raise plan_services.AccessError('unavailable')
            choices = {}
            for ch in channels:
                game = eligible_game(cog, ch, member)
                if not game:
                    continue
                if verified_guide:
                    # Access may change while the other destinations are being fetched.
                    current = cog.bot.get_channel(ch.id)
                    if (not isinstance(current, discord.TextChannel) or current.id != ch.id
                            or eligible_game(cog, current, member) != game):
                        continue
                choices[ch.id] = game
    except FAILURES + (discord.InvalidData,):
        await i.edit_original_response(content=words(i, '暫時無法核對組隊頻道，請稍後重試。',
            '暫時核對唔到組隊頻道，請遲啲再試。'), view=None, allowed_mentions=NONE)
        return
    if not choices:
        await i.edit_original_response(content=words(i, '請先在 <id:customize> 選擇遊戲，再開啟看板。',
            '請先喺 <id:customize> 揀遊戲，再開看板。'), view=None, allowed_mentions=NONE)
        return
    prompt = words(i, '選擇遊戲，先查看已有的約局和意向卡。確認前不會發布。',
                   '揀款遊戲，先睇有冇人開咗局或者揪緊人。確認前唔會出卡。')
    if language(i.user) == 'tw':
        prompt = '選擇遊戲，先看看有沒有人在揪團。確認前不會發文。'
    if refresh:
        prompt = words(i, '遊戲清單已更新，請重新選擇。', '遊戲清單更新咗，請再揀一次。') + '\n' + prompt
    entry = GUIDE_ENTRY if verified_guide else '歡迎卡「今晚玩什麼？」'
    prompt += '\n' + words(i, f'3 分鐘後首次操作只會更新清單。選單失效時，請從{entry}重開。',
                             f'3 分鐘後再撳只會更新清單。揀唔到就由{entry}再開。')
    await i.edit_original_response(content=prompt, allowed_mentions=NONE,
                                   view=GamePicker(cog, source, choices, i, ranks, verified_guide=verified_guide))


class GamePicker(SafeView):
    def __init__(self, cog, source, choices, i, ranks, *, verified_guide=False):
        from features.club_live import PRIVATE_VIEW_TIMEOUT, SNAPSHOT_LIFETIME
        super().__init__(timeout=PRIVATE_VIEW_TIMEOUT)
        self.cog, self.source = cog, source
        self.verified_guide = verified_guide
        now = cog.book.clock()
        self.refresh_at = min(tonight_end(now), now + SNAPSHOT_LIFETIME)
        self.choices = dict(sorted(choices.items(), key=lambda item: (ranks.rank(item[0]), item[1]))[:25])
        self.pick.placeholder = words(i, '選擇遊戲', '揀遊戲')
        self.pick.options = [discord.SelectOption(label=name[:100], value=str(cid))
                             for cid, name in self.choices.items()]

    @discord.ui.select()
    async def pick(self, i, select):
        from features.club_gather import preview
        cid = next((key for key in self.choices if select.values == [str(key)]), None)
        if not cid or self.is_finished() or not valid(i, self.source):
            await reject(i)
            return
        if self.cog.book.clock() >= self.refresh_at:
            await gather(self.cog, i, self.source, refresh=True, verified_guide=self.verified_guide)
            return
        await preview(self.cog, i, self.source, target=cid, selected=self.choices[cid])
