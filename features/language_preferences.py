"""Deterministic, role-backed wording preferences; never infer location."""
from __future__ import annotations

import aiohttp
import discord

from features.role_audit_reason import encode_role_audit_reason

ROLE_NAMES = {"hk": "語境偏好｜香港", "tw": "語境偏好｜台灣"}
from features.onboarding_wording import LANGUAGE_TITLE
PROMPT_TITLE = LANGUAGE_TITLE


def language(member) -> str:
    names = {r.name for r in getattr(member, "roles", []) if not getattr(r, "managed", True) and getattr(getattr(r, "permissions", None), "value", None) == 0}
    selected = [code for code, name in ROLE_NAMES.items() if name in names]
    # No choice (or conflicting roles) must not silently imply a regional choice.
    return selected[0] if len(selected) == 1 else "neutral"


async def fetch_language_role_overwrites(guild):
    """Inspect every fresh raw channel, including types discord.py cannot build."""
    try:
        rows = await guild._state.http.get_all_guild_channels(guild.id)
    except (discord.HTTPException, OSError, aiohttp.ClientError) as exc:
        raise ValueError("未能讀取頻道權限；請稍後再試。") from exc

    def number(value, minimum=0):
        if not (type(value) is int or isinstance(value, str) and value.isascii() and value.isdecimal()):
            raise ValueError
        value = int(value)
        if value < minimum:
            raise ValueError
        return value

    try:
        # These entry points run in a guild channel, so an empty list is suspect.
        if not isinstance(rows, list) or not rows:
            raise ValueError
        seen, role_ids = set(), set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            channel_id = number(row['id'], 1)
            if (channel_id in seen or number(row.get('guild_id', guild.id), 1) != guild.id
                    or type(row['type']) is not int or row['type'] < 0):
                raise ValueError
            seen.add(channel_id)
            # Discord may omit overwrites; discord.py likewise treats this as [].
            overwrites = row.get('permission_overwrites', [])
            if not isinstance(overwrites, list):
                raise ValueError
            for overwrite in overwrites:
                if not isinstance(overwrite, dict):
                    raise ValueError
                target_id = number(overwrite['id'], 1)
                if type(overwrite['type']) is not int or overwrite['type'] not in (0, 1):
                    raise ValueError
                # Match discord.py's zero defaults, but reject explicit bad values.
                number(overwrite.get('allow', 0))
                number(overwrite.get('deny', 0))
                if overwrite['type'] == 0:
                    role_ids.add(target_id)
        return role_ids
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("未能確認頻道權限資料；請管理員檢查。") from exc


def preference_roles(roles, role_overwrite_ids):
    result = {}
    for code, name in ROLE_NAMES.items():
        found = [r for r in roles if r.name == name]
        if len(found) != 1 or found[0].managed or found[0].permissions.value:
            raise ValueError("語境角色缺少、重複或含有權限；請管理員先檢查。")
        if found[0].id in role_overwrite_ids:
            raise ValueError("語境角色含有頻道權限覆寫；請管理員檢查，未派發角色。")
        result[code] = found[0]
    return result


