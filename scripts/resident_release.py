"""Protected ordinary release adapter for one feature at a time. Never accepts Python as a package."""
import os
import socket
import struct
import subprocess
import sys

from features.resident_package import ENDPOINT, MAX_BYTES, PATHS, encode, package, sha, unpack


def exchange(path, wire):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(4)
        conn.connect(path)
        if path == ENDPOINT:
            _, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 10001:
                raise ValueError('wrong owner')
        conn.sendall(wire + b'\n')
        conn.shutdown(socket.SHUT_WR)
        with conn.makefile('rb') as source:
            return source.read(256)


def local_delivery(path):
    obj = unpack(sys.stdin.buffer.read(MAX_BYTES + 1), envelope=True)
    expected = encode({'image': obj['image'], 'active': obj['target']}) + b'\n'
    if exchange(path, encode(obj)) != expected:
        raise ValueError('unconfirmed delivery')
    print(expected.decode().strip())


def git(*args):
    return subprocess.check_output(['git', *args], timeout=10, stderr=subprocess.DEVNULL)


def changed(old, new):
    git('merge-base', '--is-ancestor', old, new)
    return git('diff', '--no-renames', '--no-ext-diff', '--name-only', '-z', old, new, '--').split(b'\0')[:-1]


def committed_package(revision):
    def read(path):
        if not git('ls-tree', revision, '--', path).startswith(b'100644 blob '):
            raise ValueError('expected a regular feature file')
        if int(git('cat-file', '-s', revision + ':' + path)) > MAX_BYTES:
            raise ValueError('oversize')
        return git('show', revision + ':' + path)

    payload = package(read)
    from features.resident_search import validate_routes
    validate_routes(payload['aliases'])
    return payload


def plan(env):
    # Only protected main pushes qualify. Initial installation, maintenance and
    # emergency releases retain the existing image route.
    if env.get('RESIDENT_ENABLED', '') not in ('', '0', '1'):
        raise ValueError('invalid release setting')
    # Even an ordinary image can include a previously rejected feature file.
    # Require a bootable snapshot before selecting either path, including on
    # first installation when only the Bot-side switch might be enabled.
    checkout = sha(git('rev-parse', 'HEAD').decode().strip())
    payload = committed_package(checkout)
    if env.get('RESIDENT_ENABLED') != '1' or env['GITHUB_EVENT_NAME'] != 'push':
        return None
    if env['GITHUB_REF'] != 'refs/heads/main' or env['REQUEST'] != 'ordinary' or env.get('CANDIDATE'):
        raise ValueError('invalid release context')
    from scripts.voice_compare import identity
    target, image, _, _ = identity(env)
    before = sha(env['RESIDENT_BEFORE'])
    if checkout != target or before == target:
        raise ValueError('wrong checkout')
    paths = changed(before, target)
    allowed = {path.encode() for path in PATHS}
    if not allowed.intersection(paths):
        if any(path == b'releases' or path.startswith(b'releases/') for path in paths):
            raise ValueError('unknown release path')
        return None
    if (env.get('GITHUB_REF_PROTECTED') != 'true'
            or env.get('GITHUB_REPOSITORY') != 'jeff-drlecter/Con9sole-Bartender'):
        raise ValueError('protected main required for feature delivery')
    if len(paths) != 1 or set(changed(image, before)) - allowed:
        raise ValueError('mixed or incompatible release')

    if payload == committed_package(before):
        raise ValueError('unchanged feature')
    wire = encode(dict(payload, image=image, before=before, target=target))
    unpack(wire, envelope=True)
    return wire


# Use the same fixed Machine Exec envelope as the final idle gate. The receiver
# lives in the installed image. It never executes anything from the package.
REMOTE = """
import os, sys
from features.resident_package import ENDPOINT
from scripts.resident_release import exchange
source, expected = sys.argv[1:]
if os.environ.get('APP_COMMIT') != expected or os.environ.get('RESIDENT_SEARCH') != '1':
    sys.exit(1)
sys.stdout.buffer.write(exchange(ENDPOINT, source.encode('ascii')))
"""


def release(env, action, snapshot=None):
    from scripts import voice_cutover as gate
    wire = plan(env)
    if action == 'plan':
        print('feature' if wire else 'image')
        return
    if not wire or action not in ('apply', 'verify'):
        raise ValueError('not a feature-only release')
    context = gate.identity(env)
    target, image, machine, _ = context
    command = gate._command(machine, REMOTE, wire.decode() if action == 'apply' else 'status', image)
    expected = encode({'image': image, 'active': target}) + b'\n'
    if action == 'apply':
        gate.consume(env, context, snapshot)
    reply = subprocess.run(command, capture_output=True, timeout=gate.REPLY_WINDOW)
    if gate._unpack(reply) != expected:
        raise ValueError('feature revision not confirmed')
    print(f'Resident image={image} feature={target} operation={action}')


def main(args):
    if len(args) == 2 and args[0] == 'deliver':
        # Local fixture path only. Production uses the abstract Linux endpoint.
        local_delivery(args[1])
    elif args in (['plan'], ['verify']) or len(args) == 2 and args[0] == 'apply':
        release(os.environ, *args)
    else:
        raise ValueError('unknown action')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, RecursionError):
        sys.exit('Resident release stopped. Verify both revisions before any retry.')
