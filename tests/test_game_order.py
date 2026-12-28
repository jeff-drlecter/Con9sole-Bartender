"""Synthetic maintenance fixtures only. No Discord client."""
import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import AsyncMock
from zipfile import ZipFile

from core.game_order import Binding, Channel, order, preview
from features.game_order import Inspection, execute
from scripts import game_order as cli

CAT = cli.catalog(7001)
GAMES = {g.key: g for g in CAT.games}
CURRENT = tomllib.loads((cli.ROOT / "game_order.toml").read_text())
KEYS = "gta tft fc 2k apex bf df hd2 mh tfd wwm".split()
POLICY = dict(revision=1, promoted=KEYS[:2], frequent=KEYS[2:4],
              games={key: [name, key] for key, name in zip(KEYS, (
                  "Grand Theft Auto VI", "Teamfight Tactics", "EA SPORTS FC 27", "NBA 2K27",
                  "Apex Legends", "Battlefield 6", "Delta Force", "Helldivers 2",
                  "Monster Hunter Wilds", "The First Descendant", "Where Winds Meet"), strict=True)})


def inventory():
    rows = [Channel(i, None, "category", p, ()) for p, i in enumerate(
        [CAT.chat, CAT.voice, CAT.guide, CAT.updates, CAT.active])]
    rows.append(Channel(CAT.lounge, CAT.voice, "voice", 0, ((0, 101, 0, 1024),)))
    for lane, parent, kind in CAT.lanes():
        ids = [getattr(GAMES[k], lane) for k in KEYS if getattr(GAMES[k], lane)]
        if lane == "guide":
            ids += list(CAT.legacy)
        for p, i in enumerate(ids, 1):
            rows.append(Channel(i, parent, kind, 2*p, ((0, i+2, 1024, 0),)))
    for p, i in enumerate(CAT.platforms):
        rows.append(Channel(i, CAT.updates, "news", p*2+1, ()))
    return tuple(sorted(rows))


BASE = inventory()


def modify(rows, cid, **kw):
    return tuple(replace(r, **kw) if r.id == cid else r for r in rows)


def rotated():
    return dict(copy.deepcopy(POLICY), promoted=["tft", "gta"])


