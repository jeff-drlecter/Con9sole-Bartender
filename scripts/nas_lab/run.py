"""Manual, bounded Linux container fixture. No host path, runtime data or connection options."""
import argparse
import fcntl
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import resource
import signal
import sqlite3
import stat
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parents[2]
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))

from scripts.nas_lab.recovery import replay, require


def pressure(limit=.85):
    mem = {s.split(':')[0]: int(s.split()[1]) for s in Path('/proc/meminfo').read_text().splitlines()
           if s.startswith(('MemAvailable:', 'MemTotal:'))}
    load = os.getloadavg()[0]
    cpus = os.cpu_count()
    require(mem['MemAvailable'] >= max(262144, mem['MemTotal'] * .15) and
            cpus and 0 <= load < cpus * limit, 'host pressure')
    return dict(load1=load, cpu_count=cpus, free_kib=mem['MemAvailable'])


def _cgroup(unified, legacy):
    root = Path('/sys/fs/cgroup')
    path = root / unified
    return int((path if path.is_file() else root / legacy).read_text())


def _mount(lines):
    mounts = [line.split() for line in lines if line.split()[4].startswith('/synthetic')]
    require(len(mounts) == 1 and mounts[0][4] == '/synthetic', 'dedicated mount required')
    mount = mounts[0]
    fs = mount[mount.index('-') + 1]
    require(fs in ('btrfs', 'ext4', 'xfs') and
            re.fullmatch(r'.*/volumes/[0-9a-f]{64}/_data', mount[3]), 'anonymous local volume required')
    return fs


def _empty(folder):
    info = folder.lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and
            info.st_uid == os.geteuid() and not any(folder.iterdir()), 'unsafe or nonempty scratch')


def _guard(folder):
    require(sys.platform == 'linux' and sys.flags.isolated and sys.dont_write_bytecode and __debug__
            and sys.version_info[:2] in ((3, 11), (3, 13)), 'isolated Linux Python required')
    require(os.getuid() == os.getgid() == 10001 and set(os.getgroups()) <= {10001}
            and os.statvfs('/').f_flag & os.ST_RDONLY and not os.path.lexists('/data')
            and not os.path.lexists('/var/run/docker.sock'), 'unsafe environment')
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    require(int(status['NoNewPrivs']) == 1 and int(status['CapEff'], 16) == 0, 'unsafe privileges')
    require({line.split(':')[0].strip() for line in Path('/proc/net/dev').read_text().splitlines()[2:]} == {'lo'}
            and not Path('/proc/net/route').read_text().splitlines()[1:]
            and all(line.split()[-1] == 'lo' for line in Path('/proc/net/ipv6_route').read_text().splitlines()),
            'network must be disabled')
    fs = _mount(Path('/proc/self/mountinfo').read_text().splitlines())
    space = os.statvfs(folder)
    require(space.f_bavail * space.f_frsize > 2**30, 'disk pressure')
    memory = _cgroup('memory.max', 'memory/memory.limit_in_bytes')
    weight = _cgroup('cpu.weight', 'cpu/cpu.shares')
    require(memory == 160 * 1024**2 and 0 < weight <= 16, 'check memory and CPU limits')
    revision = (ROOT / 'REVISION').read_text()
    require(re.fullmatch('[0-9a-f]{40}', revision), 'missing revision')
    pins = (ROOT / 'requirements.txt').read_bytes()
    packages = re.findall(r'^([\w-]+)==([^ ;\n]+)', pins.decode(), re.M)
    require(packages, 'empty requirements')
    for name, version in packages:
        if name != 'audioop-lts' or sys.version_info >= (3, 13):
            require(metadata.version(name) == version, 'dependency mismatch')
    return dict(revision=revision, filesystem=fs, python=sys.version.split()[0], sqlite=sqlite3.sqlite_version,
                zlib=zlib.ZLIB_RUNTIME_VERSION, architecture=os.uname().machine,
                memory_bytes=memory, cpu_weight=weight, requirements_sha256=hashlib.sha256(pins).hexdigest(),
                **pressure())


def _timeout(*_):
    raise TimeoutError('lab time budget exhausted')


def run(mode):
    volume = Path('/synthetic')
    conditions = _guard(volume)
    os.umask(0o077)
    os.nice(18)
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(245)
    for key, size in ((resource.RLIMIT_CPU, 32), (resource.RLIMIT_NPROC, 8), (resource.RLIMIT_FSIZE, 4194304)):
        resource.setrlimit(key, (size, size))
    lock = os.open(volume, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _empty(volume)
        with tempfile.TemporaryDirectory(dir=volume, prefix='c932-') as temp:
            folder = Path(temp)
            _empty(folder)
            print(json.dumps(dict(mode=mode, conditions=conditions)))
            if mode == 'recovery':
                result = replay(folder, pressure)
            elif mode == 'voice':
                from scripts.nas_lab.voice import verify
                result = verify(folder)
            else:
                require(mode == 'benchmark', 'unknown mode')
                from scripts.nas_lab.benchmark import benchmark
                for i in range(3):
                    if i:
                        time.sleep(5)
                    pressure(.55)
                signal.alarm(180)
                result = benchmark(folder, pressure)
            _empty(folder)
        _empty(volume)
        print(json.dumps(dict(synthetic=True, empty=True, result=result)))
    finally:
        os.close(lock)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('recovery', 'voice', 'benchmark'))
    try:
        run(parser.parse_args().mode)
    except Exception as exc:
        print(f'INCOMPLETE errors>=1 {type(exc).__name__}: {exc}', file=sys.stderr)
        raise SystemExit(1)
