"""What to look at before compose: a frame a second, the seams up close, and how long each narration line runs.

`seams.json` holds the numbers behind seams.jpg: for each seam, the mean absolute difference between
neighbouring frames, in grey at a quarter of the clip's size (0..255). On the oil-rig test film a smooth
seam read 5-8 while the camera crept and 22-26 while it dived; two frames a second apart read 31-41. A seam
that shows reads like a hard cut: above 40."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .. import errors
from ..compose import render
from . import chain
from .spec import FilmSpec

SPIKE = 40.0
FIRST_AT_S = 0.3
GAP_S = 0.25
SEAM_FRAMES = 3


def _frame(file: Path, t: float, width: int) -> Image.Image:
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(t, 0):.3f}", "-i", str(file), "-frames:v", "1",
                        "-vf", f"scale={width}:-2", "-f", "image2pipe", "-c:v", "png", "-"],
                       capture_output=True, timeout=60)
    if r.returncode or not r.stdout:
        raise errors.GvidsError("compose.ffmpeg", f"could not read a frame of {file.name} at {t:.2f} s",
                                exit_code=1, next_action="check the clip with ffprobe")
    from io import BytesIO
    return Image.open(BytesIO(r.stdout)).convert("RGB")


def _frames(file: Path, start: float, count: int, fps: float, width: int) -> list[Image.Image]:
    """`count` consecutive frames from `start`, decoded in one pass."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(start, 0):.3f}", "-i", str(file),
                        "-frames:v", str(count), "-vf", f"scale={width}:-2", "-f", "rawvideo", "-pix_fmt", "rgb24",
                        "-"], capture_output=True, timeout=60)
    if r.returncode:
        raise errors.GvidsError("compose.ffmpeg", f"could not read frames of {file.name}", exit_code=1)
    w = width
    probe = render.probe(file)
    h = int(round(probe["height"] * width / probe["width"] / 2) * 2)
    size = w * h * 3
    return [Image.frombytes("RGB", (w, h), r.stdout[i:i + size]) for i in range(0, len(r.stdout) - size + 1, size)]


def _font(size: int):
    for f in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/PingFang.ttc"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _grid(tiles: list[tuple[Image.Image, str]], cols: int) -> Image.Image:
    w, h = tiles[0][0].size
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w, rows * h), (16, 16, 16))
    d = ImageDraw.Draw(sheet)
    f = _font(max(12, w // 9))
    for i, (im, label) in enumerate(tiles):
        x, y = (i % cols) * w, (i // cols) * h
        sheet.paste(im, (x, y))
        d.text((x + 6, y + 4), label, fill=(255, 230, 0), font=f, stroke_width=2, stroke_fill=(0, 0, 0))
    return sheet


def _diff(a: Image.Image, b: Image.Image) -> float:
    pa, pb = a.convert("L").tobytes(), b.convert("L").resize(a.size).tobytes()
    return sum(abs(x - y) for x, y in zip(pa, pb)) / len(pa)


def narration_plan(files: list[Path], lines: list[str], film_s: float, warnings: list[str]) -> dict:
    items, at = [], FIRST_AT_S
    for i, (f, line) in enumerate(zip(files, lines)):
        d = render.probe(f)["duration"]
        items.append({"line": i + 1, "text": line, "file": str(f), "duration": round(d, 3), "at": round(at, 2)})
        at += d + GAP_S
    warn = list(warnings)
    end = at - GAP_S
    if end > film_s:
        warn.append(f"the narration runs to {end:.2f} s, past the film's {film_s:.2f} s: trim lines or tighten gaps")
    return {"suggested_at": [x["at"] for x in items], "lines": items, "ends_at": round(end, 2), "warnings": warn}


def sheet(spec: FilmSpec, lock: dict, out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(spec.segments)
    parts = chain.parts(lock, n)
    last = Path(lock[f"seg{n}"]["file"])
    info = render.probe(last)
    film_s = parts[-1].out_s
    fps = info.get("fps") or 24
    w = 216 if spec.orientation == "portrait" else 320
    quarter = max(2, (info.get("width") or spec.size[0]) // 4 // 2 * 2)  # the scale the seam numbers are read at

    # one frame a second, from the parts the film will actually use
    tiles = []
    t = 0.0
    while t < film_s:
        p = next(p for p in parts if p.in_s <= t < p.out_s or p is parts[-1])
        tiles.append((_frame(p.file, t, w), f"{t:.0f}s"))
        t += 1.0
    seconds = out_dir / "seconds.jpg"
    _grid(tiles, 10 if spec.orientation == "portrait" else 6).save(seconds, quality=88)

    # each seam T(k) as the film will show it: the last frames of segK's part, then the first of seg(K+1)'s
    seam_tiles, seam_rows = [], []
    for k, p in enumerate(parts[:-1], 1):
        ts = p.out_s
        nxt = parts[k]
        frames = (_frames(p.file, ts - SEAM_FRAMES / fps, SEAM_FRAMES, fps, quarter)[-SEAM_FRAMES:]
                  + _frames(nxt.file, ts, SEAM_FRAMES, fps, quarter)[:SEAM_FRAMES])
        diffs = [round(_diff(a, b), 2) for a, b in zip(frames, frames[1:])]
        for i, im in enumerate(frames):
            seam_tiles.append((im.resize((w, w * im.height // im.width)), f"T{k} {i - SEAM_FRAMES:+d}f"))
        seam_rows.append({"seam": k, "at": ts, "diffs": diffs, "max": max(diffs) if diffs else 0,
                          "spike": bool(diffs) and max(diffs) > SPIKE})
    res = {"ok": True, "seconds": str(seconds), "film_seconds": round(film_s, 3)}
    if seam_tiles:
        seams = out_dir / "seams.jpg"
        _grid(seam_tiles, 2 * SEAM_FRAMES).save(seams, quality=88)
        res["seams"] = str(seams)
    seams_json = out_dir / "seams.json"
    seams_json.write_text(json.dumps({"spike_above": SPIKE, "seams": seam_rows}, indent=1) + "\n")
    res["seams_json"] = str(seams_json)
    res["seam_spikes"] = [r["seam"] for r in seam_rows if r["spike"]]

    if spec.narration and (rec := lock.get("narration_parts")):
        nar = narration_plan([Path(f) for f in rec["files"]], spec.narration.lines, film_s + spec.hold_end_s,
                             rec.get("warnings", []))
        nj = out_dir / "narration.json"
        nj.write_text(json.dumps(nar, ensure_ascii=False, indent=1) + "\n")
        res["narration"] = str(nj)
        res["suggested_at"] = nar["suggested_at"]
        if nar["warnings"]:
            res["warnings"] = nar["warnings"]
    return res
