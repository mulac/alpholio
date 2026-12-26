"""Static PWA assets: manifest, SVG icon, and favicon."""

import json
import struct
import zlib

THEME = "#1d4e89"
BACKGROUND = "#f4f1ea"
INK = "#f4f1ea"

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="Alpholio">
  <rect width="64" height="64" rx="14" fill="#1d4e89"/>
  <path d="M14 44c8-1 12-8 16-16 3 6 6 10 10 12 4-8 8-14 12-18" fill="none" stroke="#f4f1ea" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="50" cy="20" r="3.2" fill="#e0b15a"/>
</svg>
"""

MANIFEST = dict(
    name="Alpholio",
    short_name="Alpholio",
    description="Cash-flow ledger, ISA allowance and strategy backtests.",
    start_url="/",
    scope="/",
    display="standalone",
    background_color=BACKGROUND,
    theme_color=THEME,
    lang="en-GB",
    icons=[
        dict(src="/icon.svg", sizes="any", type="image/svg+xml", purpose="any"),
        dict(src="/favicon.ico", sizes="32x32", type="image/x-icon"),
        dict(src="/icon-192.png", sizes="192x192", type="image/png"),
        dict(src="/icon-512.png", sizes="512x512", type="image/png"),
    ],
)


def manifest_bytes():
    return json.dumps(MANIFEST, indent=2).encode()


def _chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def png_icon(size):
    """Solid brand mark with a simple rising stroke, encoded as RGBA PNG."""
    rows = []
    radius = size * 0.22
    for y in range(size):
        row = bytearray()
        for x in range(size):
            dx = min(x, size - 1 - x)
            dy = min(y, size - 1 - y)
            outside = dx < radius and dy < radius and (radius - dx) ** 2 + (radius - dy) ** 2 > radius ** 2
            if outside:
                row.extend((0, 0, 0, 0))
                continue
            # Rising polyline in brand cream.
            t = x / max(size - 1, 1)
            ridge = 0.68 - 0.38 * t + 0.08 * ((x * 7 + y) % 5 == 0)
            band = abs((y / max(size - 1, 1)) - ridge) < 0.045
            if band and 0.16 < t < 0.86:
                row.extend((244, 241, 234, 255))
            elif (x - size * 0.78) ** 2 + (y - size * 0.30) ** 2 < (size * 0.045) ** 2:
                row.extend((224, 177, 90, 255))
            else:
                row.extend((29, 78, 137, 255))
        rows.append(bytes(row))
    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b""))


def ico_from_png(png, size=32):
    # PNG-in-ICO keeps the file small and valid for modern browsers.
    header = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", size if size < 256 else 0, size if size < 256 else 0,
                        0, 0, 1, 32, len(png), 22)
    return header + entry + png


FAVICON_PNG = png_icon(32)
FAVICON_ICO = ico_from_png(FAVICON_PNG, 32)
ICON_192 = png_icon(192)
ICON_512 = png_icon(512)
