"""Words on screen as full-canvas transparent PNGs: heavy type, a dark stroke and a soft dark glow, so they
read over any footage. Sizes are set for a 1080-wide canvas and scale with the width."""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .timeline import Canvas, TextItem

WHITE = (255, 255, 255, 255)
YELLOW = (247, 200, 58, 255)
STROKE = (20, 16, 12, 255)
SIZE = {"title": 92, "label": 62}  # px on a 1080-wide canvas
CY = {"title": 0.708, "label": 0.70}  # default centre of the first line, as a share of the height
LINE_GAP = 1.08
MAX_WIDTH = 0.90


def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size, index=0)


def fit_size(item: TextItem, canvas: Canvas, font: Path) -> int:
    """The style's size, shrunk until the widest line is within MAX_WIDTH of the canvas."""
    size = round(SIZE[item.style] * canvas.width / 1080)
    limit = MAX_WIDTH * canvas.width
    while size > 8:
        f = _font(font, size)
        widest = max(f.getbbox(line, stroke_width=max(2, size // 22))[2] -
                     f.getbbox(line, stroke_width=max(2, size // 22))[0] for line in item.lines)
        if widest <= limit:
            return size
        size = int(size * min(0.97, limit / widest))
    return size


def render_png(item: TextItem, canvas: Canvas, font: Path, out: Path) -> Path:
    W, H = canvas.width, canvas.height
    size = fit_size(item, canvas, font)
    f = _font(font, size)
    cx = item.cx if item.cx is not None else W // 2
    cy = item.cy if item.cy is not None else round(CY[item.style] * H)
    txt = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(txt)
    gap = int(size * LINE_GAP)
    for i, line in enumerate(item.lines):
        d.text((cx, cy + i * gap), line, font=f, anchor="mm",
               fill=YELLOW if i == item.highlight_line else WHITE,
               stroke_width=max(2, size // 22), stroke_fill=STROKE)
    alpha = txt.getchannel("A")
    glow_a = alpha.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(size / 7))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    glow.putalpha(glow_a.point(lambda v: min(255, int(v * 0.85))))
    base = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    base.alpha_composite(glow)
    base.alpha_composite(txt)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    base.save(out)
    return out
