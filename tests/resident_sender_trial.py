"""Check the installed Linux executable against a private, network-none fixture."""
import hashlib
import os
import socket
import subprocess
import zlib

from features.resident_package import ENDPOINT
from scripts.resident_release import sender_args


def require(condition):
    if not condition:
        raise AssertionError('unexpected local sender behavior')


def execute():
    uid = os.getuid()
    require(uid in (10001, 10002) and os.listdir('/sys/class/net') == ['lo'])
    image = 'a' * 40
    env = {'APP_COMMIT': image, 'RESIDENT_SEARCH': '1'}
    cmd = sender_args(b'status', image)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(ENDPOINT)
        server.listen()
        server.settimeout(2)

        def round_trip(args, reply, request):
            with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  stdin=subprocess.DEVNULL) as child:
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(2)
                    with conn.makefile('rb') as stream:
                        require(stream.read(4098) == request)
                    if reply:
                        conn.sendall(reply)
                out, err = child.communicate(timeout=5)
                require(not err)
                return child.returncode, out

        if uid == 10002:
            # A socket owned by another UID never receives the frame.
            require(round_trip(cmd, b'', b'') == (1, b''))
            print('NATIVE_PEER wrong_uid=refused bytes_sent=0')
            return

        packed = zlib.compress(b'status') + b'junk'
        trailing = cmd[:-2] + [packed.hex(), hashlib.sha256(image.encode() + b'\0' + packed).hexdigest()]
        invalid = [cmd[:-1] + ['0' * 64], cmd[:-2] + ['f', cmd[-1]], cmd[:-2] + ['ff' * 4129, cmd[-1]],
                   trailing, *(sender_args(w, image) for w in (b'', b'x' * 4097, b'x\ny', b'x\0y'))]
        for args, settings in ([(args, env) for args in invalid] +
                               [(cmd, env | {'APP_COMMIT': 'b' * 40}), (cmd, env | {'RESIDENT_SEARCH': '0'})]):
            result = subprocess.run(args, env=settings, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
            require(result.returncode == 1 and not result.stdout and not result.stderr)
        # Nothing invalid should have connected. An unexpected pending socket
        # would also fail the following exact request check.
        for reply in (b'', b'partial', b'one\ntwo\n', b'x' * 255 + b'\n'):
            require(round_trip(cmd, reply, b'status\n') == (1, b''))
        for wire in (b'status', b'z' * 4096):
            require(round_trip(sender_args(wire, image), b'ok\n', wire + b'\n')
                    == (0, b'ok\nguard-exited-zero\n'))
        print('NATIVE_SENDER invalid=10 bad_replies=4 valid=2')


if __name__ == '__main__':
    execute()