class Ordering(unittest.TestCase):
    def test_current_policy_projects_once(self):
        p = preview(CAT, CURRENT, BASE)
        self.assertEqual(preview(CAT, CURRENT, p.after).changes(), [])

    def test_projection(self):
        p = preview(CAT, POLICY, tuple(reversed(BASE)))
        self.assertEqual(p.changes(), [])
        self.assertEqual(p.changes(reverse=True), [])
        self.assertEqual([len(ids) for _, ids in p.sections], [11, 11, 13, 10])
        self.assertEqual(dict(p.sections)["guide"][-4:], CAT.legacy)
        self.assertEqual([g.key for g in CAT.games if g.updates is None], ["tfd"])
        self.assertEqual({g.key for g in CAT.games if g.guide is None}, {"hd2", "tfd"})

    def test_only_swapped_slots_change_and_round_trip(self):
        p = preview(CAT, rotated(), BASE)
        self.assertEqual(len(p.changes()), 8)
        self.assertEqual({r["id"] for r in p.changes()},
                         {getattr(GAMES[k], lane) for k in ("gta", "tft") for lane, _ in p.sections})
        self.assertEqual(preview(CAT, rotated(), p.after).changes(), [])
        self.assertEqual(preview(CAT, POLICY, p.after).after, BASE)
        for a, b in zip(BASE, p.after):
            self.assertEqual(a, replace(b, position=a.position))
            if a.id in (*CAT.platforms, CAT.lounge, *CAT.legacy):
                self.assertEqual(a, b)

    def test_priority_english_and_edition(self):
        pol = copy.deepcopy(POLICY)
        pol["frequent"] = ["gta", "2k"]
        self.assertEqual(order(pol, GAMES.keys()).index("fc"), 6)
        self.assertEqual(order(pol, GAMES.keys()).count("gta"), 1)
        pol["games"]["bf"][0] = "🎮 APEX LEGENDS"
        self.assertEqual(order(pol, GAMES.keys())[3:5], ["apex", "bf"])
        pol = copy.deepcopy(POLICY)
        pol["games"]["fc"][1] = "FC28"
        p = preview(CAT, pol, BASE)
        self.assertEqual(p.changes(), [])
        self.assertNotEqual(p.fingerprint, preview(CAT, POLICY, BASE).fingerprint)

    def test_remove_then_add_reviewed_game(self):
        pol = rotated()
        del pol["games"]["apex"]
        pol["promoted"].append("wwm")
        p = preview(CAT, pol, BASE)
        for lane, _ in p.sections:
            self.assertNotIn(getattr(GAMES["apex"], lane), {r["id"] for r in p.changes()})
        self.assertEqual(preview(CAT, POLICY, p.after).after, BASE)
        new = Binding("xyz", 801, 802, 803, 804)
        cat = replace(CAT, games=CAT.games + (new,))
        pol["games"]["xyz"] = ["Azure", "1"]
        with self.assertRaises(ValueError):
            preview(cat, pol, BASE)
        rows = BASE + tuple(Channel(getattr(new, lane), parent, kind, 40, ())
                            for lane, parent, kind in cat.lanes())
        plan = preview(cat, pol, rows)
        for lane, ids in plan.sections:
            self.assertIn(getattr(new, lane), ids)
        self.assertEqual(dict(plan.sections)["guide"][-4:], CAT.legacy)

    def test_unknown_or_duplicate_bindings(self):
        for group in (["missing"], ["tft", "tft"]):
            with self.assertRaises(ValueError):
                preview(CAT, dict(POLICY, frequent=group), BASE)
        for g in (CAT.games[1], replace(CAT.games[0], chat=CAT.games[1].chat)):
            with self.assertRaises(ValueError):
                preview(replace(CAT, games=(g, *CAT.games[1:])), POLICY, BASE)

    def test_fail_closed(self):
        cid = GAMES["gta"].chat
        for rows in (BASE + (BASE[0],), BASE + (Channel(987, CAT.active, "voice", 3, ()),),
                     BASE + (Channel(987, CAT.voice, "voice", 3, ()),),
                     modify(BASE, cid, kind="forum"), modify(BASE, cid, position=4),
                     modify(BASE, cid, parent=CAT.guide), modify(BASE, cid, position=True),
                     modify(BASE, CAT.lounge, position=33),
                     tuple(c for c in BASE if c.id != CAT.platforms[0]),
                     tuple(c for c in BASE if c.id != cid)):
            with self.assertRaises(ValueError):
                preview(CAT, POLICY, rows)


