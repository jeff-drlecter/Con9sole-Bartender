"""Optional, read-only v1 diagnostic. No paired request or release decision."""
import os
import re
import selectors
import shlex
import subprocess
from time import monotonic

# This short-lived process runs on the inspected image, not in the Bot.
# Emit neither occupancy nor the IPC reply, even on a successful read.
_REMOTE = """
import sys, time
print('ready', flush=True)
start = time.monotonic()
print('probe', flush=True)
import asyncio, secrets
from core import voice_probe_ipc as ipc
loaded = time.monotonic()
print('import', int((loaded-start)*1000), flush=True)
candidate, running, machine, attempt = sys.argv[1:]
ipc._check_runtime(running, machine, ipc._GUILD)
request = ipc._request('compare', candidate, running, machine, attempt, secrets.token_hex(16))
checked = time.monotonic()
print('version', int((checked-loaded)*1000), flush=True)
count = asyncio.run(ipc._exchange(request))
print('exchange', int((time.monotonic()-checked)*1000), flush=True)
if type(count) is not int or count < 0:
    sys.exit(1)
print('result', flush=True)
print('end', flush=True)
"""
_STAGES = ('ready', 'probe', 'import', 'version', 'exchange', 'result', 'end')
_LIMIT = 15


def _collect(child, start, marks):
    pending = b''
    index = 0

    def remaining():
        left = _LIMIT - (monotonic() - start)
        if left <= 0:
            raise TimeoutError
        return left

    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            if not selector.select(remaining()):
                raise TimeoutError
            chunk = os.read(child.stdout.fileno(), 257)
            remaining()
            if not chunk:
                marks['eof'] = int((monotonic() - start) * 1000)
                break
            pending += chunk
            if len(pending) > 256:
                raise ValueError
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if index == len(_STAGES):
                    raise ValueError
                stage = _STAGES[index]
                if stage in ('import', 'version', 'exchange'):
                    match = re.fullmatch(stage.encode() + rb' (0|[1-9][0-9]{0,4})\r?', line)
                    if not match or int(match[1]) >= _LIMIT * 1000:
                        raise ValueError
                    marks['remote_' + stage] = int(match[1])
                elif line not in (stage.encode(), stage.encode() + b'\r'):
                    raise ValueError
                marks[stage] = int((monotonic() - start) * 1000)
                index += 1
    code = child.wait(timeout=remaining())
    elapsed = monotonic() - start
    marks['exit'] = int(elapsed * 1000)
    if not 0 <= elapsed < _LIMIT:
        raise TimeoutError
    if code or pending or index != len(_STAGES):
        raise ValueError


def measure(command, identity):
    marks = {}
    status = 'invalid'
    try:
        remote = shlex.join(['python', '-u', '-c', _REMOTE, *identity])
        start = monotonic()
        with subprocess.Popen([*command[:-1], remote], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL) as child:
            try:
                _collect(child, start, marks)
            finally:
                if child.poll() is None:
                    child.kill()
        status = 'complete'
    except (TimeoutError, subprocess.TimeoutExpired):
        status = 'timeout'
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    times = ' '.join(f'{name}_ms={value}' for name, value in marks.items())
    print(f'Voice timing (Beta) status={status} {times} manual_required=true')
    return int(status != 'complete')
