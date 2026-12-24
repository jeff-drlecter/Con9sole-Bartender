"""Check the exact attachment formats used by the club, without a second image stack."""
from base64 import b64encode
from struct import unpack, unpack_from
from zlib import crc32, decompress

import resvg_py


def check_png(case, data, width, height):
    """Expect an 8-bit RGBA PNG without text, profiles or other metadata."""
    case.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
    offset = 8
    compressed = bytearray()
    while True:
        size, kind = unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        payload = data[offset+8:end]
        case.assertEqual(crc32(data[offset+4:end]), unpack_from(">I", data, end)[0])
        if offset == 8:
            case.assertEqual(kind, b"IHDR")
            case.assertEqual(unpack(">IIBBBBB", payload), (width, height, 8, 6, 0, 0, 0))
        elif kind == b"IEND":
            case.assertEqual(size, 0)
            case.assertEqual(end + 4, len(data))
            break
        else:
            case.assertEqual(kind, b"IDAT")
            compressed.extend(payload)
        offset = end + 4
    raw = decompress(compressed)
    stride = 1 + width * 4
    case.assertEqual(len(raw), stride * height)
    case.assertLessEqual(max(raw[::stride]), 4)
    return raw


def check_jpeg(case, data, width, height):
    # Only the reviewed baseline and progressive JPEG fixtures are in scope.
    case.assertEqual(data[:2], b"\xff\xd8")
    case.assertEqual(data[-2:], b"\xff\xd9")
    offset = 2
    while data[offset:offset+2] not in (b"\xff\xc0", b"\xff\xc2"):
        case.assertEqual(data[offset], 255)
        size, = unpack_from(">H", data, offset+2)
        case.assertGreaterEqual(size, 2)
        offset += size + 2
    case.assertEqual(unpack_from(">HH", data, offset+5), (height, width))

    # Decode the entire bundled file in CI. resvg can silently omit invalid
    # raster images, so require a non-empty, varied preview instead of a PNG header.
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
           'width="64" height="32"><image width="64" height="32" '
           f'xlink:href="data:image/jpeg;base64,{b64encode(data).decode("ascii")}"/></svg>')
    png = resvg_py.svg_to_bytes(svg_string=svg, skip_system_fonts=True)
    case.assertGreater(len(set(check_png(case, png, 64, 32))), 32)
