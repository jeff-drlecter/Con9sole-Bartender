"""One persistent connection, inline A, replaceable read-only worker B."""
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from functools import lru_cache

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
from fixture import build
from limits import MIB, inspect, require

CASES = [(query, code) for query in ('搵隊友', '開咪', '公會卡', '每日簽到', '組隊提醒',
         'IG', 'TFT', 'Teamfight', '每週回顧', '會員卡', '今日未有呢個功能', '')
         for code in ('hk', 'tw')]
N = len(CASES)
# B attempts to take over after one full cycle. Faults occur after another cycle.
MODES = ('healthy', 'bad-start', 'stuck-start', 'crash', 'stale-id', 'bad-result', 'stall', 'healthy')
COUNT = N * 6
FAULT = N * 2
TIMEOUT = 0.20


def send(stream, message):
    stream.write((json.dumps(message) + '\n').encode())
    stream.flush()


def candidate(mode, lookup):
    # B caches only the fixed public fixtures. No player-specific data or writes.
    cached = lru_cache(maxsize=N)(lookup)
    answers = [cached(*case) for case in CASES]
    if mode == 'stuck-start':
        os.write(1, b'[')  # Even a partial frame must respect the deadline.
        time.sleep(3)
    send(sys.stdout.buffer, ['ready', [] if mode == 'bad-start' else answers])
    for line in sys.stdin.buffer:
        seq = int(line)
        result = cached(*CASES[seq % N])
        if seq % COUNT == FAULT:
            if mode == 'crash':
                os._exit(17)
            if mode == 'stall':
                time.sleep(3)
            if mode == 'stale-id':
                seq -= 1
            if mode == 'bad-result':
                result = ['mismatch']
        send(sys.stdout.buffer, [seq, result])


def read_worker(proc, timeout):
    until = time.monotonic() + timeout
    data = bytearray()
    while not data.endswith(b'\n'):
        left = until - time.monotonic()
        if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
            raise TimeoutError
        part = os.read(proc.stdout.fileno(), 65536)
        if not part:
            raise EOFError
        data.extend(part)
        if len(data) > 65536:
            raise ValueError('oversize response')
    return json.loads(data)


def stop(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=2)


def gateway(fd, folder, lookup):
    reference = [lookup(*case) for case in CASES]
    require(reference[0] and not reference[-1], 'missing positive/negative control')
    with socket.socket(fileno=fd) as conn, conn.makefile('rwb') as io:
        send(io, 'ready')
        for index, mode in enumerate(MODES):
            with subprocess.Popen([sys.executable, '-IB', str(HERE), 'worker', folder, mode],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                active = False
                event = 'ok'
                try:
                    for step in range(COUNT):
                        seq = index * COUNT + step
                        require(int(io.readline()) == seq, 'unexpected input')
                        if step == N:
                            try:
                                active = read_worker(proc, 0.55) == ['ready', reference]
                                if not active:
                                    event = 'rejected'
                            except TimeoutError:
                                event = 'not-ready'
                            except (EOFError, ValueError):
                                event = 'rejected'
                            if not active:
                                stop(proc)
                        if active:
                            try:
                                send(proc.stdin, seq)
                                reply = read_worker(proc, TIMEOUT)
                                if not isinstance(reply, list) or len(reply) != 2:
                                    event = 'invalid'
                                elif reply[0] != seq:
                                    event = 'wrong-id'
                                elif reply[1] != reference[seq % N]:
                                    event = 'wrong-result'
                            except ValueError:
                                event = 'invalid'
                            except (BrokenPipeError, EOFError):
                                event = 'exited'
                            except TimeoutError:
                                event = 'timeout'
                            if event != 'ok':
                                active = False
                                stop(proc)
                        if not active:
                            # Safe ONLY for pure reads. Never replay a side effect.
                            reply = [seq, lookup(*CASES[seq % N])]
                        send(io, [*reply, 'B' if active else 'A', event])
                finally:
                    stop(proc)
        # Stay alive so the client can test loss of the connection owner.
        io.readline()


def connection(linux):
    if not linux:
        return socket.socketpair()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=5)
        server, _ = listener.accept()
        for endpoint in (client, server):
            endpoint.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return client, server


def run(folder, lookup, linux):
    reference = [lookup(*case) for case in CASES]
    expected = ('ok', 'rejected', 'not-ready', 'exited', 'wrong-id', 'wrong-result', 'timeout', 'ok')
    client, server = connection(linux)
    client.settimeout(6)
    fd = server.fileno()
    with client, server, client.makefile('rwb') as io, subprocess.Popen(
            [sys.executable, '-IB', str(HERE), 'gateway', folder, str(fd)], pass_fds=(fd,)) as owner:
        server.close()
        try:
            require(json.loads(io.readline()) == 'ready', 'gateway unavailable')
            # Synthetic pressure, not a measurement of the actual Bot.
            if linux:
                padding = b'x' * max(0, 180 * MIB - inspect())
                require(inspect() >= 175 * MIB, 'insufficient baseline pressure')
                print('PAD bytes', len(padding), flush=True)
            for index, mode in enumerate(MODES):
                samples = []
                counts = Counter()
                end = COUNT if mode == 'healthy' else N if mode.endswith('-start') else FAULT
                for step in range(COUNT):
                    seq = index * COUNT + step
                    start = time.monotonic()
                    send(io, seq)
                    number, paths, source, status = json.loads(io.readline())
                    samples.append((time.monotonic() - start) * 1000)
                    require(number == seq and paths == reference[seq % N], 'lost/extra/incorrect reply')
                    require(source == ('B' if N <= step < end else 'A'), 'wrong route')
                    require(status == ('ok' if step < end else expected[index]), 'wrong fallback')
                    counts[source] += 1
                # Nearest-rank p95 and a separate hard bound including the fault.
                ordered = sorted(samples)
                print('HANDOFF', index, mode, 'A', counts['A'], 'B', counts['B'], status,
                      'p50_ms %.2f p95_ms %.2f max_ms %.2f' %
                      (ordered[(COUNT-1)//2], ordered[(95*COUNT-1)//100], ordered[-1]), flush=True)
                require(ordered[-1] < 1000, 'one-second synthetic response budget exceeded')
                if linux:
                    inspect()
            require(owner.poll() is None, 'owner disappeared early')
            owner.terminate()
            require(owner.wait(timeout=2) == -15 and io.readline() == b'', 'negative control failed')
            print('CONTROL owner terminated: EOF detected', flush=True)
        finally:
            stop(owner)
    if linux:
        inspect()
    print('RESULT', 'linux-tcp' if linux else 'local-socketpair', 'connections 1',
          'requests', COUNT * len(MODES), 'reconnects 0', 'incorrect 0', flush=True)


def load(folder):
    sys.path.insert(0, folder)
    from lookup import find_paths
    return find_paths


if __name__ == '__main__':
    action, *args = sys.argv[1:]
    if action in ('linux', 'local') and not args:
        if action == 'linux':
            inspect()
        with tempfile.TemporaryDirectory() as temp:
            build(HERE.parents[2], Path(temp))
            run(temp, load(temp), action == 'linux')
    elif action == 'gateway':
        gateway(int(args[1]), args[0], load(args[0]))
    elif action == 'worker':
        candidate(args[1], load(args[0]))
    else:
        raise SystemExit('Choose local or linux')
