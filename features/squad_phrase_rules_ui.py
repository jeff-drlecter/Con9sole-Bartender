"""Private admin-only phrase editor; preview never invokes a public action."""
import asyncio
import time
from dataclasses import dataclass

import discord
import config
from core.permissions import is_server_admin
from core.private_source import fresh_member, SourceUnavailable
from core.ui import SafeView, SafeModal
from features.squad_phrase_rules import get_rules, normalize, validate, Rule

NONE = discord.AllowedMentions.none()
LABELS = {'ask': '約一局', 'join': '查看可加入約局', 'recruit': '招募', 'interest': '先揪人，時間再夾'}
DENIED = '目前無法核對管理員或遊戲分區權限；請重新開啟自己的管理工具。'


@dataclass(frozen=True)
class Context:
    owner: int
    guild: int

    async def authorize(self, i, scope=None):
        if (not i.guild or i.guild_id != self.guild or i.guild.id != self.guild
                or self.guild != config.GUILD_ID or i.user.id != self.owner or i.user.bot):
            raise SourceUnavailable()
        member = await fresh_member(i.guild, self.owner)
        if not is_server_admin(member):
            raise SourceUnavailable()
        if scope:
            from features.squad_chat_prompt import configured_game
            channel = await i.guild.fetch_channel(scope)
            cog = i.client.get_cog('SquadPlans')
            if not cog or not configured_game(cog, channel):
                raise SourceUnavailable()
            return channel
        return None


async def check(ctx, i, scope=None):
    try:
        return True, await asyncio.wait_for(ctx.authorize(i, scope), timeout=1.8)
    except (SourceUnavailable, discord.HTTPException, OSError, TimeoutError):
        if i.response.is_done():
            await i.edit_original_response(content=DENIED, view=None, allowed_mentions=NONE)
        else:
            await i.response.send_message(DENIED, ephemeral=True, allowed_mentions=NONE)
        return False, None


async def read_rules(scope):
    return await asyncio.to_thread(lambda: get_rules().list(scope))


