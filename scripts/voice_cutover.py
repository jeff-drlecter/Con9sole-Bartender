"""Extra stop condition for ordinary releases. Never replace manual checks."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
from time import monotonic

from core.voice_probe_ipc import PAIR_WINDOW, pair_request
from scripts.voice_compare import identity

REPLY_WINDOW = 5


def check(phase, context, ticket):
    challenge = secrets.token_hex(16)
    fields = (phase, *context, ticket, challenge)
    expected = pair_request(*fields) + b' 0'
    remote = 'python -m core.voice_probe_ipc --pair ' + ' '.join(fields)
    command = ['flyctl', 'ssh', 'console', '--app', 'con9sole-bartender',
               '--machine', context[2], '-C', remote]
    started = monotonic()
    result = subprocess.run(command, capture_output=True, check=True, timeout=REPLY_WINDOW)
    # The read can succeed with people present. Require the exact fresh echo AND zero.
    if result.stdout not in (expected + b'\n', expected + b'\r\n'):
        raise ValueError
    return started


def run(env, args):
    if env['REQUEST'] != 'ordinary' or env.get('CANDIDATE'):
        raise ValueError
    context = identity(env)
    candidate, running, machine, attempt = context
    directory = Path(env['RUNNER_TEMP']) / f'voice-{attempt}'
    receipt = directory / 'first'
    if args == ['preflight']:
        directory.mkdir(mode=0o700)
        ticket = secrets.token_hex(16)
        start = check('preflight', context, ticket)
        if not 0 <= monotonic() - start < REPLY_WINDOW:
            raise ValueError
        with receipt.open('x') as out:
            out.write(' '.join((*context, ticket, str(start))))
        return

    deploy = ['flyctl', 'deploy', '--image', f'registry.fly.io/con9sole-bartender:git-{candidate}',
              '--ha=false', '--update-only', '--only-machines', machine, '--strategy', 'rolling']
    if args != ['after-backup', *deploy]:
        raise ValueError
    # Atomic across local processes. A failed or uncertain final request also burns
    # the attempt. The Bot independently consumes its in-memory pair before sampling.
    (directory / 'consumed').touch(exist_ok=False)
    *saved, ticket, stamp = receipt.read_text().split(' ')
    first = float(stamp)
    if tuple(saved) != context or not 0 <= monotonic() - first < PAIR_WINDOW:
        raise ValueError
    started = check('after-backup', context, ticket)
    now = monotonic()
    if not (0 <= now - started < REPLY_WINDOW and 0 <= now - first < PAIR_WINDOW):
        raise ValueError
    os.execvp(deploy[0], deploy)


if __name__ == '__main__':
    try:
        run(os.environ, sys.argv[1:])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit('Ordinary cutover stopped: live voice busy, unknown or invalid release evidence.')
