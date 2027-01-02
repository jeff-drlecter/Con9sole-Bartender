"""One public guide and private, action-first introductions. No enrollment or writes."""
import discord

import config
from core.card_navigation import MainMenuButton
from core.ui import SafeView
from features.card_art import banner_file
from features.language_preferences import language
from features.menu_actions import is_private_component, show_private_menu
from features.squad_reunion import qualified

NONE = discord.AllowedMentions.none()
TITLE = "🧭 俱樂部指南"
GUIDE = (
    "第一次來？先選遊戲。已經選好了？按下方「找隊友／約一局」看看今晚有哪些約局。\n\n"
    "🎮 **選擇遊戲**\n"
    "到伺服器頂部的「頻道與身分組」（Channels & Roles），勾選平台和遊戲，可複選。"
    "看不到已選的分類？到「瀏覽頻道」勾選想顯示的頻道。"
    "玩舊版可選「舊版本遊戲／歷史討論區」。想調整新聞或聊天區的顯示，也可回到這裡更改。\n\n"
    "📅 **找隊友或約一局**\n"
    "到「聊天組隊」找對應遊戲，或按「找隊友／約一局」選擇時間、平台、模式和人數。"
    "預覽只有你看得到，確認發佈後，所選頻道的成員就能看到招募卡。想查名單可到「我的約局」。\n"
    "時間未定？到私人 Live Board 按「先揪人，時間再夾」。\n\n"
    "🎧 **開房或加入語音**\n"
    "在「開個 Call」選遊戲，例如「GTA VI 開房」。助手會把你移到「進行中」的新房。"
    "開房人留在房內 5 秒後，助手會在房內的文字聊天提及你。按「房控選單」就能管理房間。"
    "提示前離開，重入會重新計時。空房 120 秒後自動回收。\n"
    "要回原房，直接在「進行中」選房，或按招募卡的「加入語音」。"
    "再次按開房入口會另開新房。看得到房名但無法加入時，請先確認已選對應遊戲。\n\n"
    "🔔 **組隊通知**\n"
    "「下次通知我」只提醒一次，「每次通知我」會持續提醒。"
    "到主選單的「偏好與設定」可管理「我的組隊通知」和助手用語。"
    "想將整個頻道靜音，請長按或右鍵點選頻道。\n\n"
    "🪪 **認識彼此**　從會員卡設定遊戲 ID，雙方同意後才在招募卡私下交換。\n"
    "🤝 **再玩一局**　從賽後紀念票讚賞隊友或再約，等人時可到「俱樂部娛樂」玩小遊戲。\n\n"
    "🎮 **比對目前遊戲**\n在私人 Live Board 按「比對目前遊戲」，看看有沒有漏選的遊戲專區。結果只有你看得到，不會自動加入專區、報名或通知他人。\n即使沒有按下按鈕，Discord 也可能將你在伺服器分享的即時活動傳給助手，並暫存在記憶體。助手只在你按下時比對，不記錄遊玩歷史。你可以在 Discord 隱私設定中關閉活動分享。\n\n"
    "💡 **不用記指令**\n按「認識助手」查看私人指南，包括邀請朋友、語言設定和語音教學。"
    "在聊天頻道輸入 **@Con9sole**，從清單選取助手。只送出這個提及，再按「開啟主選單」。"
    "手機長按或電腦右鍵點選玩家的訊息，選 Apps →「查看會員卡」。需要協助可在主選單按「聯絡 Helper」。"
)


def accessible(i):
    return (i.guild_id == config.GUILD_ID and i.guild is not None and i.guild.id == i.guild_id
            and isinstance(i.user, discord.Member) and i.user.guild.id == i.guild_id
            and not i.user.bot and i.channel is not None and i.permissions.view_channel)


async def unavailable(i):
    await i.response.send_message("請在可查看的社群頻道重新開啟助手。", ephemeral=True, allowed_mentions=NONE)


