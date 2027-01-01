"""Offline, synthetic Discord conversations. No provider, production adapter or transport."""
from dataclasses import dataclass, field
from weakref import WeakSet
from datetime import datetime, timedelta
from threading import RLock

import discord

from ai_trial import Refused

# The mock knows only these fixtures. Public text is deliberately NOT model output.
TARGETS = {"FC": 201, "TFT": 202}
PUBLIC = {
    ("FC", "開始"): "FC 組隊前，可以先講明位置同開波時間。",
    ("FC", "再講"): "FC 開波前，可以先確認大家嘅平台同版本。",
    ("TFT", "開始"): "TFT 組隊前，可以先講明模式同開局時間。",
    ("TFT", "再講"): "TFT 開局前，可以先確認大家嘅伺服器。",
}
ACTORS = {10: "sim-A", 11: "sim-B"}
LIFETIME = timedelta(minutes=30)
PREVIEW = timedelta(seconds=90)
NOTICE = "只限本人 · 由開啟起最多 30 分鐘，可隨時刪除。重啟即清空。"


@dataclass(frozen=True)
class Access:
    guild: int
    user: int
    verified: bool
    region: bool
    private: bool
    readable: frozenset[int]
    writable: frozenset[int]
    bot_writable: frozenset[int]


@dataclass
class _Chat:
    owner: int
    game: str
    expiry: datetime
    turns: list = field(default_factory=list, repr=False)


@dataclass(frozen=True)
class _Offer:
    chat: object
    turn: int
    expiry: datetime
    target: int
    body: str


_LIST = object()


class FixtureClock:
    """No background polling. Advancing fixture time sweeps even completely idle sessions."""
    def __init__(self, now):
        self.now = now
        self.sessions = WeakSet()

    def __call__(self):
        return self.now

    def advance(self, delta):
        if delta < timedelta():
            raise ValueError("time must advance")
        self.now += delta
        for session in list(self.sessions):
            session.clear_expired()


class PrivateTrial:
    """One local session. All operations use a fresh authorization snapshot under one lock."""
    def __init__(self, ledger, authorize, clock, *, enabled=False):
        self.ledger, self.authorize, self.clock = ledger, authorize, clock
        self.enabled = enabled
        self.lock = RLock()
        self.chats = {}
        self.offers = {}
        clock.sessions.add(self)
        self.outbox = []  # In-memory assertions only. There is no send operation.

    def shutdown(self):
        with self.lock:
            self.enabled = False
            self.clear_expired()

    def clear_expired(self):
        with self.lock:
            now = self.clock()
            for key, chat in list(self.chats.items()):
                if not self.enabled or now >= chat.expiry:
                    self._forget(key)
            for key, offer in list(self.offers.items()):
                if now >= offer.expiry:
                    del self.offers[key]

    def _forget(self, key):
        self.chats.pop(key).turns.clear()
        self.offers = {k: o for k, o in self.offers.items() if o.chat is not key}

    def _access(self, user, key=_LIST, *, posting=False):
        self.clear_expired()
        if self.enabled is not True or type(user) is not int or user not in ACTORS:
            raise Refused("unavailable")
        a = self.authorize(user)
        if (type(a) is not Access or type(a.guild) is not int or a.guild != 1
                or type(a.user) is not int or a.user != user or a.verified is not True
                or a.private is not True or a.region is not True
                or not all(type(group) is frozenset for group in (a.readable, a.writable, a.bot_writable))):
            raise Refused("unavailable")
        if key is _LIST:
            return a
        chat = self.chats.get(key)
        if not chat or chat.owner != user or TARGETS[chat.game] not in a.readable:
            raise Refused("unavailable")
        if posting and TARGETS[chat.game] not in a.writable & a.bot_writable:
            raise Refused("unavailable")
        return chat

    def start(self, user, game):
        with self.lock:
            a = self._access(user)
            if (game not in TARGETS or TARGETS[game] not in a.readable
                    or sum(c.owner == user for c in self.chats.values()) >= 4):
                raise Refused("unavailable")
            key = object()
            self.chats[key] = _Chat(user, game, self.clock() + LIFETIME)
            return key

    def listing(self, user):
        with self.lock:
            a = self._access(user)
            return [(key, c.game, c.expiry) for key, c in self.chats.items()
                    if c.owner == user and TARGETS[c.game] in a.readable]

    def read(self, user, key):
        with self.lock:
            chat = self._access(user, key)
            return tuple(chat.turns)

    def delete(self, user, key):
        with self.lock:
            # A private owner can delete without regaining access to the game's content.
            self._access(user)
            chat = self.chats.get(key)
            if chat is None or chat.owner != user:
                raise Refused("unavailable")
            self._forget(key)

    def question(self, user, key):
        with self.lock:
            chat = self._access(user, key)
            return Form(self, user, key, len(chat.turns))

    def submit(self, user, key, version, request, value):
        with self.lock:
            chat = self._access(user, key)
            if (len(chat.turns) != version or value not in ("開始", "再講", "私人例子")
                    or (value == "再講" and not chat.turns)):
                raise Refused("unavailable")
            # Count the complete synthetic transcript and framing, never truncate across chats.
            context = "\n".join(q + a for q, a in chat.turns) + chat.game + value
            if len(context.encode()) + 512 > 2000:
                raise Refused("new conversation required")
            body = PUBLIC.get((chat.game, value), "合成私人例子，唔可以公開。")
            answer = f"{chat.game} · 第 {version + 1} 回合 · {body}"
            now = self.clock()
            ticket = self.ledger.reserve(ACTORS[user], request, now, choice="terra",
                                         region_confirmed=True)
            self.ledger.settle(ticket.cycle, request, ticket.model, 2000, 1000)
            chat.turns.append((value, answer))
            return answer

    def _public(self, chat, index):
        if type(index) is not int or not 0 <= index < len(chat.turns):
            raise Refused("unavailable")
        prompt, answer = chat.turns[index]
        safe = PUBLIC.get((chat.game, prompt))
        # Fail closed if private material, mentions or any extra text entered the answer.
        if not safe or answer != f"{chat.game} · 第 {index + 1} 回合 · {safe}":
            raise Refused("not separable")
        return safe

    def preview(self, user, key, index):
        with self.lock:
            chat = self._access(user, key, posting=True)
            text = self._public(chat, index)
            token = object()
            target = TARGETS[chat.game]
            self.offers[token] = _Offer(key, index, self.clock() + PREVIEW, target, text)
            return token, target, text

    def decide(self, user, token, *, confirm=False):
        with self.lock:
            offer = self.offers.get(token)
            chat = self.chats.get(offer.chat) if offer else None
            if not chat or chat.owner != user:
                raise Refused("unavailable")
            del self.offers[token]  # A denied attempt cannot spring back after permissions return.
            current = self._access(user, offer.chat, posting=confirm is True)
            if (confirm is not True or self.clock() >= offer.expiry
                    or offer.target != TARGETS[current.game]
                    or self._public(current, offer.turn) != offer.body):
                return False
            # Invalidate every other outstanding preview for this specific answer.
            self.offers = {k: other for k, other in self.offers.items()
                           if other.chat is not offer.chat or other.turn != offer.turn}
            self.outbox.append((offer.target, offer.body, discord.AllowedMentions.none(), True))
            return True


