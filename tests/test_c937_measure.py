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
CHILD = """import sys,resvg_py
svg=sys.stdin.buffer.read(65536).decode('ascii')
sys.stdout.buffer.write(resvg_py.svg_to_bytes(svg_string=svg, skip_system_fonts=True))
"""


def isolated(*, svg_string, skip_system_fonts):
    assert skip_system_fonts
    return subprocess.run([sys.executable, '-IB', '-c', CHILD], env={}, input=svg_string.encode('ascii'),
                          capture_output=True, timeout=3, check=True).stdout


def usage(kind):
    u = resource.getrusage(kind)
    return u.ru_utime + u.ru_stime, u.ru_maxrss // (1024 if sys.platform == 'darwin' else 1)


async def measure(mode):
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / 'tests'))
    from discord import Permissions
    if mode == 'main':
        from features import club_table as render
    else:
        import c937_drawing as render
        if mode == 'trial':
            render.resvg_py.svg_to_bytes = isolated
    src, digest = VERSIONS['main' if mode == 'main' else 'draft']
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
        print('C937_REPORT', json.dumps(dict(py=sys.version.split()[0], mode=mode, count=count,
              ms=round(statistics.median(wall),2), tick=round(statistics.median(gaps),2),
              worst=round(max(gaps),2), cpu=round(1000*(used+worker-cpu)/8,2),
              rss=peak, child_peak=child_peak, digest=reference)), flush=True)


class IsolatedTiming(unittest.TestCase):
    def test_measurement(self):
        for mode in ('main','draft','trial','main'):
            subprocess.run([sys.executable,'-IB',str(Path(__file__).resolve()), mode], check=True, timeout=30, env={})


if __name__ == '__main__':
    asyncio.run(measure(sys.argv[1]))
