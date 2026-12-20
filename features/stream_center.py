"""Member Twitch promotion requests. Public messages never contain applications."""
from __future__ import annotations

import asyncio
import copy
import sqlite3
import time

import aiohttp
import discord

import config
from core import stream_applications as apps
from core.card_navigation import MainMenuButton
from core.permissions import is_server_admin
from core.private_source import SourceUnavailable, fresh_member
from core.stream_classification import classify, refresh_group
from core.stream_subscriptions import identity
from core.twitch_alerts import normalize_login
from core.ui import SafeModal, SafeView
from features.card_art import banner_file
from features.streamer_role import grant_streamer_role

NONE = discord.AllowedMentions.none()
ADMIN_CHANNEL = 1425054477597016084
PURPLE = 0x9146FF
BRAND = discord.ButtonStyle.primary
RED = discord.ButtonStyle.danger
STALE = "資料已變更，請重新開啟直播中心。"
RULES = ("請只申請自己管理的 Twitch 頻道，並遵守社群規則。管理員會核對頻道歸屬。\n"
         "成員與友台的直播卡都會靜音發布。開台提醒請在 Twitch 開啟。首次檢查不補發。\n"
         "「我的宣傳」可撤回申請、取消宣傳或申請更換帳號。取消不會刪除過往通知。")
STATUS = {"pending": "等待管理員審核", "changes": "請補充資料後重新提交", "rejected": "未獲批准",
          "approved": "已批准", "cancelled": "已取消"}


def group_text(state, group):
    if group == "member":
        return "成員台（每 5 分鐘檢查）"
    if group == "partner":
        return f"友台（每 {state['partner_minutes']} 分鐘檢查）"
    return "待核對 Twitch 顯示名稱"


def classification_rules(state):
    return (f"Twitch 顯示名稱以「家用夠の」開頭，例如「家用夠の小明」，歸入{group_text(state, 'member')}；"
            f"其他名稱歸入{group_text(state, 'partner')}。")


def clean(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(" ".join(value.split())))


def link(login):
    return f"[{login}](https://www.twitch.tv/{login})"


def live(e):
    return (e.get("stream_id") and e["initialized"] and
            time.time() - e["last_check"] < 60 * 125)


def card_stream(embed, client, guild_id, uid):
    if guild_id != config.GUILD_ID or not client:
        return
    cog = client.get_cog("StreamAlerts")
    s = getattr(getattr(cog, "store", None), "state", None)
    if not isinstance(s, dict) or not s.get("enabled"):
        return
    login = apps.owned(s, uid)
    e = s["entries"].get(login, {})
    if e.get("enabled") and e.get("show_on_card"):
        embed.add_field(name="🔴 直播中" if live(e) else "🟣 俱樂部直播主", value=link(login), inline=False)


def current(i, owner=None, admin=False):
    if (i.guild_id != config.GUILD_ID or not i.guild or i.guild.id != config.GUILD_ID or
            i.user.bot or (owner is not None and i.user.id != owner) or
            (admin and not is_server_admin(i.user))):
        raise ValueError("請使用原本的帳號及所需權限，在俱樂部內操作。")
    cog = i.client.get_cog("StreamAlerts")
    if not cog or not cog.store:
        raise ValueError("直播中心暫時無法使用。")
    return cog


async def private(i, text, *, view=None, embed=None):
    send = i.followup.send if i.response.is_done() else i.response.send_message
    kwargs = {"view": view} if view is not None else {}
    await send(text, embed=embed, ephemeral=True, allowed_mentions=NONE, suppress_embeds=embed is None, **kwargs)


async def guarded(i, action, *, owner=None, admin=False):
    try:
        cog = current(i, owner, admin)
        await action(i, cog)
    except ValueError as exc:
        await private(i, str(exc))
    except (sqlite3.Error, RuntimeError, SourceUnavailable, aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException, OSError):
        await private(i, "暫時無法完成核對，請重新查看最新狀態。")


