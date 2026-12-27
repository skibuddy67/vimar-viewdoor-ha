#!/usr/bin/env python3
"""Build the project icon set from the stock VIEW Door app icon (black on yellow).

The upstream launcher icon is a black glyph on a #FFD500 square. This script
recolours the glyph to white on Home Assistant blue (#18BCF2), crops the
generous launcher padding, rounds the corners, and traces the artwork so it is
also available as a vector.

Outputs:
  assets/icon.svg                            white artwork on HA blue, 1024 viewBox
  assets/icon.png                            1024x1024 (README, releases)
  assets/icon@2x.png                         512x512
  custom_components/vimar_door/brand/icon.png      256x256 (Home Assistant brand icon)
  custom_components/vimar_door/brand/icon@2x.png   512x512

Run from the repo root:
    python tools/make_icon.py [path/to/logo_foreground.png]
"""

from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
BRAND = ROOT / "custom_components" / "vimar_door" / "brand"

# Extracted from the VIEW Door APK (work/apktool-out, gitignored): the stock
# launcher foreground. Copy it to original.png to keep working outside work/.
DEFAULT_SOURCE = ROOT / "work" / "apktool-out" / "res" / "mipmap-xxxhdpi" / "logo_foreground.png"
FALLBACK_SOURCE = ROOT / "original.png"

BG = "#18BCF2"  # Home Assistant logo blue
FG = "#FFFFFF"
YELLOW_LUMA = 0.299 * 255 + 0.587 * 213 + 0.114 * 0  # luminance of #FFD500

MARGIN = 1.5  # cropped side = longest glyph side * MARGIN
SIZE = 1024  # SVG viewBox / master canvas
RADIUS = round(SIZE * 0.22)  # corner radius, as a fraction of the side
TRACE_SCALE = 8  # contour tracing resolution multiplier
RENDER_SCALE = 4  # supersampling for raster output


def load_source() -> Image.Image:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    for candidate in (src, DEFAULT_SOURCE, FALLBACK_SOURCE):
        if candidate and candidate.exists():
            return Image.open(candidate).convert("RGB")
    raise SystemExit(
        "stock launcher icon not found; pass it as an argument "
        f"(default: {DEFAULT_SOURCE.relative_to(ROOT)})"
    )


def glyph_alpha(img: Image.Image) -> Image.Image:
    """Ink coverage of the stock icon: 255 where black, 0 where yellow."""
    luma = img.convert("L")
    return luma.point(lambda v: round(255 * max(0.0, 1.0 - v / YELLOW_LUMA)))


def square_glyph(alpha: Image.Image) -> Image.Image:
    """Crop the glyph tight, pad it back to a square, keep it centred."""
    box = alpha.point(lambda v: 255 if v > 128 else 0).getbbox()
    assert box is not None, "empty glyph"
    x0, y0, x1, y1 = box
    side = round(max(x1 - x0, y1 - y0) * MARGIN)
    cx, cy = round((x0 + x1) / 2), round((y0 + y1) / 2)
    half = side // 2
    # PIL pads out-of-bounds crops with black, so this centres on a square.
    return alpha.crop((cx - half, cy - half, cx - half + side, cy - half + side))


def trace_polygons(mask: Image.Image, scale: float) -> list[np.ndarray]:
    """Vectorise the artwork into closed polygons, in SVG viewBox coordinates."""
    big = cv2.resize(
        np.asarray(mask), None, fx=TRACE_SCALE, fy=TRACE_SCALE, interpolation=cv2.INTER_CUBIC
    )
    binary = (big > 127.5).astype(np.uint8) * 255
    contours, _ = cv2.findContours(binary, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    polys: list[np.ndarray] = []
    for contour in contours:
        if cv2.contourArea(contour) < 12 * TRACE_SCALE**2:
            continue
        approx = cv2.approxPolyDP(contour, 1.2, True).reshape(-1, 2).astype(np.float64)
        if len(approx) >= 3:
            polys.append(approx * scale)
    return polys


def build_svg(polys: list[np.ndarray]) -> str:
    parts: list[str] = []
    for pts in polys:
        head = f"M{pts[0, 0]:.2f} {pts[0, 1]:.2f}"
        body = "L" + "L".join(f"{x:.2f} {y:.2f}" for x, y in pts[1:])
        parts.append(f"{head}{body}Z")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {SIZE} {SIZE}" '
        f'width="{SIZE}" height="{SIZE}">\n'
        f"  <title>Vimar VIEW Door</title>\n"
        f'  <rect width="{SIZE}" height="{SIZE}" rx="{RADIUS}" ry="{RADIUS}" '
        f'fill="{BG}"/>\n'
        f'  <path fill="{FG}" fill-rule="evenodd" d="{"".join(parts)}"/>\n'
        "</svg>\n"
    )


def artwork_mask(polys: list[np.ndarray], size: int) -> Image.Image:
    """Rasterise the polygons (even-odd fill) at size x size."""
    w = size * RENDER_SCALE
    k = w / SIZE
    canvas = np.zeros((w, w), np.uint8)
    for pts in polys:
        layer = np.zeros((w, w), np.uint8)
        cv2.fillPoly(
            layer, [np.round(pts * k).astype(np.int32)], 255, lineType=cv2.LINE_AA
        )
        canvas = cv2.bitwise_xor(canvas, layer)  # even-odd: islands punch holes
    return Image.fromarray(canvas, "L").resize((size, size), Image.LANCZOS)


def shape_mask(size: int) -> Image.Image:
    w = size * RENDER_SCALE
    layer = Image.new("L", (w, w), 0)
    ImageDraw.Draw(layer).rounded_rectangle(
        (0, 0, w - 1, w - 1), radius=RADIUS * w / SIZE, fill=255
    )
    return layer.resize((size, size), Image.LANCZOS)


def build_png(polys: list[np.ndarray], out: Path, size: int) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    ink = artwork_mask(polys, size)
    canvas = Image.composite(
        Image.new("RGB", (size, size), FG),
        Image.new("RGB", (size, size), BG),
        ink,
    ).convert("RGBA")
    canvas.putalpha(shape_mask(size))
    canvas.save(out, optimize=True)
    print(f"wrote {out.relative_to(ROOT)} ({size}x{size})")


def main() -> int:
    master = square_glyph(glyph_alpha(load_source()))
    polys = trace_polygons(master, scale=SIZE / (master.width * TRACE_SCALE))

    ASSETS.mkdir(exist_ok=True)
    svg = ASSETS / "icon.svg"
    svg.write_text(build_svg(polys), encoding="utf-8")
    print(f"wrote {svg.relative_to(ROOT)} ({len(polys)} polygons)")

    build_png(polys, ASSETS / "icon.png", 1024)
    build_png(polys, ASSETS / "icon@2x.png", 512)
    # Home Assistant picks these up for the integration card, device icon and
    # the "add integration" dialog.
    build_png(polys, BRAND / "icon.png", 256)
    build_png(polys, BRAND / "icon@2x.png", 512)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
