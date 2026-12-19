"""Offline counterexamples and a synthetic observation model. No release authority."""
import unittest
from dataclasses import dataclass, replace

import test_level_voice_check as fixtures
from cogs.community_levels import _voice_rooms


@dataclass(frozen=True)
class Boundary:
    # Fixture tokens stand for independently verified facts, never Discord identifiers.
    scope: object  # guild, bot instance, running SHA, release attempt and target SHA
    epoch: object  # new on loss of continuity, even if the session resumes
    revision: int  # advances on every membership, inventory or visibility change
    inventory: tuple  # independent complete census of synthetic room slots
    ready: bool
    available: bool
    synchronized: bool
    complete: bool  # all permissions, channel kinds, resolved states and no orphans

    def usable(self):
        return (type(self.scope) is object and type(self.epoch) is object
                and type(self.revision) is int and self.revision >= 0
                and all(flag is True for flag in
                        (self.ready, self.available, self.synchronized, self.complete))
                and type(self.inventory) is tuple and bool(self.inventory)
                and all(type(slot) is tuple and len(slot) == 2
                        and type(slot[0]) is str and slot[0] in ('voice', 'stage') and type(slot[1]) is int
                        and slot[1] >= 0 for slot in self.inventory)
                and len({slot[1] for slot in self.inventory}) == len(self.inventory))


@dataclass(frozen=True)
class Sample:
    request: object
    boundary: Boundary
    rows: tuple  # (synthetic slot, any human), never a member list


class Trial:
    """One synthetic challenge. 'empty' describes this instant only."""
    def __init__(self, start, phase, tick):
        self.start, self.phase, self.tick = start, phase, tick
        self.request = object()

    def consume(self, sample, current, phase, now):
        request, self.request = self.request, None  # even rejected attempts burn it
        if (request is None or type(sample) is not Sample or sample.request is not request
                or phase not in ('premerge', 'preflight', 'after-backup') or self.phase != phase
                or type(self.tick) is not int or type(now) is not int
                or not 0 <= self.tick <= now < self.tick + 3  # synthetic ticks, same clock
                or not all(type(b) is Boundary and b.usable() and b == self.start
                           for b in (self.start, sample.boundary, current))):
            return 'unknown'
        if type(sample.rows) is not tuple or len(sample.rows) != len(self.start.inventory):
            return 'unknown'
        busy = False
        for slot, row in zip(self.start.inventory, sample.rows):
            if (type(row) is not tuple or len(row) != 2 or type(row[0]) is not tuple
                    or row[0] != slot or type(row[0][1]) is not int or type(row[1]) is not bool):
                return 'unknown'
            busy |= row[1]
        return 'busy' if busy else 'empty'


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.base = Boundary(object(), object(), 5, (('voice', 0), ('stage', 1)),
                             True, True, True, True)
        self.empty = tuple((slot, False) for slot in self.base.inventory)

    def observe(self, rows, *, offset=1, base=None, during=None, end=None):
        start = self.base if base is None else base
        trial = Trial(start, 'after-backup', 10)
        sample = Sample(trial.request, during or start, rows)
        return trial.consume(sample, end or start, 'after-backup', 10 + offset)

    def test_stage_and_voice_are_equally_blocking(self):
        self.assertEqual(self.observe(self.empty), 'empty')
        for i in (0, 1):
            self.assertEqual(self.observe(tuple((s, n == i) for n, s in
                                                enumerate(self.base.inventory))), 'busy')

    def test_no_vacuous_empty_or_ambiguous_inventory(self):
        voice, stage = self.empty
        for rows in (None, (), (voice,), (voice, voice), (voice, stage, stage),
                     (voice, (('voice', 1), False)), (voice, (('stage', True), False)),
                     (voice, (stage[0], None)), (voice, (stage[0], 0))):
            self.assertEqual(self.observe(rows), 'unknown')
        for slots in ((), None, (voice[0], voice[0]), (('voice', 1), ('stage', 1)), (('other', 1),)):
            self.assertEqual(self.observe(tuple((s, False) for s in slots or ()),
                                          base=replace(self.base, inventory=slots)), 'unknown')

    def test_no_evidence_until_full_resync_and_no_race(self):
        for field in ('ready', 'available', 'synchronized', 'complete'):
            for value in (False, None, 1):
                bad = replace(self.base, **{field: value})
                self.assertEqual(self.observe(self.empty, base=bad), 'unknown')
                self.assertEqual(self.observe(self.empty, during=bad), 'unknown')
                self.assertEqual(self.observe(self.empty, end=bad), 'unknown')
        for changed in (replace(self.base, scope=object()), replace(self.base, epoch=object()),
                        replace(self.base, revision=7)):  # join then leave
            self.assertEqual(self.observe(self.empty, end=changed), 'unknown')
            self.assertEqual(self.observe(self.empty, during=changed), 'unknown')
        resumed = replace(self.base, epoch=object(), synchronized=False)
        self.assertEqual(self.observe(self.empty, base=resumed), 'unknown')
        self.assertEqual(self.observe(self.empty, base=replace(resumed, synchronized=True)), 'empty')

    def test_deadline_replay_and_cutover_require_new_observation(self):
        for offset in (-1, 3, 30):
            self.assertEqual(self.observe(self.empty, offset=offset), 'unknown')
        for phase in ('premerge', 'preflight'):
            first = Trial(self.base, phase, 10)
            sample = Sample(first.request, self.base, self.empty)
            self.assertEqual(first.consume(sample, self.base, phase, 11), 'empty')
            self.assertEqual(first.consume(sample, self.base, phase, 11), 'unknown')
            last = Trial(self.base, 'after-backup', 11)
            self.assertEqual(last.consume(sample, self.base, 'after-backup', 12), 'unknown')
            old = Trial(self.base, phase, 10)
            self.assertEqual(old.consume(replace(sample, request=old.request), self.base,
                                         'after-backup', 11), 'unknown')


class CommandBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the real private callback with the existing fake guild and temporary ledger."""
    def setUp(self):
        self.case = fixtures.VoiceReportTests()
        self.case.enterContext = self.enterContext
        self.case.setUp()

    def observe_fixture(self, expected):
        """Project synthetic fixture objects only. Never infer coverage from the result list."""
        c = self.case
        viewer = c.guild.get_member(c.inter.user.id)
        live = [('voice', r) for r in c.guild.voice_channels] + [
            ('stage', r) for r in c.guild.stage_channels]
        if (len(expected) != len(live)
                or any(kind != actual or room is not seen
                       for (kind, room), (actual, seen) in zip(expected, live))
                or any(room.permissions_for(viewer).view_channel is not True
                       or any(type(getattr(m, 'bot', None)) is not bool for m in room.members)
                       for _, room in live)):
            return 'unknown'
        occupied = _voice_rooms(c.guild, viewer)
        if occupied is None:
            return 'unknown'
        slots = tuple((kind, i) for i, (kind, _) in enumerate(expected))
        state = Boundary(object(), object(), 1, slots, True, True, True, True)
        trial = Trial(state, 'premerge', 0)
        rows = tuple((slot, any(room is busy for busy, _ in occupied))
                     for slot, (_, room) in zip(slots, live))
        return trial.consume(Sample(trial.request, state, rows), state, 'premerge', 1)

    async def test_visible_zero_can_hide_an_occupied_stage(self):
        c = self.case
        voice = c.room(1, [11])
        voice.members[0].bot = True
        stage = c.room(2, [12], stage=True, visible=False)
        stage.members[0].voice.suppress = True
        expected = [('voice', voice), ('stage', stage)]
        self.assertIn('可見範圍內有 0 間語音房或舞台有人 · 真人 0 人', await c.report())
        self.assertEqual(self.observe_fixture(expected), 'unknown')
        c.guild.stage_channels.clear()
        self.assertEqual(self.observe_fixture(expected), 'unknown')
        self.assertEqual(self.observe_fixture(expected[:1]), 'empty')
        voice.members[0].bot = None
        self.assertEqual(self.observe_fixture(expected[:1]), 'unknown')

    async def test_count_non_exp_humans_and_reject_unresolved_states(self):
        c = self.case
        room = c.room(1, [11])
        room.members[0].voice.self_deaf = True
        c.room(2, [12], stage=True).members[0].voice.suppress = True
        c.guild.afk_channel = c.room(3, [13])
        c.room(4, [14]).members[0].bot = True
        self.assertIn('可見範圍內有 3 間語音房或舞台有人 · 真人 3 人', await c.report())
        expected = [('voice', r) for r in c.guild.voice_channels] + [
            ('stage', r) for r in c.guild.stage_channels]
        self.assertEqual(self.observe_fixture(expected), 'busy')
        room.members.clear()
        self.assertEqual(self.observe_fixture(expected), 'unknown')
        self.assertIn('無法判斷是否空閒', await c.report())
