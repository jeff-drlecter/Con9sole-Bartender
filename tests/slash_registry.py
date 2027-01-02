"""Assertions for the real SDK registration in the isolated startup test."""
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.slash_text import CHOICES, COMMANDS, PARAMETERS, PARAMETER_DESCRIPTIONS

LOCALES = ("zh-TW", "en-US", "en-GB")


def canonical(value):
    if isinstance(value, list):
        return [canonical(child) for child in value]
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items() if k not in
                ("name_localizations", "description_localizations")}
    return value


def labels(pair):
    return {"zh-TW": pair[0], "en-US": pair[1], "en-GB": pair[1]}


def names(items):
    defaults = {item["name"] for item in items}
    assert len(defaults) == len(items)
    for locale in LOCALES:
        seen = set()
        for item in items:
            name = item["name_localizations"][locale]
            assert name.lower() == name and re.fullmatch(r"[\w-]{1,32}", name), name
            assert name not in seen and name not in defaults - {item["name"]}, name
            seen.add(name)


def size(item):
    # Discord counts the longest localisation of each field.
    total = len(str(item.get("value", "")))
    for field in ("name", "description"):
        if field in item:
            values = [item[field], *item.get(field + "_localizations", {}).values()]
            width = max(map(len, values))
            assert all(values) and width <= 100
            total += width
    return total + sum(size(x) for k in ("options", "choices") for x in item.get(k, []))


async def check_picker(bot, guild):
    sent = bot.http.bulk_upsert_guild_commands.await_args.kwargs["payload"]
    commands = bot.tree.get_commands(guild=guild)
    assert canonical(sent) == [cmd.to_dict(bot.tree) for cmd in commands]
    roots = [r for r in sent if r["type"] == 1]
    assert len(roots) == 61 and len(sent) == 66
    assert all(not r.get("name_localizations") for r in sent if r["type"] != 1)
    assert max(map(size, roots)) <= 8000
    matched, params, choices = set(), set(), set()

    def check(items, parent=""):
        names(items)
        for item in items:
            path = (parent + " " + item["name"]).strip()
            matched.add(path)
            row = COMMANDS[path]
            assert item["name_localizations"] == labels(row), path
            assert item["description"] == row[2], path
            assert item["description_localizations"] == labels(row[2:]), path
            options = item["options"]
            assert len(options) <= 25
            if options and options[0]["type"] in (1, 2):
                check(options, path)
                continue
            names(options)
            for opt in options:
                key = (path, opt["name"])
                params.add(key)
                assert opt["name_localizations"] == labels(PARAMETERS[key]), key
                desc = opt["description"]
                if desc != "…":
                    assert opt["description_localizations"] == labels((desc, PARAMETER_DESCRIPTIONS[desc]))
                for choice in opt.get("choices", []):
                    pair = choice["name"], choice["value"]
                    if pair in CHOICES:
                        choices.add(pair)
                        assert choice["name_localizations"] == labels(CHOICES[pair]), pair
                    else:
                        assert not choice.get("name_localizations")
    check(roots)
    assert matched == COMMANDS.keys() and len(matched) == 92
    assert params == PARAMETERS.keys() and len(params) == 132
    assert choices == CHOICES.keys()

    # The guide is still the default. Localized labels must not change the
    # optional string ID into a channel picker or change the install route.
    guide = next(item for item in roots if item["name"] == "社群入口")
    channel, = guide["options"]
    assert guide["name_localizations"] == labels(("社群入口", "guide_panel"))
    assert channel["name_localizations"] == labels(("助手頻道", "ai_channel"))
    assert channel["type"] == 3 and not channel.get("required", False)
    for value in (None, "123456789012345678"):
        command, args = bot.tree._get_app_command_options({
            "name": "社群入口", "guild_id": str(guild.id),
            "options": [] if value is None else [
                {"type": 3, "name": "ai_channel", "value": value}
            ],
        })
        assert command.qualified_name == "社群入口"
        namespace = SimpleNamespace(**{opt["name"]: opt["value"] for opt in args})
        assert await command._transform_arguments(
            SimpleNamespace(locale="en-US"), namespace
        ) == {"ai_channel": value}

    # Client labels must never replace canonical dispatch names or the Python key.
    cmd, options = bot.tree._get_app_command_options({
        "name": "公會", "guild_id": str(guild.id),
        "options": [{"name": "查看", "type": 1,
                     "options": [{"type": 3, "name": "代碼", "value": "0007"}]}],
    })
    assert cmd.qualified_name == "公會 查看"
    for locale in (*LOCALES, "fr"):
        interaction = SimpleNamespace(locale=locale)
        with patch.object(cmd.binding, "render_card", new_callable=AsyncMock) as render:
            await cmd._invoke_with_namespace(interaction, SimpleNamespace(**{
                option["name"]: option["value"] for option in options
            }))
            render.assert_awaited_once_with(interaction, key="0007", manual_lookup=True)
