"""Split unittest discovery at module boundaries. Run via verify.py with a clean env."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest


def split(suite):
    groups = [unittest.TestSuite(), unittest.TestSuite()]
    sizes = [0, 0]
    for module in sorted(suite, key=lambda s: -s.countTestCases()):
        index = sizes.index(min(sizes))
        groups[index].addTest(module)
        sizes[index] += module.countTestCases()
    # Equal case counts can put both subprocess-heavy release suites on
    # one worker. Separate just those modules without reordering the rest.
    for index, group in enumerate(groups):
        names = {next(ids(mod), '').partition('.')[0]: mod for mod in group}
        if 'test_voice_cutover' in names and 'test_resident_release' in names:
            cutover = names['test_voice_cutover']
            groups[index] = unittest.TestSuite(mod for mod in group if mod is not cutover)
            groups[1 - index].addTest(cutover)
            break
    # The direct GitHub runner now exercises a full TLS exchange and signed
    # policy per case. Keep that suite away from the long cutover fixtures.
    for index, group in enumerate(groups):
        if any(next(ids(mod), '').startswith('test_voice_cutover.') for mod in group):
            for target, name in ((1 - index, 'test_voice_machine_observation'),
                                 # Leave room for the signed recovery cases.
                                 (index, 'test_voice_observation_link'),
                                 (index, 'test_scheduled_release'),
                                 (1 - index, 'test_voice_fence'),
                                 (1 - index, 'test_voice_observation_authority'),
                                 # Keep the two Git-backed admission suites off the
                                 # TLS-heavy worker, independent of discovery counts.
                                 (index, 'test_release_admission'),
                                 (index, 'test_release_control')):
                for mod in list(groups[1 - target]):
                    if next(ids(mod), '').startswith(name + '.'):
                        groups[1 - target] = unittest.TestSuite(m for m in groups[1 - target] if m is not mod)
                        groups[target].addTest(mod)
            break
    return groups


def ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from ids(item)
        else:
            yield item.id()


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []
        self.timings = []

    def startTest(self, test):
        self.started.append(test.id())
        self.start = time.monotonic()
        super().startTest(test)

    def stopTest(self, test):
        self.timings.append((time.monotonic() - self.start, test.id()))
        super().stopTest(test)


def worker(index, report):
    loader = unittest.TestLoader()
    suite = loader.discover("tests")
    if loader.errors:
        raise SystemExit("\n".join(loader.errors))
    expected = list(ids(suite))
    result = unittest.TextTestRunner(resultclass=TimedResult, verbosity=0).run(split(suite)[index])
    for seconds, name in sorted(result.timings, reverse=True)[:3]:
        print(f"Group {index + 1}: {seconds:.3f}s {name}")
    if not result.wasSuccessful():
        raise SystemExit(1)
    report.write_text(json.dumps([expected, result.started]))


def validate(left, right):
    expected, first = left
    other, second = right
    if not expected or expected != other:
        raise ValueError("Empty or inconsistent unittest discovery across processes")
    missing = Counter(expected) - Counter(first + second)
    extra = Counter(first + second) - Counter(expected)
    if missing or extra:
        raise ValueError(f"Test execution mismatch: missing={missing}, extra={extra}")
    return len(expected)


def run_parallel(root, env):
    started = time.monotonic()
    base = Path(env["DRINK_DATA_DIR"])

    def run(index):
        data = base / f"data-{index}"
        data.mkdir()
        report = base / f"report-{index}.json"
        subprocess.run([sys.executable, "-m", "scripts.parallel_checks", str(index), str(report)],
                       cwd=root, env=dict(env, DRINK_DATA_DIR=str(data)), check=True)
        return json.loads(report.read_text())

    with ThreadPoolExecutor(2) as pool:
        count = validate(*pool.map(run, range(2)))
    print(f"Verified {count} test executions across both groups in {time.monotonic() - started:.3f}s")


if __name__ == "__main__":
    worker(int(sys.argv[1]), Path(sys.argv[2]))