class Batch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.policy = rotated()
        self.plan = preview(CAT, self.policy, BASE)
        self.live = Inspection(CAT.guild, BASE, BASE, frozenset(c.id for c in BASE), frozenset(), True, True)
        self.sent = AsyncMock(side_effect=self.patch)
        self.args = dict(approval="apply:" + self.plan.fingerprint, inspect=self.inspect,
                         send_once=self.sent, journal=Path(tmp.name))

    async def inspect(self):
        return self.live

    async def patch(self, guild, payload):
        self.assertEqual(guild, CAT.guild)
        rows = self.live.fresh
        for row in payload:
            self.assertEqual(set(row), {"id", "position"})
            rows = modify(rows, row["id"], position=row["position"])
        self.live = replace(self.live, fresh=rows, cached=rows)
        return True

    async def run_batch(self, **kw):
        return await execute(CAT, self.policy, BASE, **(self.args | kw))

    async def test_noop(self):
        inspect = AsyncMock()
        self.assertEqual(await execute(CAT, POLICY, BASE, **(self.args | dict(inspect=inspect))), "unchanged")
        self.sent.assert_not_called()
        inspect.assert_not_called()

    async def test_approved_apply_and_restore(self):
        restore = "restore:" + self.plan.fingerprint
        with self.assertRaises(ValueError):
            await self.run_batch(reverse=True, approval=restore)
        self.assertEqual(await self.run_batch(), "applied")
        self.assertEqual(self.live.fresh, self.plan.after)
        with self.assertRaises(ValueError):
            await self.run_batch(reverse=True)
        self.assertEqual(await self.run_batch(reverse=True, approval=restore), "restored")
        self.assertEqual(self.live.fresh, BASE)
        with self.assertRaises(FileExistsError):
            await self.run_batch()
        self.assertEqual(self.sent.await_count, 2)

    async def test_bad_gates_no_request(self):
        old = self.live
        acl = modify(BASE, CAT.lounge, overwrites=())
        for change in (dict(fresh=acl), dict(cached=acl), dict(fresh=acl, cached=acl),
                       dict(authorized=False), dict(idle=False), dict(guild=1),
                       dict(manageable=frozenset()), dict(temporary={GAMES["fc"].voice})):
            self.live = replace(old, **change)
            with self.assertRaises(ValueError):
                await self.run_batch()
        self.live = old
        with self.assertRaises(ValueError):
            await self.run_batch(approval="apply:stale")
        self.sent.assert_not_called()

    async def test_fixed_voice_entrances_cannot_be_temporary(self):
        del self.policy["games"]["apex"]
        plan = preview(CAT, self.policy, BASE)
        self.assertTrue(plan.changes())
        for cid in (CAT.lounge, GAMES["apex"].voice):
            self.assertNotIn(cid, dict(plan.sections)["voice"])
            self.live = replace(self.live, temporary=frozenset({cid}))
            with self.assertRaisesRegex(ValueError, "temporary channel"):
                await self.run_batch(approval="apply:" + plan.fingerprint)
        self.sent.assert_not_called()
        self.assertEqual(list(self.args["journal"].iterdir()), [])

    async def test_partial_and_external_drift_stop_both_directions(self):
        async def partial(guild, rows):
            await self.patch(guild, rows[:2])
        self.sent.side_effect = partial
        with self.assertRaises(ValueError):
            await self.run_batch()
        for rows in (self.live.fresh, modify(self.plan.after, CAT.platforms[0], position=90)):
            self.live = replace(self.live, cached=rows, fresh=rows)
            with self.assertRaises(ValueError):
                await self.run_batch(approval="restore:" + self.plan.fingerprint, reverse=True)
        self.sent.assert_awaited_once()

    async def test_timeout_after_acceptance_requires_manual_reconciliation(self):
        async def lost(guild, rows):
            await self.patch(guild, rows)
            raise TimeoutError
        self.sent.side_effect = lost
        with self.assertRaisesRegex(RuntimeError, "without retry"):
            await self.run_batch()
        self.assertEqual(self.live.fresh, self.plan.after)
        self.sent.assert_awaited_once()
        with self.assertRaises(ValueError):
            await self.run_batch(reverse=True, approval="restore:" + self.plan.fingerprint)
        self.sent.assert_awaited_once()


class Maintenance(unittest.TestCase):
    def test_baseline_and_repeatable_update(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            rows = [dict(id=str(c.id), category_id=str(c.parent) if c.parent else None,
                         type=c.kind, position=c.position, name="not used", topic="not retained",
                         overwrites=[dict(type="role", id=str(i), allow={"value": str(a)}, deny={"value": str(d)})
                                     for _, i, a, d in c.overwrites]) for c in BASE]
            audit = dict(guild=dict(id=str(CAT.guild)), captured_at="2026-12-28T18:00:00Z", channels=rows,
                         schema_version=1, coverage=dict(channels="REST fetch; categories included"))
            with ZipFile(path / "audit.zip", "w") as out:
                out.writestr("permission-audit.json", json.dumps(audit))
            args = ["--lounge", str(CAT.lounge)]
            snap = path / "private.json"
            cli.main(["baseline", str(path / "audit.zip"), str(snap), *args])
            self.assertNotIn("topic", snap.read_text())
            self.assertEqual(snap.stat().st_mode & 0o777, 0o600)
            self.assertEqual(cli.channels(json.loads(snap.read_text()), CAT), BASE)
            edited = path / "order.toml"
            edited.write_text('revision = 1\npromoted = ["tft", "gta"]\nfrequent = ["fc", "2k"]\n[games]\n'
                              + "".join(f"{k} = {json.dumps(v)}\n" for k, v in POLICY["games"].items()))
            command = ["update", str(snap), str(path), "--policy", str(edited), *args]
            cli.main(command)
            preview_file = path / (preview(CAT, rotated(), BASE).fingerprint + ".json")
            stamp = preview_file.stat().st_mtime_ns
            cli.main(command)
            self.assertEqual(preview_file.stat().st_mtime_ns, stamp)
            report = json.loads(preview_file.read_text())
            self.assertEqual(len(report["changes"]), 8)
            self.assertEqual(len(report["rollback"]), 8)
            self.assertNotIn("overwrites", report)
