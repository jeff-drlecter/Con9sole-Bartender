"""Keep functional channel lookup compatible with approved display emoji suffixes."""
import unicodedata


def plain_channel_name(name):
    # Only edge decoration: preserve all internal text, punctuation and game names.
    def decoration(char):
        return char.isspace() or char in '|｜' or unicodedata.category(char)[0] in ('S', 'M') or unicodedata.category(char)=='Cf'
    while name and decoration(name[0]):name=name[1:]
    while name and decoration(name[-1]):name=name[:-1]
    return name


SQUAD_CHAT_LABELS = ('吹水組隊', '聊天組隊')


def squad_chat_label(name, slug=None):
    # Only the established speech bubble may decorate a game chat.
    prefix, _, label = name.removesuffix('💬').rstrip().rpartition('-')
    if not prefix.strip() or (slug is not None and prefix != slug):
        return ''
    return label if label in SQUAD_CHAT_LABELS else ''


def is_squad_chat_name(name):
    return bool(squad_chat_label(name))
