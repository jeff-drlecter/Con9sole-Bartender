"""Offline handoff from a synthetic discord.py cache, with no listeners installed."""
from dataclasses import asdict, replace
import gc
import unittest
import weakref

import discord
from gateway_observation import Binding, Observation, PHASES, Result, UNKNOWN, WINDOW_NS
from test_gateway_reader import fixture, ROOMS


class Client:
    def __init__(self, *occupants):
        self.guild = fixture(*occupants)
        self.intents = discord.Intents.all()

    def get_guild(self, key):
        return self.guild if key == self.guild.id else None

    def is_ready(self):
        return True

    def is_closed(self):
        return False


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.bot = Client()
        self.key = Binding(1, 'worker', 'a'*40, 'b'*40, 1, 'premerge', 2, 9)
        self.proof = dict(inventory=ROOMS, epoch=2, sequence=9, as_of=100,
                          complete=True, drained=True)

    def start(self, **changes):
        trial = Observation(self.key, clock=lambda: self.now)
        trial.sample(self.bot, self.key, **(self.proof | changes))
        return trial

    def take(self, trial, **changes):
        return trial.consume(self.bot, self.key, **(self.proof | changes))

    def test_each_phase_needs_fresh_sample_and_returns_counts_only(self):
        for phase in PHASES:
            self.key = replace(self.key, phase=phase)
            for occupants, count in [((), 0), (((12, 102), (13, 103), (10, 101)), 2)]:
                self.bot = Client(*occupants)
                trial = self.start()
                self.assertEqual(asdict(self.take(trial)), dict(humans=count, covered=True))
                self.assertIs(self.take(trial), UNKNOWN)

    def test_bad_binding_and_intervening_revisions(self):
        for k, v in dict(guild_id=True, instance='other', running='c'*40,
                         candidate='d'*40, phase='preflight', attempt=2,
                         epoch=3, sequence=11).items():
            changed = replace(self.key, **{k: v})
            self.assertIs(self.start().consume(self.bot, changed, **self.proof), UNKNOWN)
        for k, v in dict(epoch=True, sequence=False, running='', candidate='0'*40,
                         phase='other', instance=' ', attempt=0).items():
            self.assertFalse(replace(self.key, **{k: v}).valid())
        trial = self.start()
        self.assertIs(trial.consume(Client(), self.key, **self.proof), UNKNOWN)

    def test_initial_scope_cannot_be_normalized_by_numeric_equality(self):
        for field, value in dict(attempt=True, guild_id=True, sequence=9.0, epoch=2.0).items():
            malformed = replace(self.key, **{field: value})
            self.assertEqual(malformed, self.key)
            trial = Observation(malformed, clock=lambda: self.now)
            trial.sample(self.bot, self.key, **self.proof)
            self.assertIs(self.take(trial), UNKNOWN)

    def test_partial_coverage_stale_epoch_join_then_exit_and_missing_inputs(self):
        for changes in [dict(sequence=11), dict(epoch=3), dict(inventory=ROOMS[:2]),
                        dict(complete=1), dict(drained=False), dict(as_of=101),
                        dict(epoch=True), dict(sequence=None), dict(as_of=False)]:
            self.assertIs(self.take(self.start(**changes)), UNKNOWN)
            self.assertIs(self.take(self.start(), **changes), UNKNOWN)
        for field in self.proof:
            proof = self.proof.copy()
            del proof[field]
            self.assertIs(self.start().consume(self.bot, self.key, **proof), UNKNOWN)

    def test_reconnect_or_invalidation_during_read_cannot_be_rearmed(self):
        trial = self.start()
        trial.invalidate()
        trial.sample(self.bot, self.key, **self.proof)
        self.assertIs(self.take(trial), UNKNOWN)
        trial = self.start()
        trial.sample(self.bot, self.key, **self.proof)
        self.assertIs(self.take(trial), UNKNOWN)
        trial = self.start()
        self.bot.get_guild = lambda key: trial.invalidate() or self.bot.guild
        self.assertIs(self.take(trial), UNKNOWN)

    def test_rechecks_cache_and_connection(self):
        for attr, value in [('guild', fixture((12, 102))), ('is_ready', lambda: False),
                            ('is_closed', lambda: True), ('intents', discord.Intents.none()),
                            ('get_guild', lambda key: 1/0)]:
            self.bot = Client()
            trial = self.start()
            setattr(self.bot, attr, value)
            self.assertIs(self.take(trial), UNKNOWN)

    def test_silent_cache_replacement_with_identical_counts_invalidates_sample(self):
        trial = self.start()
        self.bot.guild = fixture()
        self.assertIs(self.take(trial), UNKNOWN)
        trial = self.start()
        self.bot.guild._voice_states = {}
        self.assertIs(self.take(trial), UNKNOWN)

    def test_bot_join_without_revision_change_is_inconsistent_even_at_zero_humans(self):
        trial = self.start()
        guild = self.bot.guild
        guild._update_voice_state(dict(user_id=11, channel_id=101), 101)
        self.assertIs(self.take(trial), UNKNOWN)
        trial = self.start()
        guild._update_voice_state(dict(user_id=11, channel_id=102), 102)
        self.assertIs(self.take(trial), UNKNOWN)
        trial = self.start()
        guild._afk_channel_id = 101
        self.assertIs(self.take(trial), UNKNOWN)

    def test_disconnect_during_second_snapshot_without_invalidation(self):
        trial = self.start()

        def disconnect(key):
            self.bot.is_ready = lambda: False
            return self.bot.guild

        self.bot.get_guild = disconnect
        self.assertIs(self.take(trial), UNKNOWN)

    def test_deadline_includes_initial_sync_and_clock_failure(self):
        trial = Observation(self.key, clock=lambda: 1/0)
        trial.sample(self.bot, self.key, **self.proof)
        self.assertIs(self.take(trial), UNKNOWN)
        for offset in (-1, WINDOW_NS, WINDOW_NS + 1, WINDOW_NS - 1):
            self.now = 100
            trial = self.start()
            self.now += offset
            self.assertEqual(self.take(trial), Result(0, True) if offset == WINDOW_NS - 1 else UNKNOWN)
        self.now += 1
        self.assertIs(self.take(self.start()), UNKNOWN)

    def test_sample_does_not_keep_cache_alive(self):
        ref = weakref.ref(self.bot)
        trial = self.start()
        del self.bot
        gc.collect()
        self.assertIsNone(ref())
        self.assertIs(trial.consume(Client(), self.key, **self.proof), UNKNOWN)