def safe(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


async def show_rules(ctx, i, scope=None, page=0):
    await i.response.defer(ephemeral=True, thinking=True)
    ok, channel = await check(ctx, i, scope)
    if not ok:
        return
    rows = await read_rules(scope) if scope is not None else []
    page = min(max(0, page), max(0, (len(rows)-1)//10))
    label = '請先選擇遊戲分區或全部遊戲' if scope is None else '全部遊戲' if scope == 0 else channel.name
    lines = [f'範圍：{safe(label)}',
             '只比對完整短句，忽略空格及句末問號／驚嘆號／句號。停用規則會阻止同句的內建判斷。',
             '全部遊戲的停用亦會阻止個別分區；個別分區設定不會影響其他遊戲。',
             '試一句只顯示判斷，不發文、不報名、不訂閱；不儲存對話。']
    for rule in rows[page*10:page*10+10]:
        missing = f'｜固定缺 {rule.missing} 人' if rule.missing else ''
        lines.append(f"• {safe(rule.phrase)} → {LABELS[rule.action]}{missing}｜{'啟用' if rule.enabled else '停用（封鎖）'}")
    if scope is not None:
        lines.append(f'第 {page+1} / {max(1, (len(rows)+9)//10)} 頁；{len(rows)} 條規則。')
    await i.edit_original_response(content='**管理字眼**\n'+'\n'.join(lines),
        view=RulesView(ctx, scope, rows, page), allowed_mentions=NONE)


class ScopeSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder='選擇已設定的遊戲組隊文字頻道', channel_types=[discord.ChannelType.text], row=0)

    async def callback(self, i):
        await show_rules(self.view.ctx, i, self.values[0].id)


class RuleSelect(discord.ui.Select):
    def __init__(self, rows):
        self.rows = rows
        super().__init__(placeholder='選一條規則：改動作／停用／重新啟用', row=1,
            options=[discord.SelectOption(label=r.phrase[:100], value=str(n),
                     description=f"{LABELS[r.action]}｜{'啟用' if r.enabled else '停用'}") for n, r in enumerate(rows)])

    async def callback(self, i):
        v = self.view
        if (await check(v.ctx, i, v.scope))[0]:
            await i.response.send_modal(RuleForm(v.ctx, v.scope, self.rows[int(self.values[0])]))


class RulesView(SafeView):
    def __init__(self, ctx, scope, rows, page):
        super().__init__(timeout=600)
        self.ctx, self.scope, self.page = ctx, scope, page
        self.add_item(ScopeSelect())
        if rows:
            self.add_item(RuleSelect(rows[page*10:page*10+10]))
        self.add.disabled = scope is None
        self.previous.disabled = page == 0
        self.next_page.disabled = (page+1)*10 >= len(rows)

    @discord.ui.button(label='全部遊戲', row=2)
    async def all_games(self, i, button):
        await show_rules(self.ctx, i, 0)

    @discord.ui.button(label='新增字眼', row=2, style=discord.ButtonStyle.primary)
    async def add(self, i, button):
        if self.scope is not None and (await check(self.ctx, i, self.scope))[0]:
            await i.response.send_modal(RuleForm(self.ctx, self.scope))

    @discord.ui.button(label='試一句', row=2)
    async def preview(self, i, button):
        if (await check(self.ctx, i, self.scope))[0]:
            if not self.scope:
                await i.response.send_message('請先選一個遊戲頻道，預覽會同時套用全部遊戲及該分區規則。', ephemeral=True, allowed_mentions=NONE)
            else:
                await i.response.send_modal(PreviewForm(self.ctx, self.scope))

    @discord.ui.button(label='上一頁', row=3)
    async def previous(self, i, button):
        await show_rules(self.ctx, i, self.scope, self.page-1)

    @discord.ui.button(label='下一頁', row=3)
    async def next_page(self, i, button):
        await show_rules(self.ctx, i, self.scope, self.page+1)

    @discord.ui.button(label='返回組隊助手', row=3)
    async def back(self, i, button):
        await open_assistant(i, self.ctx)


class RuleForm(SafeModal):
    def __init__(self, ctx, scope, rule=None):
        super().__init__(title='全部遊戲字眼' if scope == 0 else '所選遊戲字眼')
        self.ctx, self.scope, self.rule = ctx, scope, rule
        self.phrase = discord.ui.TextInput(label='完整句子（修改時保留原句）', max_length=60, default=rule.phrase if rule else None,
            placeholder='例如：今晚踢唔踢？／差{人數}個')
        self.action = discord.ui.TextInput(label='動作：約局／加入／招募／興趣', default=({'ask':'約局','join':'加入','recruit':'招募','interest':'興趣'}[rule.action] if rule else '約局'), max_length=10)
        self.missing = discord.ui.TextInput(label='固定缺額 1–99（招募才填；可留空）', required=False, max_length=2,
            default=str(rule.missing) if rule and rule.missing else None)
        self.enabled = discord.ui.TextInput(label='狀態：啟用／停用', default='停用' if rule and not rule.enabled else '啟用', max_length=2)
        for item in (self.phrase, self.action, self.missing, self.enabled):
            self.add_item(item)
        if scope == 0:
            self.confirm = discord.ui.TextInput(label='影響所有遊戲，請輸入「全部」確認', max_length=2)
            self.add_item(self.confirm)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        if not (await check(self.ctx, i, self.scope))[0]:
            return
        try:
            action = {'約局':'ask', '加入':'join', '招募':'recruit', '興趣':'interest'}.get(self.action.value.strip())
            if self.enabled.value not in ('啟用', '停用') or self.scope == 0 and self.confirm.value != '全部':
                raise ValueError('請確認狀態及全部遊戲範圍；未儲存。')
            if self.rule and normalize(self.phrase.value) != self.rule.phrase:
                raise ValueError('改動作時請保留原句；新增其他字眼請用「新增字眼」。')
            missing = int(self.missing.value) if self.missing.value else None
            phrase = validate(self.scope, self.phrase.value, action, missing)
            draft = Rule(self.scope, phrase, action, missing, self.enabled.value == '啟用',
                         self.rule.revision if self.rule else 0)
        except ValueError as exc:
            await i.edit_original_response(content=safe(exc), view=None, allowed_mentions=NONE)
            return
        await i.edit_original_response(content=draft_text(draft), view=DraftView(self.ctx, draft), allowed_mentions=NONE)


def draft_text(draft):
    scope = '全部遊戲' if draft.scope == 0 else f'所選遊戲頻道 {draft.scope}'
    missing = f'｜固定缺 {draft.missing} 人' if draft.missing else ''
    return (f'**未儲存的規則草稿**\n範圍：{scope}\n字眼：{safe(draft.phrase)}\n'
            f'動作：{LABELS[draft.action]}{missing}｜狀態：{"啟用" if draft.enabled else "停用（封鎖）"}\n'
            '可以選「試一句」核對結果，或直接儲存。預覽不改設定、不發文。')


class DraftView(SafeView):
    def __init__(self, ctx, draft, state=None):
        super().__init__(timeout=600)
        self.ctx, self.draft = ctx, draft
        self.state = state if state is not None else {"active": True, "until": time.monotonic()+600}
        if draft.scope == 0:
            self.add_item(DraftChannelSelect())

    @discord.ui.button(label='試一句', style=discord.ButtonStyle.primary, row=1)
    async def preview(self, i, button):
        if (await check(self.ctx, i, self.draft.scope))[0]:
            if not self.draft.scope:
                await i.response.send_message('請先選一個遊戲頻道作草稿測試，確認全域規則及該分區規則的合併結果。', ephemeral=True, allowed_mentions=NONE)
            else:
                await i.response.send_modal(PreviewForm(self.ctx, self.draft.scope, self.draft, self.state))

    @discord.ui.button(label='儲存', style=discord.ButtonStyle.success, row=1)
    async def save(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        if not (await check(self.ctx, i, self.draft.scope))[0]:
            return
        if not self.state["active"] or time.monotonic() >= self.state["until"]:
            await i.edit_original_response(content="草稿已取消或到期，沒有儲存。", view=None, allowed_mentions=NONE)
            return
        # Claim before the worker can yield; cancellation must not claim a save
        # already in progress was undone. Revision also protects replay/restart.
        self.state['active'] = False
        rule = self.draft
        try:
            await asyncio.to_thread(lambda: get_rules().save(rule.scope, rule.phrase, rule.action, rule.missing,
                rule.enabled, expected=rule.revision))
        except ValueError as exc:
            await i.edit_original_response(content=safe(exc), view=None, allowed_mentions=NONE)
            return
        await i.edit_original_response(content='已儲存；重啟後仍會保留。可返回管理字眼查看。',
            view=AssistantView(self.ctx), allowed_mentions=NONE)
        self.state['active'] = False
        self.stop()

    @discord.ui.button(label='取消', row=1)
    async def cancel(self, i, button):
        if (await check(self.ctx, i))[0]:
            if not self.state['active']:
                await i.response.send_message('草稿已結束或正在儲存；請返回管理字眼核對。', ephemeral=True, allowed_mentions=NONE)
                return
            self.state['active'] = False
            await i.response.send_message('已取消，沒有儲存。', ephemeral=True, allowed_mentions=NONE)
            self.stop()


class DraftChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(placeholder='選遊戲頻道測試全域草稿', channel_types=[discord.ChannelType.text], row=0)

    async def callback(self, i):
        scope = self.values[0].id
        if (await check(self.view.ctx, i, scope))[0]:
            await i.response.send_modal(PreviewForm(self.view.ctx, scope, self.view.draft, self.view.state))


class PreviewForm(SafeModal):
    def __init__(self, ctx, scope, draft=None, state=None):
        super().__init__(title='試一句（私人預覽）')
        self.ctx, self.scope, self.draft, self.state = ctx, scope, draft, state
        self.phrase = discord.ui.TextInput(label='試一句；不會儲存這句對話', max_length=60,
            default=draft.phrase.replace('{人數}', '2') if draft else None)
        self.add_item(self.phrase)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        ok, channel = await check(self.ctx, i, self.scope)
        if not ok:
            return
        from cogs.squad_plans import game_hint
        from features.squad_chat_prompt import channel_intent
        game = game_hint(channel) if channel else None
        result = await asyncio.to_thread(lambda: get_rules().resolve(
            self.phrase.value, self.scope, lambda text: channel_intent(text, self.scope, game), overlay=self.draft))
        text = '保持安靜' if result is None else LABELS[result.kind] + (f'｜尚欠 {result.missing} 人' if result.missing else '')
        if result and result.mode:
            text += ' · ' + result.label
        prefix = draft_text(self.draft) + '\n\n' if self.draft else ''
        await i.edit_original_response(content=prefix + f'預覽判斷：{text}。\n沒有發文、報名或訂閱；實際提示仍須符合頻道、會員權限與冷卻條件。',
            view=DraftView(self.ctx, self.draft, state=self.state) if self.draft else AssistantView(self.ctx), allowed_mentions=NONE)


class AssistantView(SafeView):
    def __init__(self, ctx):
        super().__init__(timeout=600)
        self.ctx = ctx

    @discord.ui.button(label='管理字眼', style=discord.ButtonStyle.primary)
    async def rules(self, i, button):
        await show_rules(self.ctx, i)

    @discord.ui.button(label='返回管理工具')
    async def back(self, i, button):
        if (await check(self.ctx, i))[0]:
            menu = i.client.get_cog('Menu')
            await menu.open_admin_tool_from_button(i)


async def open_assistant(i, ctx=None):
    ctx = ctx or Context(i.user.id, i.guild_id)
    await i.response.defer(ephemeral=True, thinking=True)
    if (await check(ctx, i))[0]:
        await i.edit_original_response(content='**組隊助手**\n管理完整短句、動作及遊戲範圍。只儲存明確設定的規則，不保存玩家的聊天內容。',
            view=AssistantView(ctx), allowed_mentions=NONE)