# Only translate known Bot-owned menu copy, never names, submissions or public cards.
TW = {
    "今日小任務、吧枱排單 (Beta)、買大細／圍骰、21 點、鬥大點數、飲一杯、請人飲、加油及無名告白。\n🍹 自己飲每日首杯免費，之後每杯 5 俱樂部幣。賜酒免費不限杯數。":
        "每日小任務、吧台排單 (Beta)、猜大小／圍骰、21 點、鬥大點數、喝一杯、請客喝一杯、加油與匿名告白。\n🍹 自己喝每天首杯免費，之後每杯 5 俱樂部幣。請客免費不限杯數。",
    "約一局、查看會員卡，或輕鬆喝一杯。\n本局提醒及遊戲訂閱可在「我的組隊通知」管理。":
        "約一局、查看會員卡，或輕鬆喝一杯。\n本局提醒及遊戲訂閱可在「我的組隊通知」管理。",
    "吧枱": "吧台", "Con9sole 吧枱": "Con9sole 吧台", "飲杯嘢，定搵人開局？": "喝一杯，還是找人一起玩？",
    "飲一杯": "喝一杯", "請人飲": "請客喝一杯", "搵人玩": "找人一起玩",
    "幫人打氣": "幫別人加油", "打氣": "加油", "小隊 call 控制": "小隊語音管理",
    "小隊 call": "小隊語音", "自選頻道與身份": "自選頻道與身分組",
    "揀一類玩法繼續。我的紀錄、社群排行、社群互動、資訊與設定。\n小任務隨心參與，唔做都唔影響吧枱功能。":
        "選擇一類功能繼續：我的紀錄、社群排行、社群互動、資訊與設定。\n每日任務自由參加，不完成也能使用吧台功能。",
    "查看會員卡、收藏進度、酒吧紀錄及已解鎖稱號。\n收藏內可查看里程碑同主題酒單。":
        "查看會員卡、收藏進度、酒吧紀錄及已解鎖稱號。\n收藏中可以查看里程碑與主題酒單。",
    "等級總榜、本週參與同酒吧收藏，各有一份紀錄。": "查看等級總榜、本週參與及酒吧收藏排名。",
    "送句打氣，或者去公海傾下遊戲以外嘅話題。": "幫大家加油，或到公海聊聊遊戲以外的話題。",
    "揀選想睇嘅內容、邀請朋友，或者查看社群資訊同使用說明。": "選擇想看的內容、邀請朋友，或查看社群資訊與使用說明。",
}

HK = {
    "查看會員卡、排行榜、收藏進度、酒吧紀錄及已解鎖稱號。": "睇會員卡、排行榜、收藏進度、酒吧紀錄同已解鎖稱號。",
    "邀請朋友、瀏覽 IG 與 Threads，或查看使用說明與公開討論區。": "邀請朋友、睇 IG 同 Threads，或者睇使用說明同公海討論區。",
    "等級、每週參與、邀請朋友與酒吧收藏排行榜。": "等級、每週參與、邀請朋友同酒吧收藏排行榜。",
    "「今晚有空」可私下查看還有名額的約局，不會自動報名或通知隊友。組隊通知與語言可在「偏好與設定」調整。":
        "撳「今晚有空」可以私下睇仲有位嘅局，唔會自動報名或通知隊友。組隊通知同語言可以喺「偏好同設定」改。",
    "「今晚有空」可私下查看約局，不會自動報名或通知隊友。":
        "撳「今晚有空」可以私下睇約局，唔會自動報名或通知隊友。",
    "「今晚有空」可私下查看還有名額的約局，不會自動報名或通知隊友。想參加，請到約局原卡報名。":
        "撳「今晚有空」可以私下睇仲有位嘅局，唔會自動報名或通知隊友。想參加就去約局原卡報名。",
    "約一局、查看會員卡，或輕鬆喝一杯。\n本局提醒及遊戲訂閱可在「我的組隊通知」管理。":
        "約一局、睇會員卡，或者飲杯嘢。\n呢局提醒同遊戲訂閱都可以喺「我的組隊通知」管理。",
    "查看紀錄、參與互動，或調整個人設定。\n今日小任務亦可從會員卡進入，自由參加。":
        "睇紀錄、參與互動，或者改個人設定。\n今日小任務亦可以由會員卡入，自由參加。",
}


def menu_text(text: str, code: str) -> str:
    if code == "hk":
        return HK.get(text, text)
    if text in TW:
        return TW[text]
    # Labels/titles with emoji prefixes only; no general substring replacement.
    for hk, tw in TW.items():
        if text.endswith(hk) and len(text) - len(hk) <= 4:
            return text[:-len(hk)] + tw
    from features.wording import text_for_code
    return text_for_code(code, text)


