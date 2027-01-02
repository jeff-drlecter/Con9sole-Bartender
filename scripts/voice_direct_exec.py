"""Fixed Fly Machine exec adapter: opaque TLS frames only, no arguments or shell."""
import base64
import socket
import sys

ENDPOINT = '/run/con9sole-observer/attest.sock'
LIMIT = 32768


def unpack(frame, index):
    if not (0 < len(frame) <= LIMIT and frame.startswith(str(index).encode() + b':')):
        raise ValueError
    data = base64.b64decode(frame[2:], validate=True)
    if not data or base64.b64encode(data) != frame[2:]:
        raise ValueError
    return data


def exchange(frame):
    if frame[:2] not in (b'0:', b'1:', b'2:', b'3:'):
        raise ValueError
    index = int(frame[:1])
    unpack(frame, index)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(300 if index == 2 else 5)
        conn.connect(ENDPOINT)
        conn.sendall(frame)
        conn.shutdown(socket.SHUT_WR)
        result = bytearray()
        while len(result) <= LIMIT:
            part = conn.recv(LIMIT + 1 - len(result))
            if not part:
                unpack(result, index)
                return bytes(result)
            result.extend(part)
        raise ValueError


if __name__ == '__main__':
    try:
        if len(sys.argv) != 1:
            raise ValueError
        sys.stdout.buffer.write(exchange(sys.stdin.buffer.read(LIMIT + 1)))
    except Exception:
        sys.exit(1)