async def lookup(cog, login):
    if not cog.api:
        raise ValueError("Twitch 暫時無法使用，請稍後再試。")
    result = await cog.api.get("users", [("login", login)])
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise ValueError("未能確認唯一的 Twitch 頻道，請檢查帳號或網址。")
    user = data[0]
    tid, display = identity({"user_id": user.get("id")}), user.get("display_name")
    if user.get("login") != login or not tid:
        raise ValueError("未能核對 Twitch 頻道，請稍後再試。")
    if not classify(display):
        raise ValueError("未能核對 Twitch 顯示名稱，請稍後再試。")
    return tid, display


def limit_lookup(cog, uid):
    now = time.monotonic()
    if now - cog.preview_times.get(uid, -100) < 15:
        raise ValueError("請等 15 秒再核對 Twitch 帳號。")
    if len(cog.preview_times) > 100:
        cog.preview_times = {k: t for k, t in cog.preview_times.items() if now - t < 15}
    cog.preview_times[uid] = now


def change(cog, fn, *args, **kwargs):
    """Caller holds the polling lock. Publish only the committed snapshot."""
    proposed = copy.deepcopy(cog.store.state)
    result = fn(proposed, *args, **kwargs)
    cog.store.commit(proposed)
    return result


async def member(guild, uid):
    who = await fresh_member(guild, uid)
    if who.id != uid or who.bot or who.guild.id != config.GUILD_ID:
        raise ValueError(STALE)
    return who


async def write(i, cog, fn, *args, admin=False, target=None, identity=None, **kwargs):
    await i.response.defer(ephemeral=True, thinking=True)
    async with cog.lock:
        if current(i, admin=admin) is not cog:
            raise ValueError(STALE)
        if identity:
            login, tid = identity
            if (await lookup(cog, login))[0] != tid:
                raise ValueError("Twitch 帳號已變更，請重新核對後配對。")
        if target is not None:
            await member(i.guild, target)
        actor = await member(i.guild, i.user.id)
        if admin and not is_server_admin(actor):
            raise ValueError("需要伺服器管理權限。")
        if current(i, admin=admin) is not cog:
            raise ValueError(STALE)
        return change(cog, fn, *args, **kwargs)


class Actions(SafeView):
    def __init__(self, owner, *, admin=False):
        super().__init__(timeout=840)
        self.owner, self.admin = owner, admin

    def add(self, label, action, style=discord.ButtonStyle.secondary, row=0):
        button = discord.ui.Button(label=label, style=style, row=row)

        async def run(i):
            await guarded(i, action, owner=self.owner, admin=self.admin)

        button.callback = run
        self.add_item(button)


def app_text(a):
    old = f"原頻道　{link(a['old'])}\n" if a["old"] else ""
    return (f"{old}申請頻道　{link(a['login'])}（{clean(a['display'])}）\n"
            f"遊戲　{clean(a['games']) or '未填'}　語言　{clean(a['language'])}\n"
            f"介紹　{clean(a['bio']) or '未填'}")


def snapshot(s, uid):
    login = apps.owned(s, uid)
    return (login, s["entries"].get(login, {}).get("binding_id", ""),
            s.get("applications", {}).get(str(uid), {}).get("id", ""))


async def notify_admin(cog, text):
    # Only a generic prompt in the fixed staff channel. Details require a fresh admin check.
    channel = cog.bot.get_channel(ADMIN_CHANNEL)
    if (not channel or channel.guild.id != config.GUILD_ID or
            channel.permissions_for(channel.guild.default_role).view_channel):
        return False
    try:
        await channel.send(text, silent=True, allowed_mentions=NONE)
        return True
    except discord.HTTPException:
        return False


