"""Require the actual Linux container limits. Never change host settings."""
import os
from pathlib import Path

MIB = 1024 ** 2
CG = Path('/sys/fs/cgroup')


def require(value, reason):
    if not value:
        raise RuntimeError(reason)


def inspect():
    require(os.getuid() == os.geteuid() == 10001, 'require unprivileged lab user')
    require(Path('/proc/self/cgroup').read_text().strip() == '0::/', 'need private cgroup v2')
    mounts = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
    for path in ('/', str(CG)):
        require(any(m[4] == path and 'ro' in m[5].split(',') for m in mounts), 'need read-only mounts')
    require(os.listdir('/sys/class/net') == ['lo'], 'need loopback only')

    def value(name):
        return (CG / name).read_text().strip()

    quota, period = map(int, value('cpu.max').split())
    require(quota == period > 0, 'need one CPU quota')
    require(int(value('memory.max')) == 256 * MIB, 'need 256 MiB')
    require(int(value('memory.swap.max')) == int(value('memory.swap.current')) == 0, 'need no swap')
    events = dict(row.split() for row in value('memory.events').splitlines())
    require(all(int(events[key]) == 0 for key in ('high', 'max', 'oom', 'oom_kill')), 'memory pressure')
    current = int(value('memory.current'))
    peak = int(value('memory.peak'))
    require(0 < current <= peak <= 216 * MIB, 'need 40 MiB spare memory')
    print('LIMITS', 'cpu', quota, period, 'memory_MiB 256 swap 0',
          'current_MiB', round(current/MIB, 2), 'peak_MiB', round(peak/MIB, 2), events, flush=True)
    return current
