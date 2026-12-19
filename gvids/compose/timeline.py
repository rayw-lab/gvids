"""What a finished film is made of: clips, words on screen, narration, music, an optional host, and the
loudness targets. A timeline is plain JSON so a person (or an agent) can read and edit it."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Literal

from .. import errors


@dataclass(frozen=True)
class Canvas:
    width: int = 1080
    height: int = 1920
    fps: int = 24


@dataclass(frozen=True)
class VideoPart:
    file: Path
    in_s: float
    out_s: float


@dataclass(frozen=True)
class TextItem:
    lines: list[str]
    start: float
    end: float
    style: Literal["title", "label"] = "label"
    cx: int | None = None  # centre x in canvas pixels; default: middle
    cy: int | None = None  # centre y of the FIRST line; default by style
    highlight_line: int | None = None  # this line (0-based) is drawn yellow


@dataclass(frozen=True)
class VoiceItem:
    file: Path
    start: float


@dataclass(frozen=True)
class MusicSpec:
    file: Path
    gain_lufs: float = -26.0
    fit: Literal["stretch", "loop", "trim"] = "stretch"
    duck: bool = False
    fade_out_s: float = 0.6


@dataclass(frozen=True)
class FxItem:
    """A sound effect: its leading silence is cut, then SECONDS of it play from START at a fixed GAIN_DB."""
    file: Path
    start: float
    seconds: float
    gain_db: float = 0.0
    credit: str = ""  # the attribution line written to <film>.CREDITS.md


@dataclass(frozen=True)
class HostSpec:
    file: Path
    start: float
    end: float
    corner: Literal["tl", "tr", "bl", "br"] = "br"
    width_pct: float = 24
    margin_pct: float = 4


@dataclass(frozen=True)
class Timeline:
    canvas: Canvas
    video: list[VideoPart]
    texts: list[TextItem] = field(default_factory=list)
    voices: list[VoiceItem] = field(default_factory=list)
    music: MusicSpec | None = None
    host: HostSpec | None = None
    video_audio_lufs: float | None = -30.0  # None drops the clips' own sound
    voice_lufs: float = -16.0
    master_lufs: float = -15.0
    hold_end_s: float = 0.0
    font: str | None = None  # a .ttf/.otf/.ttc that covers the text; default: fonts.find_font()
    fx: list[FxItem] = field(default_factory=list)  # sound effects; written to the JSON only when there are some

    @property
    def duration(self) -> float:
        return round(sum(p.out_s - p.in_s for p in self.video) + self.hold_end_s, 3)


_ENUMS = {("TextItem", "style"): ("title", "label"), ("MusicSpec", "fit"): ("stretch", "loop", "trim"),
          ("HostSpec", "corner"): ("tl", "tr", "bl", "br")}


def _build(cls, data, where: str, base: Path):
    if not isinstance(data, dict):
        raise errors.usage(f"{where}: expected an object")
    names = {f.name for f in fields(cls)}
    unknown = sorted(set(data) - names)
    if unknown:
        raise errors.usage(f"{where}: unknown field(s) {', '.join(unknown)} (known: {', '.join(sorted(names))})")
    kw = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        v = data[f.name]
        if f.name == "file":
            if not isinstance(v, str) or not v:
                raise errors.usage(f"{where}.file: expected a path")
            p = Path(v).expanduser()
            v = p if p.is_absolute() else (base / p)
        allowed = _ENUMS.get((cls.__name__, f.name))
        if allowed and v not in allowed:
            raise errors.usage(f"{where}.{f.name}: must be one of {' | '.join(allowed)}")
        kw[f.name] = v
    try:
        return cls(**kw)
    except TypeError as e:
        raise errors.usage(f"{where}: {e}") from e


def from_dict(d: dict, base: Path) -> Timeline:
    if not isinstance(d, dict):
        raise errors.usage("timeline: expected a JSON object")
    known = {f.name for f in fields(Timeline)}
    unknown = sorted(set(d) - known)
    if unknown:
        raise errors.usage(f"timeline: unknown field(s) {', '.join(unknown)} (known: {', '.join(sorted(known))})")
    if not d.get("video"):
        raise errors.usage("timeline.video: at least one clip is needed")
    kw = dict(d)
    kw["canvas"] = _build(Canvas, d.get("canvas", {}), "canvas", base)
    kw["video"] = [_build(VideoPart, v, f"video[{i}]", base) for i, v in enumerate(d["video"])]
    kw["texts"] = [_build(TextItem, v, f"texts[{i}]", base) for i, v in enumerate(d.get("texts") or [])]
    kw["voices"] = [_build(VoiceItem, v, f"voices[{i}]", base) for i, v in enumerate(d.get("voices") or [])]
    kw["music"] = _build(MusicSpec, d["music"], "music", base) if d.get("music") else None
    kw["host"] = _build(HostSpec, d["host"], "host", base) if d.get("host") else None
    kw["fx"] = [_build(FxItem, v, f"fx[{i}]", base) for i, v in enumerate(d.get("fx") or [])]
    tl = Timeline(**kw)
    check(tl)
    return tl


def check(tl: Timeline) -> None:
    for i, p in enumerate(tl.video):
        if not p.out_s > p.in_s >= 0:
            raise errors.usage(f"video[{i}]: need 0 <= in_s < out_s (got {p.in_s}..{p.out_s})")
    for i, t in enumerate(tl.texts):
        if not t.lines or not t.end > t.start >= 0:
            raise errors.usage(f"texts[{i}]: need lines and 0 <= start < end")
        if t.highlight_line is not None and not 0 <= t.highlight_line < len(t.lines):
            raise errors.usage(f"texts[{i}].highlight_line: out of range")
    if tl.host and not tl.host.end > tl.host.start >= 0:
        raise errors.usage("host: need 0 <= start < end")
    if tl.hold_end_s < 0:
        raise errors.usage("hold_end_s: must be >= 0")
    for i, x in enumerate(tl.fx):
        if not (x.start >= 0 and x.seconds > 0):
            raise errors.usage(f"fx[{i}]: need start >= 0 and seconds > 0")
    files = [p.file for p in tl.video] + [v.file for v in tl.voices] + \
        ([tl.music.file] if tl.music else []) + ([tl.host.file] if tl.host else [])
    missing = [str(f) for f in files if not Path(f).is_file()]
    if missing:
        raise errors.usage(f"file(s) not found: {', '.join(missing[:5])}")


def load(path: Path) -> Timeline:
    path = Path(path)
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise errors.usage(f"cannot read timeline {path.name}: {e}") from e
    return from_dict(d, path.resolve().parent)


def to_dict(tl: Timeline) -> dict:
    def conv(x):
        if isinstance(x, Path):
            return str(x)
        if isinstance(x, dict):
            return {k: conv(v) for k, v in x.items()}
        if isinstance(x, list):
            return [conv(v) for v in x]
        return x
    d = conv(asdict(tl))
    if not d["fx"]:  # a timeline without sound effects reads exactly as before
        del d["fx"]
    return d
