"""Literal, bounded phrase rules. Only explicit admin rules are persisted."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re

from core.sqlite_storage import connect_sqlite, enable_wal

ACTIONS = {'ask', 'join', 'recruit', 'interest'}
TOKEN = '{人數}'


def normalize(text):
    if not isinstance(text, str) or len(text) > 60:
        return ''
    return re.sub(r'[ \t\u3000]', '', text.strip()).rstrip('?？!！。')


@dataclass(frozen=True)
class Rule:
    scope: int
    phrase: str
    action: str
    missing: int | None
    enabled: bool
    revision: int


class Conflict(ValueError):
    pass


def validate(scope, phrase, action, missing=None):
    phrase = normalize(phrase)
    if (type(scope) is not int or scope < 0 or not phrase or '\n' in phrase or '\r' in phrase
            or '@' in phrase or action not in ACTIONS or phrase.count(TOKEN) > 1
            or ('{' in phrase.replace(TOKEN, '') or '}' in phrase.replace(TOKEN, ''))):
        raise ValueError('請輸入 1–60 字的完整句子；只支援一個 {人數}，不接受標註或其他變數。')
    if missing is not None and (type(missing) is not int or not 1 <= missing <= 99):
        raise ValueError('固定缺額必須是 1–99。')
    if (action != 'recruit' and (missing is not None or TOKEN in phrase)
            or TOKEN in phrase and missing is not None):
        raise ValueError('只有「招募」可填缺額；固定缺額與 {人數} 請擇一。')
    return phrase


class PhraseRules:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with connect_sqlite(self.path) as db:
            enable_wal(db)
            db.execute('''CREATE TABLE IF NOT EXISTS phrase_rules (
                scope INTEGER NOT NULL, phrase TEXT NOT NULL, action TEXT NOT NULL,
                missing INTEGER, enabled INTEGER NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(scope, phrase))''')

    def list(self, scope=None):
        with connect_sqlite(self.path) as db:
            rows = db.execute('SELECT * FROM phrase_rules' + (' WHERE scope=?' if scope is not None else '')
                              + ' ORDER BY scope DESC, phrase', () if scope is None else (scope,)).fetchall()
        return [Rule(*row) for row in rows]

    def save(self, scope, phrase, action, missing=None, enabled=True, *, expected=0):
        phrase = validate(scope, phrase, action, missing)
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision FROM phrase_rules WHERE scope=? AND phrase=?', (scope, phrase)).fetchone()
            if (row[0] if row else 0) != expected:
                raise Conflict('規則已由另一個表單改動；請重新開啟，避免覆蓋。')
            if not row and db.execute('SELECT COUNT(*) FROM phrase_rules').fetchone()[0] >= 500:
                raise ValueError('規則已達 500 條上限。')
            db.execute('INSERT OR REPLACE INTO phrase_rules VALUES (?,?,?,?,?,?)',
                       (scope, phrase, action, missing, int(bool(enabled)), expected + 1))
        return Rule(scope, phrase, action, missing, bool(enabled), expected + 1)

    def resolve(self, text, channel_id, fallback, *, overlay=None):
        normalized = normalize(text)
        if not normalized:
            return None
        with connect_sqlite(self.path) as db:
            rows = db.execute('SELECT * FROM phrase_rules WHERE scope IN (0,?) ORDER BY scope DESC', (channel_id,)).fetchall()
        rules = [Rule(*row) for row in rows]
        if overlay is not None:
            validate(overlay.scope, overlay.phrase, overlay.action, overlay.missing)
            rules = [rule for rule in rules if (rule.scope, rule.phrase) != (overlay.scope, overlay.phrase)]
            if overlay.scope in (0, channel_id):
                rules.append(overlay)
        matches = []
        for rule in rules:
            missing = rule.missing
            if TOKEN in rule.phrase:
                before, after = rule.phrase.split(TOKEN)
                if not normalized.startswith(before) or not normalized.endswith(after):
                    continue
                value = normalized[len(before):len(normalized)-len(after) if after else None]
                if not re.fullmatch(r'[1-9][0-9]?', value):
                    continue
                missing = int(value)
            elif rule.phrase != normalized:
                continue
            matches.append((rule, missing))
        if matches:
            # Disable wins over *any* matching enabled/global/built-in rule. Fail closed
            # when two differently worded templates could otherwise disagree.
            if any(not rule.enabled for rule, _ in matches):
                return None
            specific = [(rule, missing) for rule, missing in matches if rule.scope == channel_id]
            choices = specific or matches
            results = {(rule.action, missing) for rule, missing in choices}
            if len(results) != 1:
                return None
            from features.squad_chat_prompt import Request
            return Request(*results.pop())
        return fallback(text)


@lru_cache(maxsize=4)
def _store(path):
    return PhraseRules(path)


def get_rules():
    from core.storage_paths import DATA_DIR
    return _store(str(DATA_DIR / 'squad_phrase_rules.sqlite3'))