async def route(i, action):
    if not accessible(i):
        return await unavailable(i)
    if action in ("team", "friends") and (i.user.pending or not qualified(i.user)):
        return await i.response.send_message(
            f"請先到 <#{config.WELCOME_CHANNEL_ID}> 確認守則，按「我是人類」完成驗證，再回來找隊友。",
            ephemeral=True, allowed_mentions=NONE)
    if action == "ids":
        from features.game_id_ui import open_ids
        return await open_ids(i)
    cog_name, method = {
        "team": ("SquadPlans", "menu_entry"),
        "card": ("CommunityLevels", "menu_entry"),
        "friends": ("Menu", "club_hub_entry"),
        "games": ("Menu", "open_entertainment_menu"),
    }[action]
    cog = i.client.get_cog(cog_name)
    if cog is None:
        return await i.response.send_message("這項功能暫時無法使用，請稍後再試。", ephemeral=True,
                                             allowed_mentions=NONE)
    await getattr(cog, method)(i)


class GuideActions(SafeView):
    """Register only the two new IDs. Welcome and menu already own the others."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="找隊友", emoji="🎮", custom_id="assistant:team:v1", row=1)
    async def team(self, i, button):
        await route(i, "team")

    @discord.ui.button(label="我的會員卡", emoji="🪪", custom_id="assistant:card:v1", row=1)
    async def card(self, i, button):
        await route(i, "card")


def guide_payload(i):
    from cogs.member_entry import MemberEntryView
    view = GuideActions()
    view.team.label = "找隊友／約一局"
    # Reuse the callbacks registered by MemberEntry on restart.
    for action, version, label, emoji in (("games", "v2", "選擇遊戲", "🎮"), ("language", "v1", "語言設定", "🌐")):
        shortcut = discord.ui.Button(label=label, emoji=emoji, custom_id=f"entry:{action}:{version}", row=2)

        async def open_shortcut(interaction, action=action):
            await MemberEntryView.open(interaction, action)

        shortcut.callback = open_shortcut
        view.add_item(shortcut)
    intro = discord.ui.Button(label="認識助手", emoji="👋", style=discord.ButtonStyle.primary,
                              custom_id="entry:intro:v2", row=0)
    intro.callback = open_intro
    view.add_item(intro)
    menu = MainMenuButton(row=0)
    menu.label = "開啟功能"
    view.add_item(menu)
    embed = discord.Embed(title=TITLE, description=GUIDE, colour=0xEFAB57)
    artwork = banner_file(embed, "assistant", i) if i.app_permissions.embed_links else None
    return dict(content=None if i.app_permissions.embed_links else f"**{TITLE}**\n{GUIDE}",
                embeds=[embed] if i.app_permissions.embed_links else [],
                attachments=[artwork] if artwork else [], view=view, allowed_mentions=NONE)


class Intro(SafeView):
    menu_row = 2

    def __init__(self, i, code):
        super().__init__(timeout=14 * 60)
        self.owner, self.channel = i.user.id, i.channel_id
        if code == "hk":
            self.team.label, self.friends.label = "搵隊友", "識新朋友"
        elif code == "tw":
            self.team.label, self.friends.label = "揪團", "認識新朋友"
        menu = MainMenuButton(row=self.menu_row)
        menu.label = "全部功能"
        self.add_item(menu)

    async def interaction_check(self, i):
        if accessible(i) and is_private_component(i) and i.user.id == self.owner and i.channel_id == self.channel:
            return True
        await unavailable(i)
        return False

    @discord.ui.button(label="找隊友", emoji="🎮", style=discord.ButtonStyle.primary, row=0)
    async def team(self, i, button):
        await route(i, "team")

    @discord.ui.button(label="認識新朋友", emoji="🤝", row=0)
    async def friends(self, i, button):
        await route(i, "friends")

    @discord.ui.button(label="設定遊戲 ID", emoji="🪪", row=1)
    async def ids(self, i, button):
        await route(i, "ids")

    @discord.ui.button(label="俱樂部娛樂", emoji="🎲", row=1)
    async def games(self, i, button):
        await route(i, "games")


class GuideIntro(Intro):
    """Additional private shortcuts on the original guide only, including after restart."""

    menu_row = 4

    @discord.ui.button(label="選擇遊戲", emoji="🎮", row=0)
    async def choose(self, i, button):
        from core.newcomer_routes import show_route
        await show_route(i, "games")

    @discord.ui.button(label="我的會員卡", emoji="🪪", row=1)
    async def card(self, i, button):
        await route(i, "card")

    @discord.ui.button(label="語音教學", emoji="🎧", row=2)
    async def voice(self, i, button):
        await i.response.send_message(
            "第一次開房？到「開個 Call」選對應遊戲，或選「閒聊開房」。助手會把你移到「進行中」。"
            "開房人留在房內 5 秒後，可在房內文字聊天開啟「房控選單」。\n"
            "回原房請直接在「進行中」選房。再按開房入口會另開新房。空房 120 秒後回收。"
            "看不到遊戲入口？到「頻道與身分組」選擇平台和遊戲，可複選，再到「瀏覽頻道」勾選。",
            ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label="邀請朋友", emoji="🔗", row=2)
    async def invite(self, i, button):
        # The existing invite action can create a persistent link. Reading the guide must not.
        await i.response.send_message(
            "要取得邀請連結，請到「全部功能」→「社群資訊」→「邀請朋友」。"
            "這份指引不會產生連結或傳送邀請。", ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label="通知設定", emoji="🔔", row=2)
    async def notifications(self, i, button):
        settings = "偏好同設定" if language(i.user) == "hk" else "偏好與設定"
        await i.response.send_message(
            f"「全部功能」→「{settings}」→「我的組隊通知」可管理本局提醒和遊戲訂閱。"
            "「下次通知我」只提醒一次，「每次通知我」會持續提醒。查看指引不會改動設定。",
            ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label="語言設定", emoji="🌐", row=3)
    async def preferences(self, i, button):
        cog = i.client.get_cog("LanguagePreferences")
        if cog is None:
            return await i.response.send_message("語言設定暫時無法使用，請稍後再試。", ephemeral=True)
        await cog.menu_entry(i)

    @discord.ui.button(label="聯絡 Helper", emoji="🤝", row=3)
    async def help(self, i, button):
        from core.newcomer_routes import show_route
        await show_route(i, "help")


def original_guide(i):
    from cogs.member_entry import BARTENDER_GUIDE_CHANNEL_ID, BARTENDER_GUIDE_MESSAGE_ID
    return (i.channel_id == BARTENDER_GUIDE_CHANNEL_ID and i.message is not None
            and i.message.id == BARTENDER_GUIDE_MESSAGE_ID and not i.message.webhook_id
            and not i.message.flags.ephemeral and i.client.user is not None
            and i.message.author.id == i.client.user.id)


async def open_intro(i):
    if not accessible(i):
        return await unavailable(i)
    code = language(i.user)
    title, body = {
        "hk": ("👋 第一次用？想做啲咩？", "想即刻玩就撳「搵隊友」。想搵同好就揀「識新朋友」，睇吓有咩新手友善嘅局。"),
        "tw": ("👋 第一次使用？想先做什麼？", "想馬上玩就按「揪團」。想找同好，可以從「認識新朋友」看看對新手友善的場次。"),
        "neutral": ("👋 第一次使用？想先做什麼？", "想一起玩就按「找隊友」。也可以從「認識新朋友」看看歡迎新手參加的場次。"),
    }[code]
    if not qualified(i.user) or i.user.pending:
        channel = f"<#{config.WELCOME_CHANNEL_ID}>"
        body = (
            f"同意守則後，可以喺聊天頻道打招呼、搵隊友。\n去 {channel} 任何一張歡迎卡撳「我是人類」，就可以用助手約局同睇公會目錄。"
            if code == "hk" else
            f"同意守則後，可以在聊天頻道打招呼、找隊友。\n在 {channel} 任何一張歡迎卡按「我是人類」，即可用助手約局和查看公會目錄。"
        )
    footer = "只有你看到這個選單，查看不會報名或通知其他人。"
    if original_guide(i):
        from features.ai_entry import guide_hint
        title = TITLE
        body += ("\n\n平台同遊戲可以揀多過一款。搵唔到已揀嘅分類？去「頻道與身分組」→「瀏覽頻道」剔返想睇嘅頻道。"
                 if code == "hk" else
                 "\n\n平台和遊戲都可複選。找不到已選的分類？到「頻道與身分組」→「瀏覽頻道」勾選想看的頻道。")
        body += guide_hint(i, code)
        view = GuideIntro(i, code)
    else:
        view = Intro(i, code)
    if not i.app_permissions.embed_links:
        return await show_private_menu(i, content=f"**{title}**\n{body}\n{footer}", view=view)
    embed = discord.Embed(title=title, description=body, colour=0xEFAB57)
    embed.set_footer(text=footer)
    await show_private_menu(i, embed=embed, view=view, banner="assistant")
