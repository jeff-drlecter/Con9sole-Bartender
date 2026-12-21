"""Extra stop condition for ordinary releases. Never replace manual checks."""
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
from time import monotonic

from core.voice_probe_ipc import PAIR_WINDOW, pair_request
from scripts.voice_compare import identity

REPLY_WINDOW = 5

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
elif phase != 'preflight':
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


def _reply(raw, expected, failure):
    # Prefixes localise a timeout but cannot grant clearance. Require the
    # complete frame, exact echo, one zero and successful SSH exit together.
    for marker, reason in ((b'persisted-stop', 'persisted_unavailable'),
                           (b'plans-changed', 'plans_changed'),
                           (b'persisted-busy', 'persisted_blocked')):
        if raw.replace(b'\r\n', b'\n').startswith(b'ready\n' + marker + b'\n'):
            raise Hold(reason)
    if failure:
        if not raw.startswith((b'ready\n', b'ready\r\n')):
            raise Hold(failure + '_before_ready')
        if b'\nprobe ' not in raw:
            raise Hold(failure + '_before_probe')
        if b'\n{"covered":false,"humans":null}' in raw:
            raise Hold('probe_unavailable')
        raise Hold(failure + '_after_probe_start')
    frame = re.fullmatch(rb'ready\r?\nprobe ([0-9]{1,4})\r?\n([^\r\n]+)\r?\nend ([0-9]{1,4})\r?\n', raw)
    if not frame:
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
    remote = shlex.join(['python', '-u', '-c', _REMOTE, source, snapshot, *fields])
    command = ['flyctl', 'ssh', 'console', '--app', 'con9sole-bartender',
               '--machine', context[2], '-C', remote]
    started = monotonic()
    try:
        try:
            result = subprocess.run(command, capture_output=True, timeout=REPLY_WINDOW)
            raw, failure = result.stdout, 'ssh_nonzero' if result.returncode else ''
        except subprocess.TimeoutExpired as exc:
            raw, failure = exc.stdout or b'', 'timeout'
        except OSError:
            raise Hold('ssh_launch_failed') from None
        persisted, probe = _reply(raw, expected, failure)
        elapsed = monotonic() - started
        if not 0 <= elapsed < REPLY_WINDOW:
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
    # Atomic across local processes. A failed or uncertain final request also burns
    # the attempt. The Bot independently consumes its in-memory pair before sampling.
    (directory / 'consumed').touch(exist_ok=False)
    *saved, ticket, stamp = receipt.read_text().split(' ')
    first = float(stamp)
    if tuple(saved) != context:
        raise Hold('receipt_mismatch')
    if not 0 <= monotonic() - first < PAIR_WINDOW:
        raise Hold('pair_expired')
    started = check('after-backup', context, ticket, args[1])
    # Wake the log observer only. This marker is never read as release evidence.
    (directory / 'observe').touch(exist_ok=False)
    now = monotonic()
    if not 0 <= now - first < PAIR_WINDOW:
        raise Hold('pair_expired')
    if not 0 <= now - started < REPLY_WINDOW:
        raise Hold('reply_expired')
    try:
        os.execvp(deploy[0], deploy)
    except OSError:
        raise Hold('deploy_launch_failed') from None


if __name__ == '__main__':
    try:
        run(os.environ, sys.argv[1:])
    except Hold as exc:
        sys.exit(f'Ordinary cutover stopped: {exc}')
    except FileExistsError:
        sys.exit('Ordinary cutover stopped: attempt_already_used')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit('Ordinary cutover stopped: local_evidence_invalid')