class Application(SafeModal, title="直播宣傳申請"):
    login = discord.ui.TextInput(label="Twitch 帳號或網址", max_length=80)
    games = discord.ui.TextInput(label="主要遊戲（可用逗號分隔）", max_length=80, required=False)
    language = discord.ui.TextInput(label="直播語言", placeholder="廣東話、國語或其他", max_length=40)
    bio = discord.ui.TextInput(label="簡短介紹", max_length=100, style=discord.TextStyle.paragraph, required=False)

    def __init__(self, uid, state):
        super().__init__(timeout=840)
        self.uid, self.expected = uid, snapshot(state, uid)
        previous = state.get("applications", {}).get(str(uid), {})
        if previous.get("status") == "changes":
            self.login.default = previous["login"]
        for field in ("games", "language", "bio"):
            getattr(self, field).default = previous.get(field) or None

    async def on_submit(self, i):
        await guarded(i, self.preview, owner=self.uid)

    async def preview(self, i, cog):
        await i.response.defer(ephemeral=True, thinking=True)
        login = normalize_login(str(self.login))
        limit_lookup(cog, self.uid)
        tid, display = await lookup(cog, login)
        fields = (self.uid, login, display, str(self.games), str(self.language), str(self.bio), tid)
        old = self.expected[0]
        if login == old:
            raise ValueError("這已是目前的宣傳帳號，請輸入新的 Twitch 帳號。")

        def apply(s):
            if snapshot(s, self.uid) != self.expected:
                raise ValueError(STALE)
            app = apps.submit(s, *fields, old=old)
            if not old:
                app["streamer_role_notice"] = "v1"
            return app

        draft = apply(copy.deepcopy(cog.store.state))

        async def confirm(inter, active):
            await write(inter, active, apply)
            await notify_admin(active, "📺 有新的直播宣傳申請。請到「直播名單 → 審核申請」查看。")
            await private(inter, "已提交審核，可在「我的宣傳」查看進度。" + ("原頻道在批准前維持不變。" if old else ""))

        view = Actions(self.uid)
        view.add("確認申請", confirm, BRAND)
        async def edit(inter, active):
            form = Application(self.uid, active.store.state)
            for field in ("login", "language", "games", "bio"):
                getattr(form, field).default = draft[field] or None
            await inter.response.send_modal(form)
        view.add("修改", edit)
        view.add("返回我的宣傳", mine)
        role_notice = "" if old else "\n首次批准後會加入「主播」身份組，其他會員可看到這個身份。"
        await private(i, "**申請預覽 · 尚未提交**\n" + app_text(draft) +
                      f"\n預計分類　{group_text(cog.store.state, classify(display))}。以批准時的顯示名稱為準。\n" +
                      classification_rules(cog.store.state) +
                      "\n申請資料只供本人及管理員查看。批准後 Twitch 頻道會公開宣傳，會員卡另行選擇展示。"
                      + role_notice + "\nTwitch 查詢只確認頻道存在，管理員會另行確認歸屬。", view=view)


async def start(i, cog):
    s = cog.store.state
    if s.get("applications", {}).get(str(i.user.id), {}).get("status") == "pending":
        return await mine(i, cog)
    await i.response.send_modal(Application(i.user.id, s))


