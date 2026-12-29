"""Second, offline-only implementation. Precompute the full finite table on startup."""
import json
import re
import sys
import unicodedata


def normalize(text):
    return unicodedata.normalize('NFKC', text).casefold()


def key(text):
    return ''.join(ch for ch in normalize(text) if ch.isalnum())


def rank(catalog, term):
    query = key(term)
    matches = []
    for pos, (labels, instagram) in enumerate(catalog):
        values = [key(label) for label in labels]
        if query in values:
            score = 3
        elif any(query in value for value in values):
            score = 2
        elif any(len(value) > 1 and value in query for value in values):
            if instagram and not re.search(r'(?<![a-z0-9])ig(?![a-z0-9])', normalize(term)):
                continue
            score = 1
        else:
            continue
        matches.append([score, pos])
    return sorted(matches, key=lambda row: -row[0])[:4]


def main():
    # Only the isolated harness passes a response limit to exercise protocol drift.
    compatible = int(sys.argv[1]) if len(sys.argv) == 2 else None
    catalogs, terms = json.loads(sys.stdin.buffer.readline(131072))
    table = [[rank(catalog, term) for term in terms] for catalog in catalogs]
    for index, line in enumerate(sys.stdin.buffer):
        serial, locale, slot = json.loads(line)
        result = table[locale][slot]
        if compatible is not None and index >= compatible:
            reply = dict(protocol='future-v3', request=serial, rows=result)
        else:
            reply = ['cached-v2', serial, result]
        print(json.dumps(reply, separators=(',', ':')), flush=True)


if __name__ == '__main__':
    main()
