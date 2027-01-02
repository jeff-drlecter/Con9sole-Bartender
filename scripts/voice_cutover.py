"""Extra stop condition for ordinary releases. Never replace manual checks."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
from time import monotonic
import zlib

from core.voice_probe_ipc import MANUAL_WAIT, PAIR_WINDOW, pair_request
from scripts.voice_compare import identity

REPLY_WINDOW = 5

# Fly's JSON can omit a zero exit_code. Never use that omission as evidence:
# wait for the actual guard to exit cleanly before emitting its completion.
_EXEC = r"""
import base64, hashlib, subprocess, sys, zlib
payload, digest, *args = sys.argv[1:]
args[0] = zlib.decompress(base64.b64decode(args[0], validate=True)).decode()
if hashlib.sha256('\0'.join([payload, *args]).encode()).hexdigest() != digest:
    sys.exit(1)
child = subprocess.run([sys.executable, '-u', '-c', payload, *args],
                       cwd='/app', stdin=subprocess.DEVNULL, capture_output=True)
if child.returncode or child.stderr:
    for marker in (b'persisted-stop', b'plans-changed', b'persisted-busy'):
        if child.stdout == b'ready\n' + marker + b'\n':
            print(marker.decode())
    if b'\n{"covered":false,"humans":null}\n' in child.stdout:
        print('probe-unavailable')
    sys.exit(1)
output = child.stdout + b'guard-exited-zero\n'
if args[2:3] == ['manual']:
    import json
    print(json.dumps({'stdout': output.decode('ascii'), 'exit_code': 0}))
else:
    sys.stdout.buffer.write(output)
