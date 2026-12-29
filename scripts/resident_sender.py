"""Installed CPython Machine Exec sender. No checkout, site or Bot imports."""
import _socket as socket
import posix
import struct
import sys
import zlib

# The pinned CPython image provides SHA-256 directly. Avoid loading the
# OpenSSL dispatcher and its providers into a second process just to hash
# one frame. Older local interpreters use the same algorithm via hashlib.
try:
    from _sha2 import sha256
except ImportError:
    from hashlib import sha256

ENDPOINT = '\0con9sole-resident-search-v1'


def check_owner(conn):
    _, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 10001:
        raise ValueError('wrong owner')


def deliver(image, packed_hex, digest):
    # This one-shot sender needs only the original exec environment.
    if (posix.environ.get(b'APP_COMMIT') != image.encode('ascii')
            or posix.environ.get(b'RESIDENT_SEARCH') != b'1'):
        raise ValueError('image unavailable')
    if len(packed_hex) > 8256:
        raise ValueError('oversize')
    packed = bytes.fromhex(packed_hex)
    if sha256(image.encode('ascii') + b'\0' + packed).hexdigest() != digest:
        raise ValueError('delivery mismatch')
    decoder = zlib.decompressobj()
    wire = decoder.decompress(packed, 4097)
    if not decoder.eof or decoder.unused_data or not 0 < len(wire) <= 4096 or b'\n' in wire:
        raise ValueError('invalid frame')

    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(4)
        conn.connect(ENDPOINT)
        check_owner(conn)
        conn.sendall(wire + b'\n')
        conn.shutdown(socket.SHUT_WR)
        reply = bytearray()
        while len(reply) < 256:
            part = conn.recv(256 - len(reply))
            if not part:
                if not reply.endswith(b'\n') or reply.count(b'\n') != 1:
                    raise ValueError('missing confirmation')
                return bytes(reply)
            reply.extend(part)
        raise ValueError('oversize reply')
    finally:
        conn.close()


if __name__ == '__main__':
    try:
        image, packed_hex, digest = sys.argv[1:]
        sys.stdout.buffer.write(deliver(image, packed_hex, digest))
    except (ValueError, OSError, zlib.error, struct.error):
        sys.exit(1)
