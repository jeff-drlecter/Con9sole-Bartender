"""One-off synthetic comparison for the measurement branch. Never deploy this branch."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import resource
import statistics
import struct
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = {
    'main': (ROOT / 'features/club_table.py', '12d9f39b95385b1705c2e04333ee737830f868595fe117d597aceb4f5882c96a'),
    'draft': (ROOT / 'tests/c937_drawing.py', '4ef61cb093823922dc70df02887a98e2b498a57134561198c52367f4bbe22e46'),
}
VERSIONS["fixed"] = (ROOT / "tests/c937_final.py", "e899ca51a6443e574e1cd96946d76f3282d1fe6ed6a09a2c766f7b70c21df541")


VERSIONS["efficient"] = (ROOT / "tests/c937_efficient.py", "be74dc7dda57ff7dc2aedd85b27a77115bf28dcf7a484d905e37c76474971fdc")


def memory(pid):
    # Only read our own parent process and its short-lived, unreaped draw children.
    rows = Path(f"/proc/{pid}/status").read_text().splitlines()
    return {row.split(":")[0]: int(row.split()[1]) for row in rows if row.startswith(("VmHWM:", "VmRSS:"))}


async def measure_memory(batch, count, mode):
    # Separate from timings. Record parent HWM after exec (ru_maxrss can include
    # the larger launching harness). Summed RSS is sampled and double-counts shared pages.
    from unittest.mock import patch
    active = set()
    child_highs = {}
    class Tracked(subprocess.Popen):
        def communicate(self, *args, **kwargs):
            active.add(self.pid)
            try:
                return super().communicate(*args, **kwargs)
            finally:
                active.discard(self.pid)

    combined = []
    with patch.object(subprocess, "Popen", Tracked):
        task = asyncio.create_task(batch(count))
        while not task.done():
            total = memory("self")["VmRSS"]
            for pid in active.copy():
                try:
                    record = memory(pid)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                # Child peaks are observations, not a bound on near-exit transients.
                if "VmHWM" in record and record["VmRSS"] > 0:
                    child_highs[pid] = max(child_highs.get(pid, 0), record["VmHWM"])
                    total += record["VmRSS"]
            combined.append(total)
            await asyncio.sleep(.001)
        await task
    return memory("self")["VmHWM"], sorted(child_highs.values()), max(combined)


def usage(kind):
    u = resource.getrusage(kind)
    return u.ru_utime + u.ru_stime, u.ru_maxrss // (1024 if sys.platform == 'darwin' else 1)


async def measure(mode):
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / 'tests'))
    from discord import Permissions
    if mode == 'main':
        from features import club_table as render
    elif mode == 'draft':
        import c937_drawing as render
    elif mode == 'efficient':
        import c937_efficient as render
    else:
        import c937_final as render
    src, digest = VERSIONS[mode]
    assert Path(render.__file__).resolve() == src and sha256(src.read_bytes()).hexdigest() == digest
    perms = Permissions.all()

    async def batch(count):
        pictures = await asyncio.gather(*(render.illustrated_file(
            perms, ('2♥',), ('8♦','6♦') if i == 0 else ('10♣','5♠'), True, 2, 14+i
        ) for i in range(count)))
        images = []
        for pic in pictures:
            raw = pic.fp.getvalue()
            pic.close()
            assert raw[:8] == b'\x89PNG\r\n\x1a\n' and struct.unpack('>II', raw[16:24]) == (880, 400)
            images.append(sha256(raw).hexdigest()[:16])
        return images

    for count in (1, 2):
        reference = await batch(count)
        assert len(set(reference)) == count
        wall, gaps = [], []
        cpu = usage(0)[0] + usage(-1)[0]
        for _ in range(8):
            previous = start = time.perf_counter()
            task = asyncio.create_task(batch(count))
            ticks = []
            while not task.done():
                await asyncio.sleep(.001)
                now = time.perf_counter()
                ticks.append((now-previous)*1000)
                previous = now
            assert await task == reference
            wall.append((now-start)*1000)
            gaps.append(max(ticks))
            await asyncio.sleep(.004)
        used, peak = usage(0)
        worker, child_peak = usage(-1)
        peak, child_peak, sampled = await measure_memory(batch, count, mode)
        print('C937_REPORT', json.dumps(dict(py=sys.version.split()[0], mode=mode, count=count,
              ms=round(statistics.median(wall),2), tick=round(statistics.median(gaps),2),
              worst=round(max(gaps),2), cpu=round(1000*(used+worker-cpu)/8,2),
              rss=peak, child_peak=child_peak, combined=sampled, digest=reference)), flush=True)


class IsolatedTiming(unittest.TestCase):
    def test_comparable_traffic(self):
        if sys.platform != 'linux':
            self.skipTest('Linux fixtures only')
        import itertools
        from features import club_table as old
        import c937_efficient as new
        rolls = [r for n in (2,3) for r in itertools.product(range(1,7), repeat=n)]
        before = [len(old.render_dice(r)) for r in rolls]
        after = [len(new.render_dice(r)) for r in rolls]
        print("C937_TRAFFIC", len(rolls), sum(before), sum(after), max(a-b for a,b in zip(after,before)), flush=True)
        self.assertTrue(all(a <= b for a,b in zip(after,before)))
        hands = [(('2♥',),('8♦','6♦'),True,2,14),(('10♠','9♠'),('A♣','K♥'),False,19,21),(('A♥','2♦','4♣'),('2♥','2♣','3♦','4♣','K♦'),False,17,21),(('10♥',)*12,('10♥',)*12,False,99,99)]
        for hand in hands:
            base, result = len(old.render_table(*hand)), len(new.render_table(*hand))
            print("C937_TABLE", base, result, flush=True)
            self.assertLess(result,base)


    def test_measurement(self):
        if sys.platform != 'linux':
            self.skipTest('Linux process metrics only')
        for mode in ('main','fixed','efficient','main'):
            subprocess.run([sys.executable,'-IB',str(Path(__file__).resolve()), mode], check=True, timeout=30, env={})


if __name__ == '__main__':
    asyncio.run(measure(sys.argv[1]))