class Form(discord.ui.Modal, title="合成私人提問"):
    def __init__(self, trial, user, key, version):
        super().__init__(timeout=90)
        self.trial, self.owner, self.key, self.version = trial, user, key, version
        self.expires = trial.clock() + PREVIEW
        self.question = discord.ui.TextInput(label="模擬 · Terra 1 點 · 30 分鐘到期",
                                              placeholder="開始、再講、私人例子", max_length=16)
        self.add_item(self.question)

    async def on_submit(self, interaction):
        text = "無法處理，請重新開啟自己的對話。"
        if (not self.is_finished() and interaction.guild_id == 1
                and interaction.user.id == self.owner and self.trial.clock() < self.expires):
            self.stop()
            try:
                answer = self.trial.submit(self.owner, self.key, self.version, interaction.id,
                                           self.question.value)
                text = NOTICE + "\n" + answer
            except Refused:
                pass
        await interaction.response.send_message(text, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


class Consent(discord.ui.View):
    """In-memory private preview. The mock never posts to a Discord channel."""
    def __init__(self, service, user, key, index):
        super().__init__(timeout=90)
        self.service, self.owner = service, user
        with service.lock:
            self.token, target, text = service.preview(user, key, index)
            game = service.chats[key].game
        self.content = f"模擬分享至 {game} 遊戲頻道（{target}）\n{text}"

    async def decide(self, i, confirm):
        result = "預覽已失效，未新增分享。"
        if (not self.is_finished() and i.guild_id == 1 and i.user.id == self.owner
                and i.message is not None and i.message.flags.ephemeral is True):
            self.stop()
            try:
                if self.service.decide(self.owner, self.token, confirm=confirm):
                    result = "已模擬分享一次。"
                elif not confirm:
                    result = "已取消。"
            except Refused:
                pass
        await i.response.send_message(result, ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="確認模擬分享", style=discord.ButtonStyle.success)
    async def accept(self, i, button):
        await self.decide(i, True)

    @discord.ui.button(label="取消")
    async def cancel(self, i, button):
        await self.decide(i, False)
