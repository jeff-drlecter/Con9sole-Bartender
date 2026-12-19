"""Dormant, process-local rehearsal. No production caller or release authority."""
from dataclasses import dataclass
import re
import time
import weakref

from core.gateway_reader import cache_snapshot

# Exercise both sides of a strict deadline. Not a production policy.
WINDOW_NS = 3_000_000_000
PHASES = ('premerge', 'preflight', 'after-backup')


@dataclass(frozen=True, slots=True)
class Binding:
    guild_id: int
    instance: str
    running: str
    candidate: str
    attempt: int
    phase: str
    epoch: int
    sequence: int

    def valid(self):
        return (type(self.guild_id) is int and self.guild_id > 0
                and type(self.attempt) is int and self.attempt > 0
                and type(self.epoch) is int and self.epoch > 0
                and type(self.sequence) is int and self.sequence >= 0
                and type(self.instance) is str and bool(self.instance.strip())
                and type(self.phase) is str and self.phase in PHASES
                and all(type(s) is str and re.fullmatch('[0-9a-f]{40}', s)
                        and s != '0' * 40 for s in (self.running, self.candidate)))


@dataclass(frozen=True, slots=True)
class Result:
    humans: int | None = None
    covered: bool = False


UNKNOWN = Result()


def _ready(bot):
    return (bot.is_ready() is True and bot.is_closed() is False
            and all(getattr(bot.intents, flag) is True for flag in
                    ('guilds', 'members', 'voice_states')))


class Observation:
    """One already-authorized attempt. Read locally twice, never return a permit.

    A trusted producer would need to establish independent inventory, complete
    synchronization and a drained event stream. There is no such producer here.
    The default state and every invalidation are terminal for this attempt.
    """
    def __init__(self, binding, *, clock=time.monotonic_ns):
        self._clock = clock
        self._binding = binding if type(binding) is Binding and binding.valid() else None
        try:
            self._started = clock()
        except Exception:
            self._started = None
        self._source = None
        self._sample = None
        self._closed = self._binding is None

    def invalidate(self):
        # Any intervening dispatch, disconnect/resume, coverage or permission
        # change burns the attempt, including a join immediately followed by exit.
        self._closed = True
        self._sample = self._source = None

    def _read(self, bot, binding, inventory, epoch, sequence, as_of, complete, drained):
        if (self._closed or type(binding) is not Binding or not binding.valid()
                or binding != self._binding or complete is not True or drained is not True
                or type(epoch) is not int or epoch != binding.epoch
                or type(sequence) is not int or sequence != binding.sequence
                or type(as_of) is not int or type(self._started) is not int
                or not 0 <= as_of <= self._started
                or not _ready(bot)):
            return None
        guild = bot.get_guild(binding.guild_id)
        if guild is None or guild.unavailable is not False:
            return None
        snapshot = cache_snapshot(guild, binding.guild_id, inventory)
        if (snapshot is None or bot.get_guild(binding.guild_id) is not guild
                or guild.unavailable is not False or not _ready(bot)):
            return None
        cache, count = snapshot
        now = self._clock()
        if (self._closed or type(count) is not int or count < 0 or type(now) is not int
                or not self._started <= now < as_of + WINDOW_NS):
            return None
        # Do not retain the bot, guild, voice objects or members.
        return (inventory, epoch, sequence, as_of, cache, count), now

    def sample(self, bot, binding, **proof):
        if self._closed or self._sample is not None:
            self.invalidate()
            return
        try:
            self._source = weakref.ref(bot)
            self._sample = self._read(bot, binding, **proof)
        except Exception:
            self._sample = None
        if self._sample is None:
            self.invalidate()

    def consume(self, bot, binding, **proof):
        try:
            if self._closed or self._sample is None or self._source() is not bot:
                return UNKNOWN
            check = self._read(bot, binding, **proof)
            if check is None or check[0] != self._sample[0] or check[1] < self._sample[1]:
                return UNKNOWN
            return Result(check[0][-1], True)
        except Exception:
            return UNKNOWN
        finally:
            self.invalidate()
