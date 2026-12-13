"""One-time forum shortcut migration. Dry run by default. Run as a module."""
import argparse
import time

import config
from scripts.apply_approved_community import API, GUILD, digest

HEART = {"emoji_id": None, "emoji_name": "❤️"}
# Only these four differed in the approved inventory. Stop on new drift.
BEFORE = {
    1279351621951819828: ("fc25-攻略情報庫🗂️", {"emoji_id": "700948881172725803", "emoji_name": None}),
    1409812216118509578: ("df-攻略情報庫🗂️", None),
    1433362448169304204: ("bf6-攻略情報庫🗂️", None),
    1580883424162480278: ("tft-攻略情報庫🗂️", {"emoji_id": None, "emoji_name": "👍"}),
}


def plan(api):
    channels = {int(c["id"]): c for c in api.call("GET", f"guilds/{GUILD}/channels")}
    changes = []
    for cid in sorted(config.GAME_GUIDE_FORUM_IDS | {config.PLAYTEST_FORUM_ID}):
        c = channels.get(cid)
        if not c or c["type"] != 15 or str(c.get("guild_id", GUILD)) != GUILD:
            raise ValueError(f"Missing or invalid forum {cid}")
        reaction = c.get("default_reaction_emoji")
        if reaction and reaction.get("emoji_id") is None and reaction.get("emoji_name") in ("❤", "❤️"):
            continue
        if BEFORE.get(cid) != (c["name"], reaction):
            raise ValueError(f"Unexpected default or forum name {cid}")
        changes.append(cid)
    return changes


def apply(api, approval):
    changes = plan(api)
    if approval != digest(changes):
        raise ValueError("Inventory changed. Review a fresh plan.")
    for cid in changes:
        channel = api.call("GET", f"channels/{cid}")
        if (channel["id"] != str(cid) or channel["guild_id"] != GUILD or channel["type"] != 15
                or BEFORE[cid] != (channel["name"], channel.get("default_reaction_emoji"))):
            raise ValueError(f"Forum changed {cid}")
        api.call("PATCH", f"channels/{cid}", {"default_reaction_emoji": HEART})
        time.sleep(1)
    if plan(api):
        raise RuntimeError("Verification incomplete. Check current inventory before retrying.")
    return len(changes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", metavar="PLAN_DIGEST")
    args = parser.parse_args()
    client = API()
    if args.apply:
        print("Changed", apply(client, args.apply), "and verified all defaults")
    else:
        todo = plan(client)
        print("Planned", [BEFORE[c][0] for c in todo], digest(todo))
