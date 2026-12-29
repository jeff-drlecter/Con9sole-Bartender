"""Pure ranking worker. Only the parent can access Discord or build controls."""
import json
import re
import sys
import unicodedata

VERSION = "indexed-v1"


def key(text):
    return ''.join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def rank(index, text):
    query = key(text)
    groups = [[], [], []]
    for pos, (keys, instagram) in enumerate(index):
        if query in keys:
            score = 3
        elif any(query in word for word in keys):
            score = 2
        elif any(len(word) > 1 and word in query for word in keys):
            if instagram and not re.search(r'(?<![a-z0-9])ig(?![a-z0-9])',
                                           unicodedata.normalize('NFKC', text).casefold()):
                continue
            score = 1
        else:
            continue
        groups[3 - score].append([score, pos])
    return (groups[0] + groups[1] + groups[2])[:4]


def main():
    init = sys.stdin.buffer.readline(131072)
    if not init:
        return
    catalogs, vocabulary = json.loads(init)
    indexes = [[(tuple(filter(None, map(key, labels))), ig) for labels, ig in rows]
               for rows in catalogs]
    for line in sys.stdin.buffer:
        serial, locale, slot = json.loads(line)
        result = rank(indexes[locale], vocabulary[slot])
        print(json.dumps([VERSION, serial, result], separators=(',', ':')), flush=True)


if __name__ == '__main__':
    main()
