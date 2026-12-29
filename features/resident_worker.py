"""Pure lookup of compiled public aliases and feature modes. No Discord, query text or application imports."""
import json
import sys


def main():
    source = sys.stdin.buffer
    table = json.loads(source.readline(1024))
    for line in source:
        serial, slot = json.loads(line)
        print(json.dumps([serial, table[slot]], separators=(',', ':')), flush=True)


if __name__ == '__main__':
    main()
