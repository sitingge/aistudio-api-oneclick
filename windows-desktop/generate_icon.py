#!/usr/bin/env python3
"""Deterministic pure-stdlib Windows .ico generator for AI Studio PG 反代.exe.

Generates windows-desktop/app.ico with 5 PNG-compressed RGBA frames:
16x16, 32x32, 48x48, 64x64, and 256x256.

Visual design:
- Rounded squircle badge with Electric Indigo (#4f46e5) -> Cyan-Blue (#0ea5e9)
  diagonal gradient and subtle top-left radial highlight sheen
- Crisp translucent inner glow ring
- Center white AI sparkle star framed by sleek gateway prism arcs
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import sys
import zlib

ICON_SIZES: tuple[int, ...] = (16, 32, 48, 64, 256)

# Electric Indigo (#4f46e5) -> Royal Blue (#3b82f6) -> Cyan-Blue (#0ea5e9)
INDIGO_RGB = (79.0, 70.0, 229.0)
MID_RGB = (56.0, 118.0, 244.0)
CYAN_RGB = (14.0, 165.0, 233.0)


def _clamp01(v: float) -> float:
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return v


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 == edge0:
        return 1.0 if x >= edge1 else 0.0
    t = _clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _squircle_sdf(nx: float, ny: float, half_extent: float, power: float = 4.2) -> float:
    """Approximate signed distance to a rounded superellipse centered at (0, 0).

    Negative inside, positive outside, in normalized [-1, 1] canvas coordinates.
    """
    ax = abs(nx) / half_extent
    ay = abs(ny) / half_extent
    if ax == 0.0 and ay == 0.0:
        return -half_extent
    val = (ax ** power + ay ** power) ** (1.0 / power)
    return (val - 1.0) * half_extent


def _sparkle_sdf(dx: float, dy: float, radius: float, pinch: float = 0.58) -> float:
    """Signed distance approximation to a crisp 4-point AI sparkle star."""
    if radius <= 0.0:
        return 1.0
    ax = abs(dx) / radius
    ay = abs(dy) / radius
    val = (ax ** pinch + ay ** pinch) ** (1.0 / pinch)
    return (val - 1.0) * radius


def _sample_icon_rgba(nx: float, ny: float, aa_width: float) -> tuple[float, float, float, float]:
    """Sample normalized canvas coordinate (nx, ny) in [-1, 1] x [-1, 1].

    Returns premultiplied-ready straight (r, g, b, a) in [0..255] / [0..1].
    """
    half_ext = 0.875
    d_badge = _squircle_sdf(nx, ny, half_ext, power=4.35)

    # Soft outer drop shadow (offset slightly downward)
    d_shadow = _squircle_sdf(nx, ny - 0.035, half_ext, power=4.35)
    shadow_alpha = (1.0 - _smoothstep(-0.02, 0.11 + aa_width, d_shadow)) * 0.24

    badge_alpha = 1.0 - _smoothstep(-aa_width, aa_width, d_badge)
    if badge_alpha <= 0.0005 and shadow_alpha <= 0.0005:
        return (0.0, 0.0, 0.0, 0.0)

    # Diagonal gradient parameter t in [0, 1] from top-left (-1, -1) to bottom-right (+1, +1)
    diag_t = _clamp01(((nx + ny) / (2.0 * half_ext) + 1.0) * 0.5)
    if diag_t < 0.5:
        k = diag_t * 2.0
        r = _lerp(INDIGO_RGB[0], MID_RGB[0], k)
        g = _lerp(INDIGO_RGB[1], MID_RGB[1], k)
        b = _lerp(INDIGO_RGB[2], MID_RGB[2], k)
    else:
        k = (diag_t - 0.5) * 2.0
        r = _lerp(MID_RGB[0], CYAN_RGB[0], k)
        g = _lerp(MID_RGB[1], CYAN_RGB[1], k)
        b = _lerp(MID_RGB[2], CYAN_RGB[2], k)

    # Top-left soft studio highlight sheen
    hl_dist = math.hypot(nx + 0.38, ny + 0.42)
    sheen = (1.0 - _smoothstep(0.0, 1.05, hl_dist)) * 0.20
    r = _lerp(r, 255.0, sheen)
    g = _lerp(g, 255.0, sheen)
    b = _lerp(b, 255.0, sheen * 0.85)

    # Deep bottom-right vignette for dimensional depth
    br_dist = math.hypot(nx - 0.48, ny - 0.52)
    depth = (1.0 - _smoothstep(0.0, 0.95, br_dist)) * 0.12
    r *= 1.0 - depth
    g *= 1.0 - depth * 0.65

    # Subtle inner glow ring near squircle perimeter
    ring_target = -0.055
    ring_half_thick = max(0.024, aa_width * 0.9)
    ring_dist = abs(d_badge - ring_target)
    ring_mask = (1.0 - _smoothstep(ring_half_thick * 0.35, ring_half_thick + aa_width, ring_dist))
    # Brighter along top-left rim, softer along bottom-right
    rim_bias = 0.65 + 0.35 * (1.0 - diag_t)
    ring_alpha = ring_mask * 0.28 * rim_bias
    r = _lerp(r, 255.0, ring_alpha)
    g = _lerp(g, 255.0, ring_alpha)
    b = _lerp(b, 255.0, ring_alpha)

    # Gateway orbital prism ring (broken dual-arc portal around the AI sparkle)
    polar_r = math.hypot(nx, ny)
    polar_ang = math.atan2(ny, nx)  # [-pi, pi]
    orbit_radius = 0.535
    orbit_thick = max(0.042, aa_width * 0.95)
    d_orbit = abs(polar_r - orbit_radius) - orbit_thick * 0.5

    # Create two sleek gateway portal arcs (left & right brackets) with smooth end-caps
    # Left arc centered at pi/-pi, right arc centered at 0; gaps near +/- pi/2
    gap_metric = abs(math.cos(polar_ang))  # 1 at left/right, 0 at top/bottom
    arc_gate = _smoothstep(0.30, 0.50, gap_metric)
    orbit_mask = (1.0 - _smoothstep(-aa_width, aa_width, d_orbit)) * arc_gate * 0.88

    # Primary center AI 4-point sparkle prism
    d_star = _sparkle_sdf(nx + 0.015, ny - 0.01, radius=0.415, pinch=0.57)
    # Soft bloom halo behind the center star
    star_halo = (1.0 - _smoothstep(0.0, 0.22, max(0.0, d_star))) * 0.22
    star_mask = 1.0 - _smoothstep(-aa_width, aa_width, d_star)

    # Secondary accent mini-sparkle at upper-right
    d_mini = _sparkle_sdf(nx - 0.31, ny + 0.31, radius=0.145, pinch=0.60)
    mini_mask = 1.0 - _smoothstep(-aa_width, aa_width, d_mini)

    # Combine white emblem layers
    r = _lerp(r, 224.0, star_halo)
    g = _lerp(g, 246.0, star_halo)
    b = _lerp(b, 255.0, star_halo)

    emblem_alpha = _clamp01(max(star_mask, mini_mask * 0.96, orbit_mask))
    if emblem_alpha > 0.0:
        # Slight icy-cyan tint on orbital arcs, pure crisp white on main stars
        emblem_r = _lerp(236.0, 255.0, max(star_mask, mini_mask))
        emblem_g = _lerp(249.0, 255.0, max(star_mask, mini_mask))
        emblem_b = 255.0
        r = _lerp(r, emblem_r, emblem_alpha)
        g = _lerp(g, emblem_g, emblem_alpha)
        b = _lerp(b, emblem_b, emblem_alpha)

    # Composite badge over outer drop shadow
    out_a = badge_alpha + shadow_alpha * (1.0 - badge_alpha)
    if out_a <= 0.0005:
        return (0.0, 0.0, 0.0, 0.0)

    # Shadow RGB is deep indigo-black (12, 16, 38)
    comp_r = (r * badge_alpha + 12.0 * shadow_alpha * (1.0 - badge_alpha)) / out_a
    comp_g = (g * badge_alpha + 16.0 * shadow_alpha * (1.0 - badge_alpha)) / out_a
    comp_b = (b * badge_alpha + 38.0 * shadow_alpha * (1.0 - badge_alpha)) / out_a
    return (comp_r, comp_g, comp_b, _clamp01(out_a))


def _render_png_frame(size: int) -> bytes:
    """Render an RGBA icon frame at `size x size` and encode as standard PNG."""
    # Use 2x2 supersampling on small/medium sizes for razor-sharp taskbar & tray edges,
    # and analytic SDF anti-aliasing on 256x256 for fast deterministic builds.
    grid = 2 if size <= 64 else 1
    aa_width = (1.45 / float(size)) * (1.0 if grid == 1 else 0.85)
    inv_size = 2.0 / float(size)
    sub_offsets = [((i + 0.5) / float(grid)) for i in range(grid)]
    samples_count = float(grid * grid)

    raw = bytearray()
    for y in range(size):
        raw.append(0)  # PNG filter type 0 (None)
        for x in range(size):
            if grid == 1:
                nx = (x + 0.5) * inv_size - 1.0
                ny = (y + 0.5) * inv_size - 1.0
                cr, cg, cb, ca = _sample_icon_rgba(nx, ny, aa_width)
            else:
                acc_r = 0.0
                acc_g = 0.0
                acc_b = 0.0
                acc_a = 0.0
                for sy in sub_offsets:
                    ny = (y + sy) * inv_size - 1.0
                    for sx in sub_offsets:
                        nx = (x + sx) * inv_size - 1.0
                        sr, sg, sb, sa = _sample_icon_rgba(nx, ny, aa_width)
                        acc_r += sr * sa
                        acc_g += sg * sa
                        acc_b += sb * sa
                        acc_a += sa
                ca = acc_a / samples_count
                if ca > 0.0005:
                    cr = acc_r / acc_a
                    cg = acc_g / acc_a
                    cb = acc_b / acc_a
                else:
                    cr = cg = cb = ca = 0.0

            ri = max(0, min(255, int(round(cr))))
            gi = max(0, min(255, int(round(cg))))
            bi = max(0, min(255, int(round(cb))))
            ai = max(0, min(255, int(round(ca * 255.0))))
            raw.extend((ri, gi, bi, ai))

    return _encode_png_rgba(size, size, bytes(raw))


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _encode_png_rgba(width: int, height: int, filtered_scanlines: bytes) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(filtered_scanlines, 9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def build_ico_bytes(sizes: tuple[int, ...] = ICON_SIZES) -> bytes:
    frames: list[tuple[int, bytes]] = [(sz, _render_png_frame(sz)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(frames))
    dir_entries = bytearray()
    payloads = bytearray()
    offset = 6 + 16 * len(frames)

    for sz, png_data in frames:
        w_byte = 0 if sz >= 256 else sz
        h_byte = 0 if sz >= 256 else sz
        dir_entries.extend(
            struct.pack(
                "<BBBBHHII",
                w_byte,
                h_byte,
                0,   # bColorCount
                0,   # bReserved
                1,   # wPlanes
                32,  # wBitCount (32-bit RGBA)
                len(png_data),
                offset,
            )
        )
        payloads.extend(png_data)
        offset += len(png_data)

    return header + bytes(dir_entries) + bytes(payloads)


def main() -> int:
    out_path = (
        Path(sys.argv[1]).resolve()
        if len(sys.argv) > 1
        else (Path(__file__).resolve().parent / "app.ico")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ico_bytes = build_ico_bytes(ICON_SIZES)
    out_path.write_bytes(ico_bytes)
    print(f"Generated {out_path} ({len(ico_bytes)} bytes, frames={list(ICON_SIZES)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