def localize_menu(member, embed=None, view=None):
    code = language(member)
    if embed is not None:
        embed = embed.copy()
        if embed.title:
            embed.title = menu_text(embed.title, code)
        if embed.description:
            embed.description = menu_text(embed.description, code)
    if view is not None:
        from features.wording import view_copy
        view_copy(member, view)
        for child in view.children:
            if isinstance(child, discord.ui.Button) and child.label:
                child.label = menu_text(child.label, code)
    return embed, view


def serialize_prompts(onboarding):
    """discord.py edit_onboarding renumbers prompts and omits option IDs: preserve both."""
    return [{**p.to_dict(id=p.id), "id": str(p.id),
             "options": [{**o.to_dict(), "id": str(o.id), "role_ids": list(map(str, o.role_ids)), "channel_ids": list(map(str, o.channel_ids))} for o in p.options]}
            for p in onboarding.prompts]


NEWS_PROMPT_ID = "1426676369567387826"


def make_room_for_language(prompts):
    """Keep four pre-join questions; move only the known news preference post-join."""
    import copy
    result = copy.deepcopy(prompts)
    if sum(bool(p.get("in_onboarding")) for p in result) >= 4:
        news = next((p for p in result if p["id"] == NEWS_PROMPT_ID and p.get("in_onboarding")), None)
        if news is None or sum(bool(p.get("in_onboarding")) for p in result) != 4:
            raise ValueError("入服前問題已滿，未找到可移到入服後的原有新聞選項；未覆寫。")
        news["in_onboarding"] = False
    return result


class LanguageView(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        for code, label in (("hk", "香港語境"), ("tw", "台灣語境")):
            button = discord.ui.Button(label=label, custom_id=f"language:{code}")
            async def callback(interaction, selected=code):
                await self.choose(interaction, selected)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("請開啟自己的 /menu。", ephemeral=True)
        return False

    async def choose(self, interaction, code):
        if interaction.user.id != self.owner_id or interaction.guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        cog = interaction.client.get_cog("LanguagePreferences")
        async with cog.lock:
            try:
                import config
                if interaction.guild_id != config.GUILD_ID:
                    raise ValueError("只限指定社群使用。")
                roles = preference_roles(await interaction.guild.fetch_roles(), await fetch_language_role_overwrites(interaction.guild))
                member = await interaction.guild.fetch_member(interaction.user.id)
                me = await interaction.guild.fetch_member(interaction.client.user.id)
                if any(r >= me.top_role for r in roles.values()):
                    raise ValueError("Bot 無法管理語境角色，請管理員檢查角色排序。")
                # Per-role endpoints preserve concurrent unrelated role assignments.
                grant_reason = encode_role_audit_reason(interaction.user.id, "self", "language_grant")
                revoke_reason = encode_role_audit_reason(interaction.user.id, "self", "language_revoke")
                await member.add_roles(roles[code], reason=grant_reason)
                await member.remove_roles(roles["hk" if code == "tw" else "tw"], reason=revoke_reason)
                fresh = await interaction.guild.fetch_member(member.id)
                selected = {r.id for r in fresh.roles} & {r.id for r in roles.values()}
                if selected != {roles[code].id}:
                    raise ValueError("未能確認設定，請重新開啟語境選單再試。")
                from features.card_art import banner_file
                from features.menu_embeds import build_quick_bar_embed
                from features.menu_views import QuickBarView
                from features.menu_helpers import can_use_admin
                view = QuickBarView(interaction.client.get_cog("Menu"), include_admin=can_use_admin(fresh), private_home=True)
                embed, view = localize_menu(fresh, build_quick_bar_embed(fresh), view)
                artwork = banner_file(embed, "classic", interaction)
                await interaction.followup.send("已切換香港語境。" if code == "hk" else "已切換為台灣用語。",
                                                embed=embed, view=view, ephemeral=True, files=[artwork] if artwork else [])
            except (ValueError, discord.HTTPException) as exc:
                await interaction.followup.send(f"設定未完成：{exc}", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
