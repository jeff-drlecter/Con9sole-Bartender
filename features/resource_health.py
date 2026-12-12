"""On-demand VM headroom. Only aggregate readings live in the cog's memory."""
from collections import deque
from pathlib import Path
from shutil import disk_usage
from threading import Lock


def _cpu_ticks():
    # Linux aggregate CPU counters. Guest time is already included in user/nice.
    with Path("/proc/stat").open() as stream:
        label, *fields = stream.readline().split()
    if label != "cpu" or len(fields) < 5:
        return None
    ticks = [int(value) for value in fields[:8]]
    return sum(ticks), ticks[3] + ticks[4]


def _ram():
    with Path("/proc/meminfo").open() as stream:
        values = {key: int(amount) for key, amount, *_ in map(str.split, stream)
                  if key in {"MemTotal:", "MemAvailable:"}}
    return values["MemTotal:"] * 1024, values["MemAvailable:"] * 1024


def _disk(path):
    usage = disk_usage(path)
    return usage.total, usage.free


def _read(reader, *args):
    try:
        return reader(*args)
    except (OSError, ValueError, KeyError):
        return None


def _remaining(values):
    if values:
        total, free = values
        if total > 0 and 0 <= free <= total:
            return 100 * free / total
    return None


class ResourceTrend:
    def __init__(self):
        self._lock = Lock()
        self._last_cpu = None
        self._samples = deque(maxlen=4)

    def sample(self, directory):
        with self._lock:
            prior, self._last_cpu = self._last_cpu, _read(_cpu_ticks)
            cpu = None
            if prior and self._last_cpu:
                cpu = _remaining((self._last_cpu[0] - prior[0], self._last_cpu[1] - prior[1]))
            ram, disk = _read(_ram), _read(_disk, directory)
            self._samples.append((cpu, _remaining(ram), _remaining(disk)))
            columns = list(zip(*self._samples))

        lines = []
        for name, samples, amounts in zip(("CPU 閒置（兩次取樣間）", "RAM 可用", "資料磁碟可用"),
                                           columns, (None, ram, disk)):
            trend = " → ".join("未知" if v is None else f"{v:.1f}%" for v in samples)
            warning = " ⚠️ 餘量 ≤ 10%" if samples[-1] is not None and samples[-1] <= 10 else ""
            if amounts and samples[-1] is not None:
                total, free = amounts
                trend += f"（{free/1024**2:.1f} / {total/1024**2:.1f} MiB）"
            lines.append(f"{name}：{trend}{warning}")
        return "\n".join(lines)