"""

# Sent inline to the existing machine. Use the candidate's persisted check and
# the *running* paired probe. Nothing from the check's stdout is a voice reply.
_REMOTE = """
import subprocess, sys, time
print('ready', flush=True)
start = time.monotonic()
source, snapshot, phase, *fields = sys.argv[1:]
if phase == 'after-backup':
    result = subprocess.run([sys.executable, '-c', source, '--require-idle', '--match-plans', snapshot],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode:
        code = 'persisted-stop'
        if result.stderr.startswith(b'Plan book changed after preflight.'):
            code = 'plans-changed'
        elif result.stderr.startswith(b'Deployment held:'):
            code = 'persisted-busy'
        print(code, flush=True)
        sys.exit(1)
elif phase not in ('preflight', 'manual'):
    sys.exit(1)
probe = time.monotonic()
print('probe', int((probe-start)*1000), flush=True)
from core import voice_probe_ipc
status = voice_probe_ipc.main(['--pair', phase, *fields])
print('end', int((time.monotonic()-probe)*1000), flush=True)
sys.exit(status)
"""


class Hold(ValueError):
    """Only fixed, non-sensitive categories may reach the Actions log."""


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise Hold('duplicate_exec_field')
    return data


def _unpack(result):
    if result.returncode or result.stderr:
        raise Hold('exec_transport_failed')
    if len(result.stdout) > 4096:
        raise Hold('invalid_exec_output')
    try:
        data = json.loads(result.stdout.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise Hold('invalid_exec_output') from None
    if (not isinstance(data, dict) or set(data) - {'stdout', 'stderr', 'exit_code'}
            or not isinstance(data.get('stdout'), str) or data.get('stderr', '') != ''):
        raise Hold('invalid_exec_output')
    output = data['stdout']
    code = data.get('exit_code', 0)
    if type(code) is not int or code != 0:
        raise Hold({'persisted-stop\n': 'persisted_unavailable', 'plans-changed\n': 'plans_changed',
                    'persisted-busy\n': 'persisted_blocked', 'probe-unavailable\n': 'probe_unavailable'}
                   .get(output, 'remote_failed'))
    suffix = 'guard-exited-zero\n'
    if not output.isascii() or not output.endswith(suffix):
        raise Hold('missing_guard_exit')
    return output[:-len(suffix)].encode('ascii')


def _command(machine, payload, source, *args, timeout=REPLY_WINDOW):
    # The complete inspector exceeds Machine Exec's request size in plain
    # text. Keep the candidate's exact bytes, even on an older running image.
    packed = base64.b64encode(zlib.compress(source.encode(), 9)).decode('ascii')
    remote = shlex.join(['python', '-u', '-c', _EXEC, payload,
                         hashlib.sha256('\0'.join([payload, source, *args]).encode()).hexdigest(),
                         packed, *args])
    # A human wait can exceed Machine Exec's 60s ceiling. Only this wait
    # uses the existing non-interactive SSH path, pinned to the same machine.
    if args[1:2] == ('manual',):
        return ['flyctl', 'ssh', 'console', '--app', 'con9sole-bartender',
                '--machine', machine, '--quiet', '-C', remote]
    return ['flyctl', 'machine', 'exec', '--app', 'con9sole-bartender',
            '--json', '--timeout', str(timeout), machine, remote]


def _reply(raw, expected, *, manual=False):
    frame = re.fullmatch(rb'ready\r?\nprobe ([0-9]{1,4})\r?\n([^\r\n]+)\r?\nend ([0-9]{1,5})\r?\n', raw)
    if not frame or (not manual and len(frame[3]) > 4):
        raise Hold('malformed_reply')
    if frame[2] != expected + b' 0':
        if re.fullmatch(re.escape(expected) + rb' [1-9][0-9]{0,18}', frame[2]):
            raise Hold('occupied')
        raise Hold('echo_mismatch')
    return int(frame[1]), int(frame[3])


def check(phase, context, ticket, snapshot='-'):
    fields = (phase, *context, ticket, secrets.token_hex(16))
    expected = pair_request(*fields)
    source = '-'
    if phase == 'after-backup':
        if not re.fullmatch('[0-9a-f]{64}', snapshot):
            raise Hold('invalid_snapshot')
        source = Path(__file__).with_name('inspect_round_readiness.py').read_text()
        if not source.strip():
            raise Hold('missing_inspector')
    # Separate, bounded human wait. Never extend either automated read.
    limit = MANUAL_WAIT + REPLY_WINDOW if phase == 'manual' else REPLY_WINDOW
    command = _command(context[2], _REMOTE, source, snapshot, *fields, timeout=limit)
    started = monotonic()
    try:
        try:
            result = subprocess.run(command, capture_output=True, timeout=limit)
        except subprocess.TimeoutExpired:
            raise Hold('exec_timeout') from None
        except OSError:
            raise Hold('exec_launch_failed') from None
        persisted, probe = _reply(_unpack(result), expected, manual=phase == 'manual')
        elapsed = monotonic() - started
        if not 0 <= elapsed < limit:
            raise Hold('reply_expired')
        print(f'Voice {phase} total_ms={int(elapsed*1000)} persisted_ms={persisted} probe_ms={probe}',
              flush=True)
    except Hold:
        print(f'Voice {phase} total_ms={int((monotonic()-started)*1000)}', flush=True)
        raise
    return started


def run(env, args):
    if env['REQUEST'] != 'ordinary' or env.get('CANDIDATE'):
        raise Hold('invalid_mode')
    context = identity(env)
    candidate, running, machine, attempt = context
    directory = Path(env['RUNNER_TEMP']) / f'voice-{attempt}'
    receipt = directory / 'first'
    if args == ['preflight']:
        directory.mkdir(mode=0o700)
        ticket = secrets.token_hex(16)
        start = check('preflight', context, ticket)
        if not 0 <= monotonic() - start < REPLY_WINDOW:
            raise Hold('reply_expired')
        with receipt.open('x') as out:
            out.write(' '.join((*context, ticket, str(start))))
        return

    deploy = ['flyctl', 'deploy', '--image', f'registry.fly.io/con9sole-bartender:git-{candidate}',
              '--ha=false', '--update-only', '--only-machines', machine, '--strategy', 'rolling']
    if len(args) < 2 or args[0] != 'after-backup' or args[2:] != deploy:
        raise Hold('invalid_deploy')
    consume(env, context, args[1])
    try:
        os.execvp(deploy[0], deploy)
    except OSError:
        raise Hold('deploy_launch_failed') from None


def consume(env, context, snapshot):
    """Last step before either fixed mutation. No arbitrary command arguments."""
    if env['REQUEST'] != 'ordinary' or env.get('CANDIDATE') or identity(env) != context:
        raise Hold('invalid_mode')
    directory = Path(env['RUNNER_TEMP']) / f'voice-{context[3]}'
    receipt = directory / 'first'
    # Atomic across local processes. A failed or uncertain final request also burns
    # the attempt. The Bot independently consumes its in-memory pair before sampling.
    (directory / 'consumed').touch(exist_ok=False)
    *saved, ticket, stamp = receipt.read_text().split(' ')
    first = float(stamp)
    if tuple(saved) != context:
        raise Hold('receipt_mismatch')
    if not 0 <= monotonic() - first < PAIR_WINDOW:
        raise Hold('pair_expired')
    if not re.fullmatch('[0-9a-f]{64}', snapshot):
        raise Hold('invalid_snapshot')
    print(f'Waiting for private Admin voice confirmation: {context[0][:12]} {context[3]} '
          f'({MANUAL_WAIT}s). Missing result stops the release.', flush=True)
    check('manual', context, ticket)
    if not 0 <= monotonic() - first < PAIR_WINDOW:
        raise Hold('pair_expired')
    started = check('after-backup', context, ticket, snapshot)
    # Wake the log observer only. This marker is never read as release evidence.
    (directory / 'observe').touch(exist_ok=False)
    now = monotonic()
    if not 0 <= now - first < PAIR_WINDOW:
        raise Hold('pair_expired')
    if not 0 <= now - started < REPLY_WINDOW:
        raise Hold('reply_expired')


if __name__ == '__main__':
    try:
        run(os.environ, sys.argv[1:])
    except Hold as exc:
        sys.exit(f'Ordinary cutover stopped: {exc}')
    except FileExistsError:
        sys.exit('Ordinary cutover stopped: attempt_already_used')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit('Ordinary cutover stopped: local_evidence_invalid')