async def mine(i, cog):
    s, uid = cog.store.state, i.user.id
    login, binding, key = snapshot(s, uid)
    e = s["entries"].get(login)
    app = s.get("applications", {}).get(str(uid), {})
    pending = app.get("status") in ("pending", "changes")
    lines = ["**我的宣傳**"]
    view = Actions(uid)

    def cancel_action(remove):
        async def ask(inter, active):
            async def confirm(event, service):
                def cancel(state):
                    if snapshot(state, uid) != (login, binding, key):
                        raise ValueError(STALE)
                    apps.cancel(state, uid, login if remove else "", key if pending else "",
                                binding_id=binding if remove else "")
                await write(event, service, cancel)
                await private(event, "已取消宣傳，保留過往通知。" if remove else "已撤回這份申請。")

            check = Actions(uid)
            check.add("確認取消宣傳" if remove else "確認撤回申請", confirm, RED)
            check.add("返回", mine)
            await private(inter, (f"停止宣傳 **{login}**，同時取消相關申請及會員卡展示？" if remove
                                  else f"撤回 **{app['login']}** 的申請？現有宣傳不變。"), view=check)
        return ask

    if e:
        group = group_text(s, e["group"])
        lines.append(f"{link(login)} · {group} · " + ("啟用中" if e["enabled"] and s["enabled"] else "已暫停"))
        visible = bool(e.get("show_on_card"))
        consent = e.get("card_revision", 0)

        async def showcase(inter, active):
            def set_card(state):
                if snapshot(state, uid)[:2] != (login, binding):
                    raise ValueError(STALE)
                row = state["entries"][login]
                if row.get("card_revision", 0) != consent:
                    raise ValueError(STALE)
                row.update(show_on_card=not visible, card_revision=consent+1)
            await write(inter, active, set_card)
            await mine(inter, active)

        view.add("從會員卡隱藏" if visible else "在會員卡公開 Twitch", showcase, row=1)
        if binding and e.get("twitch_id") and not e.get("identity_issue"):
            expected, tid = version(e), e["twitch_id"]

            def check_binding(state):
                row = state["entries"].get(login)
                if (version(row) != expected or row.get("owner_id") != uid or
                        row.get("twitch_id") != tid or row.get("identity_issue")):
                    raise ValueError(STALE)

            async def recheck(inter, active):
                await inter.response.defer(ephemeral=True, thinking=True)
                async with active.lock:
                    check_binding(active.store.state)
                    limit_lookup(active, uid)
                    actual, display = await lookup(active, login)
                    await member(inter.guild, uid)
                    if actual != tid or current(inter, owner=uid) is not active:
                        raise ValueError(STALE)
                    check_binding(active.store.state)

                    def update(state):
                        group = refresh_group(state, login, dict(id=actual, login=login, display_name=display))
                        if not group:
                            raise ValueError(STALE)
                        return group

                    updated = change(active, update)
                await private(inter, f"已核對 {clean(display)} · {group_text(active.store.state, updated)}。"
                              "本場直播卡及宣傳開關維持不變。")

            view.add("重新核對名稱", recheck, row=1)
            lines.append("改名後可按「重新核對名稱」更新分類。")
        view.add("取消宣傳", cancel_action(True), RED, row=1)
    else:
        lines.append("沒有已配對的宣傳。如已在名單，請由管理員配對 Discord 帳號。")
    if app:
        lines.append(STATUS[app["status"]] + (" · " + link(app["login"]) if pending else ""))
    if app.get("status") != "pending":
        view.add("補充資料" if pending else "更改 Twitch ID" if login else "自薦開台", start, BRAND)
    if pending:
        view.add("撤回申請", cancel_action(False))
    view.add("重新整理", mine)
    view.add_item(MainMenuButton(row=2))
    await private(i, "\n".join(lines), view=view)


async def rules(i, cog):
    await private(i, RULES + "\n" + classification_rules(cog.store.state))


