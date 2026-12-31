"""Closed arithmetic language. No file, name, jump, call or dynamic code instructions."""
import sys


def key(program, score, depth):
    stack = []
    for op in program:
        if op == b'score':
            stack.append(score)
        elif op == b'depth':
            stack.append(depth)
        elif op in (b'1', b'2', b'4', b'8'):
            stack.append(int(op))
        elif op in (b'add', b'mul', b'sub') and len(stack) >= 2:
            y = stack.pop()
            x = stack.pop()
            stack.append(x + y if op == b'add' else x - y if op == b'sub' else x * y)
        else:
            raise ValueError('instruction or stack')
        if len(stack) > 4 or abs(stack[-1]) > 4096:
            raise ValueError('bounds')
    if len(stack) != 1:
        raise ValueError('arity')
    return stack[0]


def table(raw):
    if not raw.endswith(b'\n') or len(raw) > 64:
        raise ValueError('length')
    code = raw[:-1].split(b' ')
    if not 1 <= len(code) <= 12:
        raise ValueError('length')
    # Exhaust the entire input domain before accepting a program.
    rows = [[key(code, score, depth) for depth in range(8)] for score in (1, 2, 3)]
    if any(max(a) >= min(b) for a, b in zip(rows, rows[1:])):
        raise ValueError('cannot override primary scores')
    return [v for row in rows for v in row]


def main():
    weights = table(sys.stdin.buffer.readline(65))
    print('ready', flush=True)
    while line := sys.stdin.buffer.readline(64):
        serial, *inputs = map(int, line.split())
        if (not line.endswith(b'\n') or not 1 <= len(inputs) <= 4
                or not all(0 <= x < 24 for x in inputs)):
            raise ValueError('request')
        output = sorted(range(len(inputs)), key=lambda i: -weights[inputs[i]])
        print(serial, *output, flush=True)


if __name__ == '__main__':
    main()
