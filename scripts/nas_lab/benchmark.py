"""Bounded synthetic workloads. No live PlanBook, leaderboard, media or event ingestion."""
from collections import Counter
from contextlib import closing
import copy
import hashlib
import json
import math
from pathlib import Path
import resource
import sqlite3
import statistics
import struct
import sys
from tempfile import TemporaryDirectory
import time
import zlib

from core.json_storage import atomic_write_json
from scripts.nas_lab.recovery import require


def _chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))


def png(i):
    """Fixed 960x360 RGB bar chart. No decoder, font, external file or Pillow required."""
    rows = bytearray()
    for y in range(360):
        rows.append(0)
        for j in range(12):
            rgb = bytes((20 * j, 100 + i, 120)) if 210 - 10 * j <= y <= 340 else b'\x11\x12\x1e'
            rows.extend(rgb * 61 + b'\x11\x12\x1e' * 19)
    header = struct.pack('>IIBBBBB', 960, 360, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', header)
            + _chunk(b'IDAT', zlib.compress(rows, 6)) + _chunk(b'IEND', b''))


def _measure(name, n, operation, pressure):
    durations = []
    cpu = 0
    digest = hashlib.sha256()
    for i in range(n):
        if i % 10 == 0:
            pressure()
        start_cpu = time.process_time_ns()
        start = time.perf_counter_ns()
        result = operation(i)
        durations.append(time.perf_counter_ns() - start)
        cpu += time.process_time_ns() - start_cpu
        digest.update(repr(result).encode() + b'\n')
        if i % 10 == 9:
            time.sleep(0.1)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return dict(task=name, n=n, errors=0, p50_ms=statistics.median(durations) / 1e6,
                p95_ms=sorted(durations)[math.ceil(n * .95) - 1] / 1e6,
                cpu_ms=cpu / 1e6, cpu_pct=100 * cpu / sum(durations),
                process_peak_kib=peak // 1024 if sys.platform == 'darwin' else peak,
                signature=digest.hexdigest())


def _round(home, n, pressure):
    require(1 <= n <= 100, 'invalid sample size')
    plans = {str(k): dict(party=1, capacity=11, revision=0, members=[]) for k in range(10)}
    path = home / 'plans.json'

    def join(i):
        nonlocal plans
        updated = copy.deepcopy(plans)
        plan = updated[str(i // 10)]
        require(932 + i not in plan['members'] and
                plan['party'] + len(plan['members']) < plan['capacity'], 'invalid signup')
        plan['members'].append(932 + i)
        plan['revision'] += 1
        atomic_write_json(path, {'plans': updated})
        plans = updated
        return plan['members'], plan['revision']

    results = [_measure('join', n, join, pressure)]
    require(json.loads(path.read_bytes()) == {'plans': plans} and
            [u for p in plans.values() for u in p['members']] == list(range(932, 932 + n)),
            'signup mismatch')
    db = home / 'bench.db'
    with closing(sqlite3.connect(db, timeout=.25)) as conn:
        require(conn.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',), 'no WAL')
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute('CREATE TABLE events(guild INTEGER, event TEXT, actor INTEGER)')
        conn.execute('CREATE TABLE receipts(id INTEGER PRIMARY KEY, body TEXT)')
        actors = [i * 932 % 193 for i in range(10000)]
        with conn:
            conn.executemany("INSERT INTO events VALUES (1, 'gift', ?)", ((a,) for a in actors))
        expected = sorted(Counter(actors).items(), key=lambda x: (-x[1], x[0]))[:10]

        def rank(_):
            rows = conn.execute("SELECT actor, COUNT(*) AS total FROM events WHERE guild=1 "
                                "AND event='gift' GROUP BY actor ORDER BY total DESC, actor LIMIT 10").fetchall()
            require(rows == expected, 'rank mismatch')
            return rows

        def write(i):
            with conn:
                conn.execute('INSERT INTO receipts VALUES (?, ?)', (i, 'x' * 256))
            return i

        results.append(_measure('rank', n, rank, pressure))
        results.append(_measure('png', n, lambda i: hashlib.sha256(png(i)).hexdigest(), pressure))
        results.append(_measure('wal', n, write, pressure))
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        require(conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)] and
                conn.execute('SELECT * FROM receipts ORDER BY id').fetchall() ==
                [(i, 'x' * 256) for i in range(n)], 'WAL mismatch')
    return results


def benchmark(parent, pressure):
    rounds = []
    for n in (5, 100, 100, 100):
        pressure()
        with TemporaryDirectory(dir=parent, prefix='bench-') as tmp:
            result = _round(Path(tmp).resolve(), n, pressure)
        if n == 100:
            rounds.append(result)
    require(len({tuple(item['signature'] for item in row) for row in rounds}) == 1, 'unstable output')
    return rounds
