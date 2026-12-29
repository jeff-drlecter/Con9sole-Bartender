"""Workstation reference for the Linux sender wire format. Never shipped."""
import _socket as socket
import posix
import struct
import zlib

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
    if not decoder.eof or decoder.unused_data or not 0 < len(wire) <= 4096 or b'\n' in wire or b'\0' in wire:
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
