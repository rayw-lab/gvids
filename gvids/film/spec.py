"""film.yaml v1: one file says the whole film. Only `version`, `canvas` and `segments` are required; with
just those it is a plain extend chain."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import errors, wire

RESOLUTIONS = {"720p": (720, 1280), "1080p": (1080, 1920)}  # (short side, long side)


@dataclass(frozen=True)
class KeyImage:
    prompt: str | None = None
    file: Path | None = None  # the person's own image: no image is generated
    source: str = "vids"  # v2: "gflow" makes it in Google Flow (nano3, 0 credits) instead of from the Vids quota
    refs: tuple[Path, ...] = ()  # gflow only: one or two local images it starts from
    profile: str | None = None  # gflow only: the Flow account to use (else the gflow side chooses)


@dataclass(frozen=True)
class Segment:
    prompt: str
    seconds: int


@dataclass(frozen=True)
class Narration:
    lines: list[str]
    voice: str = wire.VOICE_DEFAULT
    mode: str = "joined"  # joined: one request, split at the pauses · per_line: one request per line
    at: list[float] | None = None


@dataclass(frozen=True)
class Music:
    prompt: str
    kind: str = "clip"  # clip (30 s, clips quota) | song (songs quota)
    fit: str = "stretch"
    duck: bool = False


@dataclass(frozen=True)
class Title:
    lines: list[str]
    start: float = 0.0
    end: float = 2.6
    highlight_line: int | None = None  # 1-based, as people count lines
    cx: int | None = None
    cy: int | None = None


@dataclass(frozen=True)
class Label:
    text: str
    start: float
    end: float
    cx: int | None = None
    cy: int | None = None


@dataclass(frozen=True)
class Text:
    font: str | None = None
    title: Title | None = None
    labels: list[Label] = field(default_factory=list)


@dataclass(frozen=True)
class Mix:
    video_audio_lufs: float | None = -30.0
    music_lufs: float = -26.0
    voice_lufs: float = -16.0
    master_lufs: float = -15.0
    fx_lufs: float = -30.0  # v2: where each sound effect sits before its own gain_db


@dataclass(frozen=True)
class Sfx:
    query: str  # what to search Openverse for (CC0 and CC BY sounds)
    at: float  # start time in the film, seconds
    seconds: float = 2.0
    gain_db: float = 0.0


@dataclass(frozen=True)
class FilmSpec:
    path: Path
    segments: list[Segment]
    title: str = ""
    orientation: str = "portrait"
    resolution: str = "1080p"
    key_image: KeyImage | None = None
    hold_end_s: float = 0.0
    narration: Narration | None = None
    music: Music | None = None
    text: Text = field(default_factory=Text)
    mix: Mix = field(default_factory=Mix)
    sfx: list[Sfx] = field(default_factory=list)

    @property
    def base(self) -> Path:
        return self.path.parent

    @property
    def size(self) -> tuple[int, int]:
        short, long = RESOLUTIONS[self.resolution]
        return (short, long) if self.orientation == "portrait" else (long, short)

    @property
    def aspect(self) -> str:
        return "9:16" if self.orientation == "portrait" else "16:9"

    @property
    def out_dir(self) -> Path:
        return self.base / f"{self.path.stem}.out"

    @property
    def lock_path(self) -> Path:
        return self.base / f"{self.path.stem}.lock.json"


def _obj(d, where: str, known: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(d, dict):
        raise errors.usage(f"{where}: expected a mapping")
    unknown = sorted(set(d) - known)
    if unknown:
        raise errors.usage(f"{where}: unknown field(s) {', '.join(unknown)} (known: {', '.join(sorted(known))})")
    missing = sorted(k for k in required if d.get(k) in (None, "", []))
    if missing:
        raise errors.usage(f"{where}: missing {', '.join(missing)}")
    return d


def _num(v, where: str, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise errors.usage(f"{where}: expected a number")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise errors.usage(f"{where}: must be {lo}..{hi}")
    return float(v)


def _choice(v, where: str, allowed: tuple) -> str:
    if v not in allowed:
        raise errors.usage(f"{where}: must be one of {' | '.join(allowed)}")
    return v


def _opt_int(v, where):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise errors.usage(f"{where}: expected a whole number of pixels")
    return v



def _list(v, where: str) -> list:
    if not isinstance(v, list):
        raise errors.usage(f"{where}: must be a list (one item per line, each starting with -)")
    return v


def _span(start: float, end: float, where: str) -> None:
    if end <= start:
        raise errors.usage(f"{where}: end ({end}) must be after start ({start})")

def parse(d, path: Path) -> FilmSpec:
    ver = d.get("version") if isinstance(d, dict) else None
    later = isinstance(ver, int) and not isinstance(ver, bool) and ver == 2  # fields only a v2 file may use
    d = _obj(d, "film", {"version", "title", "canvas", "key_image", "segments", "hold_end_s", "narration", "music",
                         "text", "mix"} | ({"sfx"} if later else set()), {"version", "canvas", "segments"})
    if d["version"] not in (1, 2):  # a v1 file is read exactly as before (YAML `true` == 1 included)
        raise errors.usage("version: 1 or 2")
    v2 = d["version"] == 2
    if v2 and (isinstance(d["version"], bool) or not isinstance(d["version"], int)):
        raise errors.usage("version: 2 must be the whole number 2")
    base = path.resolve().parent
    c = _obj(d["canvas"], "canvas", {"orientation", "resolution"})
    orientation = _choice(c.get("orientation", "portrait"), "canvas.orientation", ("portrait", "landscape"))
    resolution = _choice(c.get("resolution", "1080p"), "canvas.resolution", tuple(RESOLUTIONS))
    if not isinstance(d["segments"], list):
        raise errors.usage("segments: expected a list")
    segs = []
    for i, s in enumerate(d["segments"]):
        s = _obj(s, f"segments[{i}]", {"prompt", "seconds"}, {"prompt", "seconds"})
        if isinstance(s["seconds"], bool) or not isinstance(s["seconds"], int) or not 3 <= s["seconds"] <= 15:
            raise errors.usage(f"segments[{i}].seconds: must be a whole number 3..15")
        segs.append(Segment(str(s["prompt"]), s["seconds"]))
    key = None
    if d.get("key_image"):
        k = _obj(d["key_image"], "key_image",
                 {"prompt", "file"} | ({"source", "model", "refs", "profile"} if v2 else set()))
        src = _choice(k.get("source", "vids"), "key_image.source", ("vids", "gflow"))
        f = None
        if k.get("file"):
            f = Path(k["file"]).expanduser()
            f = f if f.is_absolute() else base / f
            if not f.is_file():
                raise errors.usage(f"key_image.file: not found: {f}")
        elif not k.get("prompt"):
            raise errors.usage("key_image: give prompt or file")
        refs: list[Path] = []
        if src == "gflow":
            if f is not None or not k.get("prompt"):
                raise errors.usage("key_image: source gflow makes the image from a prompt (no file)")
            _choice(k.get("model", "nano3"), "key_image.model", ("nano3",))
            for i, r in enumerate(_list(k.get("refs") or [], "key_image.refs")):
                rp = Path(str(r)).expanduser()
                rp = rp if rp.is_absolute() else base / rp
                if not rp.is_file():
                    raise errors.usage(f"key_image.refs[{i}]: not found: {rp}")
                refs.append(rp)
            if len(refs) > 2:
                raise errors.usage("key_image.refs: at most 2 images")
        elif {"model", "refs", "profile"} & set(k):
            raise errors.usage("key_image: model, refs and profile go with source: gflow")
        key = KeyImage(k.get("prompt"), f, src, tuple(refs), str(k["profile"]) if k.get("profile") else None)
    nar = None
    if d.get("narration"):
        n = _obj(d["narration"], "narration", {"voice", "mode", "lines", "at"}, {"lines"})
        lines = [str(x).strip() for x in _list(n["lines"], "narration.lines")]
        if not all(lines):
            raise errors.usage("narration.lines: empty line")
        at = n.get("at")
        if at is not None:
            if not isinstance(at, list) or len(at) != len(lines):
                raise errors.usage(f"narration.at: one start time per line ({len(lines)})")
            at = [_num(x, f"narration.at[{i}]", 0) for i, x in enumerate(at)]
        nar = Narration(lines, str(n.get("voice") or wire.VOICE_DEFAULT),
                        _choice(n.get("mode", "joined"), "narration.mode", ("joined", "per_line")), at)
    mus = None
    if d.get("music"):
        m = _obj(d["music"], "music", {"prompt", "kind", "fit", "duck"}, {"prompt"})
        mus = Music(str(m["prompt"]), _choice(m.get("kind", "clip"), "music.kind", ("clip", "song")),
                    _choice(m.get("fit", "stretch"), "music.fit", ("stretch", "loop", "trim")), bool(m.get("duck", False)))
    text = Text()
    if d.get("text"):
        t = _obj(d["text"], "text", {"font", "title", "labels"})
        title = None
        if t.get("title"):
            ti = _obj(t["title"], "text.title", {"lines", "start", "end", "highlight_line", "cx", "cy"}, {"lines"})
            _list(ti["lines"], "text.title.lines")
            hl = ti.get("highlight_line")
            if hl is not None and (isinstance(hl, bool) or not isinstance(hl, int) or not 1 <= hl <= len(ti["lines"])):
                raise errors.usage(f"text.title.highlight_line: a line number 1..{len(ti['lines'])}")
            title = Title([str(x) for x in ti["lines"]], _num(ti.get("start", 0), "text.title.start", 0),
                          _num(ti.get("end", 2.6), "text.title.end", 0), hl,
                          _opt_int(ti.get("cx"), "text.title.cx"), _opt_int(ti.get("cy"), "text.title.cy"))
            _span(title.start, title.end, "text.title")
        labels = []
        for i, lb in enumerate(_list(t.get("labels") or [], "text.labels")):
            lb = _obj(lb, f"text.labels[{i}]", {"text", "start", "end", "cx", "cy"}, {"text"})
            labels.append(Label(str(lb["text"]), _num(lb.get("start"), f"text.labels[{i}].start", 0),
                                _num(lb.get("end"), f"text.labels[{i}].end", 0),
                                _opt_int(lb.get("cx"), f"text.labels[{i}].cx"), _opt_int(lb.get("cy"), f"text.labels[{i}].cy")))
            _span(labels[-1].start, labels[-1].end, f"text.labels[{i}]")
        font = t.get("font")
        if font:  # a relative font path is read from the yaml's folder, like key_image.file
            fp = Path(str(font)).expanduser()
            font = str(fp if fp.is_absolute() else base / fp)
        text = Text(font, title, labels)
    mix = Mix()
    if d.get("mix"):
        x = _obj(d["mix"], "mix", {"video_audio_lufs", "music_lufs", "voice_lufs", "master_lufs"}
                 | ({"fx_lufs"} if v2 else set()))
        vol = x.get("video_audio_lufs", -30.0)
        mix = Mix(None if vol is None else _num(vol, "mix.video_audio_lufs", -70, 0),
                  _num(x.get("music_lufs", -26.0), "mix.music_lufs", -70, 0),
                  _num(x.get("voice_lufs", -16.0), "mix.voice_lufs", -70, 0),
                  _num(x.get("master_lufs", -15.0), "mix.master_lufs", -70, 0),
                  _num(x.get("fx_lufs", -30.0), "mix.fx_lufs", -70, 0))
    fx = []
    for i, e in enumerate(_list(d.get("sfx") or [], "sfx")):
        e = _obj(e, f"sfx[{i}]", {"query", "at", "seconds", "gain_db"}, {"query", "at"})
        q = " ".join(str(e["query"]).split())
        if not q:
            raise errors.usage(f"sfx[{i}].query: empty")
        fx.append(Sfx(q, _num(e["at"], f"sfx[{i}].at", 0), _num(e.get("seconds", 2.0), f"sfx[{i}].seconds", 0.5, 30),
                      _num(e.get("gain_db", 0.0), f"sfx[{i}].gain_db", -20, 12)))
    if not segs:
        raise errors.usage("segments: at least one segment is needed")
    return FilmSpec(path=path.resolve(), segments=segs, title=str(d.get("title") or ""), orientation=orientation,
                    resolution=resolution, key_image=key, hold_end_s=_num(d.get("hold_end_s", 0), "hold_end_s", 0, 10),
                    narration=nar, music=mus, text=text, mix=mix, sfx=fx)


def load(path: Path) -> FilmSpec:
    path = Path(path)
    try:
        d = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise errors.usage(f"cannot read {path.name}: {e}") from e
    return parse(d, path)
