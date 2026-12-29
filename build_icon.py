"""Generate a crisp multi-resolution Windows .ico (PNG-in-ICO) for PerfScope using stdlib only."""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path
from typing import List, Tuple


def _make_png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        raw.extend(rgba[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def _dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    c1 = vx * wx + vy * wy
    if c1 <= 0.0:
        return math.hypot(px - ax, py - ay)
    c2 = vx * vx + vy * vy
    if c2 <= c1:
        return math.hypot(px - bx, py - by)
    t = c1 / c2
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _blend(buf: bytearray, idx: int, r: float, g: float, b: float, a: float) -> None:
    a = max(0.0, min(1.0, a))
    if a <= 0.001:
        return
    dr, dg, db, da = buf[idx] / 255.0, buf[idx + 1] / 255.0, buf[idx + 2] / 255.0, buf[idx + 3] / 255.0
    out_a = a + da * (1.0 - a)
    if out_a <= 0.0001:
        return
    out_r = (r * a + dr * da * (1.0 - a)) / out_a
    out_g = (g * a + dg * da * (1.0 - a)) / out_a
    out_b = (b * a + db * da * (1.0 - a)) / out_a
    buf[idx] = int(round(max(0.0, min(1.0, out_r)) * 255))
    buf[idx + 1] = int(round(max(0.0, min(1.0, out_g)) * 255))
    buf[idx + 2] = int(round(max(0.0, min(1.0, out_b)) * 255))
    buf[idx + 3] = int(round(max(0.0, min(1.0, out_a)) * 255))


def render_icon_rgba(size: int) -> bytearray:
    buf = bytearray(size * size * 4)
    rad = size * 0.22
    pad = size * 0.04
    half = size * 0.5
    inner_half = half - pad - rad

    # Normalized FPS waveform polyline points
    pts: List[Tuple[float, float]] = [
        (0.14, 0.58),
        (0.30, 0.58),
        (0.39, 0.29),
        (0.51, 0.72),
        (0.63, 0.36),
        (0.73, 0.52),
        (0.86, 0.52),
    ]
    scaled = [(x * size, y * size) for x, y in pts]
    stroke = max(1.3, size * 0.068)
    glow_w = stroke * 2.5

    for y in range(size):
        py = y + 0.5
        for x in range(size):
            px = x + 0.5
            idx = (y * size + x) * 4

            # Rounded rectangle SDF
            qx = abs(px - half) - inner_half
            qy = abs(py - half) - inner_half
            sdf = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - rad
            aa = max(0.0, min(1.0, 0.5 - sdf))
            if aa <= 0.0:
                continue

            # Dark navy -> slate gradient background
            t = (px * 0.35 + py * 0.65) / size
            bg_r = (11 + 12 * t) / 255.0
            bg_g = (17 + 18 * t) / 255.0
            bg_b = (32 + 28 * t) / 255.0
            _blend(buf, idx, bg_r, bg_g, bg_b, aa)

            # Subtle inner border ring
            ring = max(0.0, 1.0 - abs(sdf + size * 0.025) / max(1.0, size * 0.022))
            if ring > 0.0:
                _blend(buf, idx, 0.22, 0.74, 0.97, ring * 0.42 * aa)

            # Subtle grid line across middle
            if abs(py - size * 0.58) < max(0.7, size * 0.012):
                _blend(buf, idx, 0.38, 0.50, 0.68, 0.22 * aa)

            # Waveform stroke + cyan/emerald glow
            min_d = 1e9
            for a_pt, b_pt in zip(scaled, scaled[1:]):
                d = _dist_seg(px, py, a_pt[0], a_pt[1], b_pt[0], b_pt[1])
                if d < min_d:
                    min_d = d

            # Color gradient along x (cyan #22d3ee -> emerald #34d399)
            g_t = max(0.0, min(1.0, (px / size - 0.14) / 0.72))
            lr = (0x22 + (0x34 - 0x22) * g_t) / 255.0
            lg = (0xD3 + (0xD3 - 0xD3) * g_t) / 255.0
            lb = (0xEE + (0x99 - 0xEE) * g_t) / 255.0

            if min_d < glow_w:
                glow = ((1.0 - min_d / glow_w) ** 2) * 0.45 * aa
                _blend(buf, idx, lr, lg, lb, glow)
            if min_d < stroke * 0.65:
                core = max(0.0, min(1.0, (stroke * 0.65 - min_d) / max(0.9, size * 0.015))) * aa
                _blend(buf, idx, lr, lg, lb, core)

            # Peak highlight dot at last point
            dot_d = math.hypot(px - scaled[-1][0], py - scaled[-1][1])
            dot_r = max(1.6, size * 0.055)
            if dot_d < dot_r * 1.4:
                da = max(0.0, min(1.0, (dot_r - dot_d) / max(0.8, size * 0.016))) * aa
                _blend(buf, idx, 1.0, 1.0, 1.0, da * 0.95)

    return buf


def build_ico(out_path: Path, sizes: Tuple[int, ...] = (16, 32, 48, 64, 128, 256)) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pngs: List[Tuple[int, bytes]] = []
    for s in sizes:
        rgba = render_icon_rgba(s)
        pngs.append((s, _make_png(s, s, rgba)))

    header = struct.pack("<HHH", 0, 1, len(pngs))
    dir_entries = bytearray()
    offset = 6 + 16 * len(pngs)
    blobs = bytearray()
    for s, blob in pngs:
        w_byte = 0 if s >= 256 else s
        h_byte = 0 if s >= 256 else s
        dir_entries.extend(struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(blob), offset))
        blobs.extend(blob)
        offset += len(blob)

    out_path.write_bytes(header + bytes(dir_entries) + bytes(blobs))
    return out_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    ico = build_ico(root / "assets" / "perfscope.ico")
    print(f"Generated icon: {ico} ({ico.stat().st_size} bytes)")