async def directory(i, cog, *, partners=False, page=0):
    s = cog.store.state
    rows = []
    for login, e in sorted(s["entries"].items()):
        # Reclassification does not move an existing card or a reserved send.
        if e.get("message_id") or e.get("message_channel"):
            source = e.get("message_channel")
        elif e.get("pending"):
            source = e["pending"].get("channel")
        else:
            source = s[e["group"] + "_channel"]
        channel = i.guild.get_channel(source) if source else None
        if not channel or not channel.permissions_for(i.user).view_channel or not e["enabled"]:
            continue
        if (partners and e["group"] == "partner") or (not partners and s["enabled"] and live(e)):
            rows.append(link(login))
    view = Actions(i.user.id)
    page = min(page, max(0, (len(rows) - 1) // 12))
    for label, offset in (("上一頁", -1), ("下一頁", 1)):
        if 0 <= (page + offset) * 12 < len(rows):
            async def navigate(inter, service, dest=page + offset):
                await directory(inter, service, partners=partners, page=dest)
            view.add(label, navigate)
    view.add("我的宣傳", mine)
    view.add_item(MainMenuButton(row=1))
    title = "合作友台" if partners else "正在直播 · 依最近一次檢查"
    lines = rows[page * 12:page * 12 + 12] or ["目前沒有可顯示的頻道。"]
    await private(i, None, embed=discord.Embed(title=title, description="\n".join(lines), colour=PURPLE), view=view)


class CenterPanel(SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="自薦開台", emoji="📺", custom_id="stream:center:apply", style=BRAND)
    async def apply(self, i, button):
        await guarded(i, start)

    @discord.ui.button(label="我的宣傳", emoji="📋", custom_id="stream:center:mine")
    async def manage(self, i, button):
        await guarded(i, mine)

    @discord.ui.button(label="宣傳規則", custom_id="stream:center:rules")
    async def policy(self, i, button):
        await guarded(i, rules)

    @discord.ui.button(label="我的開台提醒", emoji="🔔", custom_id="stream:center:follows", row=1)
    async def subscriptions(self, i, button):
        from features.stream_follows import preferences
        await guarded(i, preferences)

    @discord.ui.button(label="正在直播", emoji="🔴", custom_id="stream:center:live", row=1)
    async def live_now(self, i, button):
        await guarded(i, directory)

    @discord.ui.button(label="合作友台", emoji="🤝", custom_id="stream:center:partners", row=1)
    async def partners(self, i, button):
        await guarded(i, lambda event, cog: directory(event, cog, partners=True))


def center_card(i):
    embed = discord.Embed(title="📺 直播主自薦中心", colour=PURPLE, description=(
        "第一次開台？歡迎分享你的遊戲實況，讓港台玩家一起看、一起玩。\n"
        "**Twitch · 免費申請 · 不限粉絲數**\n"
        "審核通過後，助手會分享新直播。已在名單？到「我的宣傳」更改帳號或取消。"))
    embed.set_footer(text="申請及管理畫面只有你看得到")
    banner = banner_file(embed, "arcade", i)
    return dict(embed=embed, files=[banner] if banner else [], view=CenterPanel(), allowed_mentions=NONE)


class CenterButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="直播中心", emoji="📺", row=3, custom_id="stream:center:open")

    async def callback(self, i):
        async def show(event, cog):
            await event.response.send_message(**center_card(event), ephemeral=True)
        await guarded(i, show)


def role_disclosed(app):
    # Legacy pending requests predate the public role notice.
    return not app["old"] and app.get("streamer_role_notice") == "v1"


def pending(s):
    return [(int(uid), a) for uid, a in s.get("applications", {}).items() if a["status"] == "pending"]


async def require_admin(i, cog):
    actor = await member(i.guild, i.user.id)
    if not is_server_admin(actor) or current(i, admin=True) is not cog:
        raise ValueError("需要伺服器管理權限。")


async def queue(i, cog, page=0):
    if not i.response.is_done():
        await i.response.defer(ephemeral=True, thinking=True)
    await require_admin(i, cog)
    rows = pending(cog.store.state)
    if not rows:
        return await private(i, "目前沒有待審申請。")
    uid, a = copy.deepcopy(rows[page % len(rows)])
    view = Actions(i.user.id, admin=True)

    def decide(decision, *, confirmed_until=None, proof=None):
        async def handle(event, active):
            await event.response.defer(ephemeral=True, thinking=True)
            approve = decision == "approve"
            outcome = decision
            token = proof
            if approve:
                # Supersede older confirmations before waiting for Twitch, even if lookup fails.
                if active.store.state.get("applications", {}).get(str(uid)) != a:
                    raise ValueError(STALE)
                active.review_checks = {item["id"]: active.review_checks[item["id"]]
                                        for _, item in pending(active.store.state)
                                        if item["id"] in active.review_checks}
                token = active.review_checks[a["id"]] = object()
                tid, display = await lookup(active, a["login"])
                if tid != a["twitch_id"]:
                    raise ValueError("Twitch 帳號已變更，請退回申請重新核對。")
                outcome = classify(display)
            async with active.lock:
                if approve or confirmed_until is not None:
                    await member(event.guild, uid)
                await require_admin(event, active)
                if active.store.state.get("applications", {}).get(str(uid)) != a:
                    raise ValueError(STALE)
                if token is not None and active.review_checks.get(a["id"]) is not token:
                    raise ValueError(STALE)
                if confirmed_until is not None and time.monotonic() >= confirmed_until:
                    raise ValueError(STALE)
                if approve and outcome != classify(a["display"]):
                    # No second Twitch request. Confirm this exact, short-lived result only.
                    check = Actions(event.user.id, admin=True)
                    check.timeout = 60
                    check.add("確認新分類並批准", decide(outcome, confirmed_until=time.monotonic() + 60, proof=token), BRAND)
                    check.add("返回審核", lambda inter, service: queue(inter, service, page))
                    return await private(event, f"{link(a['login'])} 的顯示名稱已改為 {clean(display)}，"
                                         f"將歸入{group_text(active.store.state, outcome)}。"
                                         "請在 60 秒內確認。", view=check)
                result = change(active, apps.review, uid, a["id"], outcome)
                active.review_checks.pop(a["id"], None)
                notice = "已處理申請 · " + STATUS[result["status"]]
                if result["status"] == "approved":
                    notice += " · " + group_text(active.store.state, outcome)
                    if role_disclosed(a):
                        bot_id = getattr(getattr(event.client, "user", None), "id", None)
                        notice += "\n" + await grant_streamer_role(event.guild, uid, bot_id)
            await private(event, notice)
            await queue(event, active)
        return handle

    if uid != i.user.id:
        view.add("確認歸屬並更換" if a["old"] else "確認歸屬並批准", decide("approve"), BRAND)
        view.add("請補充資料", decide("changes"))
        view.add("拒絕", decide("rejected"), RED)
    if len(rows) > 1:
        view.add("下一份", lambda event, active: queue(event, active, page + 1), row=1)
    applicant = i.guild.get_member(uid)
    name = clean(applicant.display_name) if applicant else "未能取得名稱"
    joined = getattr(applicant, "joined_at", None)
    since = f" · <t:{int(joined.timestamp())}:d> 加入" if joined else ""
    ledger = getattr(i.client.get_cog("CommunityLevels"), "ledger", None)
    if ledger is not None:
        try:
            level, _, _ = await asyncio.to_thread(ledger.public_card, i.guild_id, uid)
            since += f" · Lv.{level}"
        except (OSError, sqlite3.Error):
            pass
    await require_admin(i, cog)
    if cog.store.state.get("applications", {}).get(str(uid)) != a:
        raise ValueError(STALE)
    note = "請由另一位管理員處理自己的申請。" if uid == i.user.id else "請先核實申請人擁有該 Twitch 頻道。"
    if uid != i.user.id and not a["old"]:
        note += ("批准後會為申請人加入「主播」身份組。" if role_disclosed(a) else
                 "舊申請未確認公開身份，批准後不會自動加「主播」。")
    await private(i, f"**待審申請 · {page % len(rows)+1}/{len(rows)}**\n{name}（Discord ID {uid}）{since}\n"
                  + app_text(a) + f"\n預計分類　{group_text(cog.store.state, classify(a['display']))}。"
                  "批准時重新核對 Twitch 顯示名稱。\n" + note, view=view)


class PairMember(discord.ui.UserSelect):
    def __init__(self, owner, login, revision):
        super().__init__(placeholder="搜尋對應的 Discord 會員", min_values=1, max_values=1)
        self.owner, self.login, self.revision = owner, login, revision

    async def callback(self, i):
        await guarded(i, self.preview, owner=self.owner, admin=True)

    async def preview(self, i, cog):
        await i.response.defer(ephemeral=True, thinking=True)
        uid = self.values[0].id
        who = await member(i.guild, uid)
        tid, display = await lookup(cog, self.login)
        await require_admin(i, cog)
        view = Actions(self.owner, admin=True)

        async def pair(inter, active):
            def apply(s):
                e = s["entries"].get(self.login)
                if not e or e.get("revision") != self.revision:
                    raise ValueError(STALE)
                apps.bind(s, self.login, uid, twitch_id=tid)
            await write(inter, active, apply, admin=True, target=uid, identity=(self.login, tid))
            await private(inter, f"已配對 {self.login} 與 Discord ID {uid}。本人可從「我的宣傳」管理。")

        view.add("確認配對", pair, BRAND)
        await private(i, f"{link(self.login)}（{clean(display)}，Twitch ID {tid}）\n→ {clean(who.display_name)}（Discord ID {uid}）\n"
                      "請先核實本人身分。配對後這位會員可取消宣傳、申請更換帳號，亦可自行公開連結。", view=view)


async def pairing(i, cog, login):
    row = cog.store.state["entries"].get(login)
    if not row or row.get("owner_id"):
        return await private(i, "請先選擇尚未配對的直播主。")
    view = Actions(i.user.id, admin=True)
    view.add_item(PairMember(i.user.id, login, row.get("revision")))
    await private(i, f"為 {link(login)} 配對一位會員。請勿只憑相同名稱認定身分。", view=view)


async def publish(i, cog):
    def valid(event):
        return (isinstance(event.channel, discord.TextChannel) and event.channel.name == "直播相關💬"
                and event.channel.guild.id == config.GUILD_ID and event.permissions.send_messages)
    if not valid(i):
        return await private(i, "請在「直播相關💬」開啟直播名單，再建立入口。")
    view = Actions(i.user.id, admin=True)

    async def confirm(event, active):
        await event.response.defer(ephemeral=True, thinking=True)
        async with active.lock:
            actor = await member(event.guild, event.user.id)
            if event.channel_id != i.channel_id or not valid(event) or not is_server_admin(actor) or current(event, admin=True) is not active:
                raise ValueError(STALE)
            s = active.store.state
            if s.get("center_channel"):
                raise ValueError("入口已建立或等待核對，請先檢查原頻道。")
            change(active, lambda state: state.update(center_channel=event.channel_id))
            try:
                msg = await event.channel.send(**center_card(event), silent=True)
            except discord.HTTPException as exc:
                if exc.status in (400, 403, 404):
                    change(active, lambda state: state.pop("center_channel", None))
                raise
            change(active, lambda state: state.update(center_message=msg.id))
        await private(event, f"已靜音建立入口。{msg.jump_url}")

    view.add("確認靜音發佈", confirm, BRAND)
    await private(i, "在本頻道建立公開的直播主自薦中心？不會提及會員。", view=view)


def version(entry):
    return (entry.get("revision"), entry.get("binding_id")) if entry else None


def fresh_admin(i, cog, login, expected):
    return (i.guild_id == config.GUILD_ID and is_server_admin(i.user) and
            i.client.get_cog("StreamAlerts") is cog and expected is not None and
            version(cog.store.state["entries"].get(login)) == expected)


def departure(cog, uid):
    s = cog.store.state
    if str(uid) in s.get("applications", {}) or apps.owned(s, uid):
        change(cog, apps.leave, uid)


def inactive(e):
    since = e.get("last_live") or e.get("observed_since")
    return bool(e["enabled"] and since and time.time() - since >= 60 * 86400)


def partner_issues(state):
    """Classify existing checks without publishing or changing a listing."""
    issues = []
    for login, entry in state["entries"].items():
        if entry["group"] != "partner":
            continue
        reasons = []
        if entry.get("owner_departed"):
            reasons.append("配對會員已離群")
        elif not entry.get("owner_id"):
            reasons.append("未配對 Discord")
        if entry.get("identity_issue"):
            reasons.append("Twitch 帳號異常")
        elif not entry.get("twitch_id"):
            reasons.append("缺少 Twitch ID")
        if inactive(entry):
            reasons.append("60 天未觀察到直播")
        if reasons:
            status = "啟用" if entry["enabled"] else "停用"
            issues.append(f"`{login}` · {status} · {'、'.join(reasons)}")
    return issues


async def partner_review(i, cog, page=0):
    await i.response.defer(ephemeral=True, thinking=True)
    await require_admin(i, cog)
    rows = partner_issues(cog.store.state)
    page = min(page, max(0, (len(rows) - 1) // 12))
    view = Actions(i.user.id, admin=True)
    if page:
        view.add("上一頁", lambda event, service: partner_review(event, service, page - 1))
    if (page + 1) * 12 < len(rows):
        view.add("下一頁", lambda event, service: partner_review(event, service, page + 1))
    view.add("重新整理", lambda event, service: partner_review(event, service, page))
    lines = [f"**友台待核對 · {len(rows)} 個** · 第 {page + 1} 頁",
             "依現有巡查結果列出，未配對不代表已離群。請回直播名單選擇帳號處理。"]
    lines.extend(rows[page * 12:(page + 1) * 12] or ["目前沒有待核對的友台。"])
    await private(i, "\n".join(lines), view=view)


async def suspend(cog, logins):
    def pause(s):
        for login in logins:
            s["entries"][login].update(enabled=False, initialized=False, identity_issue=True, pending=None)
    change(cog, pause)
    await notify_admin(cog, "📺 有 Twitch 頻道無法核實，已暫停宣傳。請查看直播名單。")


async def check_accounts(cog, due, now):
    """One batched daily identity check during existing polls. Never suspend on API errors."""
    entries = cog.store.state["entries"]
    check = [k for k in due if entries[k].get("twitch_id") and
             now - entries[k].get("identity_check", 0) >= 86400]
    if not check:
        return due, {}
    try:
        result = await cog.api.get("users", [("login", k) for k in check])
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, list) or any(not isinstance(u, dict) or u.get("login") not in check
                                             or not identity({"user_id": u.get("id")}) for u in data):
            raise RuntimeError("Incomplete Twitch profile check")
        profiles = {u["login"]: u for u in data}
        if len(profiles) != len(data) or len({str(u["id"]) for u in data}) != len(data):
            raise RuntimeError("Duplicate Twitch profile")
    except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
        # A failed optional check must not suppress unrelated streams.
        for k in check:
            entries[k]["identity_check"] = now - 86400 + 3600
        return due, dict.fromkeys(check)
    invalid = []
    for k in check:
        e = entries[k]
        e["identity_check"] = now
        profile = profiles.get(k)
        if not profile or str(profile["id"]) != e["twitch_id"]:
            invalid.append(k)
        else:
            e.pop("identity_issue", None)
    if invalid:
        await suspend(cog, invalid)
    return [k for k in due if k not in invalid], profiles


async def check_departures(cog, guild, due):
    """Handle departures missed while disconnected. Cache misses alone never remove a binding."""
    ready = []
    for login in due:
        e = cog.store.state["entries"][login]
        uid = e.get("owner_id")
        if uid and guild.get_member(uid) is None:
            try:
                await guild.fetch_member(uid)
            except discord.NotFound as exc:
                if exc.code != 10007:
                    continue
                departure(cog, uid)
                if e.get("self_applied"):
                    continue
            except (discord.HTTPException, OSError):
                continue
        ready.append(login)
    return ready
