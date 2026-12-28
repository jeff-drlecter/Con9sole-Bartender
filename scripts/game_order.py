"""Local maintenance entry point. No login, network, scheduled work or Discord writes."""
import argparse
import json
import os
from pathlib import Path
import tomllib
from zipfile import ZipFile

import config
from core.game_order import Binding, Catalog, Channel, preview, require, snowflake
from core.gta_translation import OFFICIAL_UPDATE_CHANNELS
from core.helper_sources import GUIDE_CATEGORY_ID
from features.central_layout import GAME_CHATS, production_layout

ROOT = Path(__file__).resolve().parents[1]
UPDATES = 1424877575850692719
PLATFORMS = (1364201334798290994, 1379699174668505098, 1364210080043630612)
GUIDES = {
    "gta": 1520417922873561169, "tft": 1580883424162480278,
    "fc": 1550132905802469387, "2k": 1548979284763344926,
    "apex": 1464858715248132129, "bf": 1433362448169304204,
    "df": 1409812216118509578, "mh": 1464936659081629717,
    "wwm": 1440622026199928893, "hd2": None, "tfd": None,
}
LEGACY = (1395300800527597639, 1279351621951819828, 1460576870939627645, 1415844395252584519)


def catalog(lounge):
    # The lounge is a private deployment binding. Never infer it from slot zero.
    raw = tomllib.loads((ROOT / "fly.toml").read_text())["env"]["CENTRAL_GAME_LAYOUT"]
    layout = production_layout(raw)
    require(layout and {g.chat_id for g in layout.games} == GAME_CHATS.keys(), "incomplete routing")
    require({i for i in GUIDES.values() if i is not None} | set(LEGACY) == config.GAME_GUIDE_FORUM_IDS,
            "unreviewed guide bindings")
    games = []
    for game in layout.games:
        key = GAME_CHATS[game.chat_id][1]
        matches = [cid for cid, title in OFFICIAL_UPDATE_CHANNELS.items() if title == game.label]
        require(len(matches) == (0 if key == "tfd" else 1), "ambiguous official update")
        games.append(Binding(key, game.chat_id, game.hub_id, GUIDES[key], next(iter(matches), None)))
    require({g.key for g in games} == GUIDES.keys() and
            {g.updates for g in games if g.updates} == OFFICIAL_UPDATE_CHANNELS.keys(),
            "incomplete reviewed catalog")
    return Catalog(config.GUILD_ID, layout.chat_category_id, layout.hub_category_id, GUIDE_CATEGORY_ID,
                   UPDATES, layout.active_category_id, lounge, tuple(games), LEGACY, PLATFORMS)


def identifier(value):
    require(isinstance(value, str) and value.isascii() and value.isdecimal()
            and str(int(value)) == value and snowflake(int(value)), "invalid ID")
    return int(value)


def channels(snapshot, bindings):
    require(identifier(snapshot["guild"]) == bindings.guild, "wrong guild")
    return tuple(Channel(identifier(r["id"]), None if r["category_id"] is None else identifier(r["category_id"]),
                         r["type"], r["position"], tuple(sorted(tuple(o) for o in r["overwrites"])))
                 for r in snapshot["channels"])


def capture(archive, bindings):
    """Project an existing private /permission_audit export onto the five relevant categories."""
    with ZipFile(archive) as z:
        name = "permission-audit.json"
        require(z.namelist().count(name) == 1 and z.getinfo(name).file_size < 5_000_000, "audit format")
        report = json.loads(z.read(name))
    require(report["schema_version"] == 1 and report["coverage"]["channels"] == "REST fetch; categories included",
            "expected a complete private export")
    parents = {str(p) for _, p, _ in bindings.lanes()} | {str(bindings.active)}
    rows = []
    seen = set()
    for row in report["channels"]:
        cid = identifier(row["id"])
        require(cid not in seen, "duplicate channel")
        seen.add(cid)
        if row["id"] not in parents and row["category_id"] not in parents:
            continue
        grants = [[{"role": 0, "member": 1}[o["type"]], identifier(o["id"]),
                   int(o["allow"]["value"]), int(o["deny"]["value"])] for o in row["overwrites"]]
        rows.append({**{k: row[k] for k in ("id", "type", "category_id", "position")},
                     "overwrites": sorted(grants)})
    return dict(guild=report["guild"]["id"], captured_at=report["captured_at"], channels=rows)


def save_new(path, data):
    # Keep private reports out of the public checkout, including via symlinked directories.
    require(not path.resolve().is_relative_to(ROOT) and not path.is_symlink(), "private output required")
    if path.exists():
        require(path.is_file() and not path.stat().st_mode & 0o077 and
                json.loads(path.read_text()) == data, "choose a new private output path")
        return
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(data, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def report(plan):
    before = {c.id: c.position for c in plan.before}
    after = {c.id: c.position for c in plan.after}
    grants = {c.id: c.overwrites for c in plan.before}
    synced = {str(c.id): c.overwrites == grants[c.parent] for c in plan.before if c.parent is not None}

    def positions(rows):
        return [dict(id=str(r["id"]), position=r["position"]) for r in rows]

    return dict(fingerprint=plan.fingerprint,
                sections={lane: [dict(id=str(i), before=before[i], after=after[i]) for i in ids]
                          for lane, ids in plan.sections},
                synced=synced, changes=positions(plan.changes()), rollback=positions(plan.changes(reverse=True)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("baseline", "preview", "update"))
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--lounge", type=int, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "game_order.toml")
    args = parser.parse_args(argv)
    bindings = catalog(args.lounge)
    policy = tomllib.loads(args.policy.read_text())
    baseline = args.action == "baseline"
    snapshot = capture(args.input, bindings) if baseline else json.loads(args.input.read_text())
    plan = preview(bindings, policy, channels(snapshot, bindings))
    output = args.output
    if args.action == "update":
        # Reusing the same baseline and list never produces a second change request.
        require(output.is_dir() and not output.stat().st_mode & 0o077, "use a private directory")
        output = output / (plan.fingerprint + ".json")
    save_new(output, snapshot if baseline else report(plan))
    print("Baseline saved" if baseline else f"Preview: {len(plan.changes())} position changes",
          "· Discord writes: 0")


if __name__ == "__main__":
    main()
