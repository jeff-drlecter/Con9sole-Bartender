"""Native Discord picker translations. No member preference or interaction state."""
from discord import app_commands

from core.slash_text import CHOICES, COMMANDS, PARAMETERS, PARAMETER_DESCRIPTIONS

_LOCALES = {"zh-TW": 0, "en-US": 1, "en-GB": 1}
_MESSAGES = {"開主選單", "查看會員卡", "約一局", "請喝一杯或加油", "幫呢位新人驗證"}


class SlashTranslator(app_commands.Translator):
    async def translate(self, string, locale, context):
        index = _LOCALES.get(locale.value)
        if index is None:
            return None

        target = context.data
        kind = context.location
        location = app_commands.TranslationContextLocation
        if kind is location.choice_name:
            labels = CHOICES.get((string.message, target.value))
            return labels[index] if labels else None
        if kind in (location.parameter_name, location.parameter_description):
            labels = PARAMETERS.get((target.command.qualified_name, target.display_name))
            if not labels:
                return None
            if kind is location.parameter_name:
                return labels[index]
            translated = PARAMETER_DESCRIPTIONS.get(string.message)
            return (translated if index else string.message) if translated else None

        if not isinstance(target, (app_commands.Group, app_commands.Command)):
            return None
        entry = COMMANDS.get(target.qualified_name)
        if not entry:
            return None
        if kind in (location.command_name, location.group_name):
            return entry[index]
        if kind in (location.command_description, location.group_description) and string.message == entry[2]:
            return entry[2 + index]
        return None


def check_registry(commands):
    """A partial extension load must never turn into a destructive guild overwrite."""
    paths = set()
    menus = set()
    for cmd in commands:
        if isinstance(cmd, app_commands.ContextMenu):
            if cmd.type.name == "message":
                menus.add(cmd.name)
            continue
        paths.add(cmd.qualified_name)
        if isinstance(cmd, app_commands.Group):
            paths.update(child.qualified_name for child in cmd.walk_commands())
    if not paths.issuperset(COMMANDS) or not menus.issuperset(_MESSAGES):
        raise RuntimeError("Incomplete application command registry; refusing guild sync")
