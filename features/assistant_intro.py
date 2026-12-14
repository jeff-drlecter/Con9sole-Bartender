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
TITLE = "🍸 認識你的俱樂部助手"
GUIDE = (
    "今晚想玩，還沒找到人？按「找隊友」看看有哪些約局。\n\n"
    "🎮 **找隊友**　有時間就約一局，還沒決定也可以先揪人，再一起選時間。\n"
    "⚙️ **選擇遊戲和語言**　從主選單的「偏好與設定」調整遊戲分區和助手的用語。\n"
    "🎧 **開語音房**　到遊戲分區加入「開一個小隊 call」，助手就會建立語音房。\n"
    "🪪 **認識彼此**　從會員卡設定遊戲 ID，雙方同意後才在招募卡私下交換。\n"
    "🤝 **再玩一局**　從賽後紀念票讚賞隊友，或看看誰也想再玩。\n"
    "🎲 **等人時**　到「俱樂部娛樂」玩小遊戲，或到遊戲分區查看官方更新。\n\n"
    "🎮 **比對目前遊戲**\n在私人 Live Board 按「比對目前遊戲」，看看有沒有漏選的遊戲專區。結果只有你看得到，不會自動加入專區、報名或通知他人。\n即使沒有按下按鈕，Discord 也可能將你在伺服器分享的即時活動傳給助手，並暫存在記憶體。助手只在你按下時比對，不記錄遊玩歷史。你可以在 Discord 隱私設定中關閉活動分享。\n\n"
    "💡 **不用記指令**\n在聊天頻道單獨提及 **@Con9sole｜俱樂部助手**，就能開啟選單。"
    "手機長按或電腦右鍵點選玩家的訊息，選 Apps →「查看會員卡」。"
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
    view = GuideActions()
    intro = discord.ui.Button(label="認識助手", emoji="👋", style=discord.ButtonStyle.primary,
                              custom_id="entry:intro:v2", row=0)
    intro.callback = open_intro
    view.add_item(intro)
    view.add_item(MainMenuButton(row=0))
    embed = discord.Embed(title=TITLE, description=GUIDE, colour=0xEFAB57)
    artwork = banner_file(embed, "assistant", i) if i.app_permissions.embed_links else None
    return dict(content=None if i.app_permissions.embed_links else f"**{TITLE}**\n{GUIDE}",
                embeds=[embed] if i.app_permissions.embed_links else [],
                attachments=[artwork] if artwork else [], view=view, allowed_mentions=NONE)


class Intro(SafeView):
    def __init__(self, i, code):
        super().__init__(timeout=14 * 60)
        self.owner, self.channel = i.user.id, i.channel_id
        if code == "hk":
            self.team.label, self.friends.label = "搵隊友", "識新朋友"
        elif code == "tw":
            self.team.label, self.friends.label = "揪團", "認識新朋友"
        menu = MainMenuButton(row=2)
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
    view = Intro(i, code)
    if not i.app_permissions.embed_links:
        return await show_private_menu(i, content=f"**{title}**\n{body}\n{footer}", view=view)
    embed = discord.Embed(title=title, description=body, colour=0xEFAB57)
    embed.set_footer(text=footer)
    await show_private_menu(i, embed=embed, view=view, banner="assistant")
