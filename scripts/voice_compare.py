"""Collect one aggregate observation. This process has no cutover authority."""
import os
import re
import subprocess
import sys
import time


def identity(env):
    image = re.fullmatch(r'registry\.fly\.io/con9sole-bartender:git-([0-9a-f]{40})(?:@sha256:[0-9a-f]{64})?',
                         env['IMAGE'])
    candidate = env.get('CANDIDATE') or env['GITHUB_SHA']
    machine = env['MACHINE']
    run, attempt = env['GITHUB_RUN_ID'], env['GITHUB_RUN_ATTEMPT']
    if not (image and image[1] != '0' * 40 and re.fullmatch('[0-9a-f]{1,32}', machine)
            and re.fullmatch('[0-9a-f]{40}', candidate) and candidate != '0' * 40
            and re.fullmatch('[1-9][0-9]{0,18}', run) and re.fullmatch('[1-9][0-9]{0,8}', attempt)):
        raise ValueError
    return candidate, image[1], machine, f'{run}.{attempt}'


def command(env):
    candidate, running, machine, attempt = identity(env)
    phase = 'premerge' if env.get('CANDIDATE') else 'compare'
    remote = (f'python -m core.voice_probe_ipc --phase {phase} --candidate {candidate} '
              f'--running {running} --machine {machine} --attempt {attempt}')
    return ['flyctl', 'ssh', 'console', '--app', 'con9sole-bartender', '--machine', machine, '-C', remote]


def main():
    try:
        args = command(os.environ)
        if os.environ.get('VOICE_COMPARE_TIMING') == 'true':
            if os.environ.get('CANDIDATE'):
                raise ValueError
            if __package__:
                from .voice_compare_timing import measure
            else:
                from voice_compare_timing import measure
            return measure(args, identity(os.environ))
        start = time.monotonic()
        result = subprocess.run(args, capture_output=True, check=True, timeout=15)
        # Never relay SSH output, exceptions or a partial/repeated response.
        match = re.fullmatch(rb'\{"covered":true,"humans":(0|[1-9][0-9]{0,18})\}\r?\n?', result.stdout)
        if match and 0 <= time.monotonic() - start < 15:
            count = int(match[1])
            print(f'Voice comparison (Beta) covered=true humans={count} manual_required=true')
            return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    print('Voice comparison (Beta) covered=false humans=unknown manual_required=true')
    return 1


if __name__ == '__main__':
    sys.exit(main())
