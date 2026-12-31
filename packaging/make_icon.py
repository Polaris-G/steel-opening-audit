"""纯 Python 生成多尺寸桌面软件图标 packaging/app_icon.ico（PNG-in-ICO，零外部依赖）。"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _encode_rgba_png(size: int, pixels: bytearray) -> bytes:
    raw = bytearray()
    stride = size * 4
    for y in range(size):
        raw.append(0)
        raw.extend(pixels[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=9))
        + _png_chunk(b"IEND", b"")
    )


def _render_icon_rgba(size: int) -> bytearray:
    buf = bytearray(size * size * 4)
    radius_corner = size * 0.18

    def set_px(x: int, y: int, r: int, g: int, b: int, a: int = 255) -> None:
        if 0 <= x < size and 0 <= y < size:
            idx = (y * size + x) * 4
            buf[idx : idx + 4] = bytes((r, g, b, a))

    for y in range(size):
        for x in range(size):
            # Rounded square dark-navy badge
            dx = max(0.0, radius_corner - x, x - (size - 1 - radius_corner))
            dy = max(0.0, radius_corner - y, y - (size - 1 - radius_corner))
            if math.hypot(dx, dy) > radius_corner:
                continue
            # Subtle vertical gradient (#0f172a -> #1e3a8a)
            t = y / max(size - 1, 1)
            bg_r = int(15 + (30 - 15) * t)
            bg_g = int(23 + (58 - 23) * t)
            bg_b = int(42 + (138 - 42) * t)
            set_px(x, y, bg_r, bg_g, bg_b, 255)

            nx = x / size
            ny = y / size

            # Steel H-beam / plate silhouette in crisp silver-white
            top_flange = 0.22 <= ny <= 0.33 and 0.18 <= nx <= 0.82
            bot_flange = 0.67 <= ny <= 0.78 and 0.18 <= nx <= 0.82
            web_body = 0.33 <= ny <= 0.67 and 0.24 <= nx <= 0.76
            if top_flange or bot_flange:
                set_px(x, y, 226, 232, 240, 255)
            elif web_body:
                set_px(x, y, 148, 163, 184, 255)

            # Circular opening cutout + crimson inspection ring in center of web
            dist_c = math.hypot(nx - 0.50, ny - 0.50)
            if dist_c <= 0.105:
                set_px(x, y, 15, 23, 42, 255)
            elif 0.105 < dist_c <= 0.145:
                set_px(x, y, 239, 68, 68, 255)

            # Dashed red highlight frame around opening
            on_box_x = (0.31 <= nx <= 0.34 or 0.66 <= nx <= 0.69) and (0.33 <= ny <= 0.67)
            on_box_y = (0.33 <= ny <= 0.36 or 0.64 <= ny <= 0.67) and (0.31 <= nx <= 0.69)
            if on_box_x or on_box_y:
                set_px(x, y, 248, 113, 113, 255)

    return buf


def build_ico(out_path: Path) -> Path:
    sizes = (16, 32, 48, 64, 128, 256)
    png_blobs = [_encode_rgba_png(s, _render_icon_rgba(s)) for s in sizes]

    header = struct.pack("<HHH", 0, 1, len(sizes))
    entries = bytearray()
    offset = 6 + 16 * len(sizes)
    for s, blob in zip(sizes, png_blobs):
        w_byte = 0 if s >= 256 else s
        h_byte = 0 if s >= 256 else s
        entries.extend(struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(blob), offset))
        offset += len(blob)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(header + bytes(entries) + b"".join(png_blobs))
    return out_path


if __name__ == "__main__":
    target = Path(__file__).resolve().parent / "app_icon.ico"
    build_ico(target)
    print(f"ICON_GENERATED: {target} ({target.stat().st_size} bytes)")
