"""film.yaml + its lock -> a compose Timeline, written next to the yaml as film.timeline.json for hand edits."""
from __future__ import annotations

import json
from pathlib import Path

from .. import errors
from ..compose import timeline as tlm
from ..compose.timeline import Canvas, MusicSpec, TextItem, Timeline, VoiceItem
from . import chain
from .spec import FilmSpec


def build(spec: FilmSpec, lock: dict) -> Timeline:
    w, h = spec.size
    voices: list[VoiceItem] = []
    if spec.narration:
        n = spec.narration
        if not n.at:
            raise errors.usage("narration.at is empty",
                               next_action="run `gvids film sheet` first, look at sheet/narration.json, then fill "
                                           "narration.at in the yaml")
        rec = lock.get("narration_parts")
        if not rec:
            raise errors.usage("the narration is not made yet", next_action="run `gvids film make` first")
        files = rec["files"]
        if len(n.at) != len(files):
            raise errors.usage(f"narration.at has {len(n.at)} times for {len(files)} lines",
                               next_action="one time per line, in seconds")
        voices = [VoiceItem(Path(f), float(t)) for f, t in zip(files, n.at)]
    texts: list[TextItem] = []
    if (ti := spec.text.title):
        texts.append(TextItem(list(ti.lines), ti.start, ti.end, "title", ti.cx, ti.cy,
                              None if ti.highlight_line is None else ti.highlight_line - 1))
    for lb in spec.text.labels:
        texts.append(TextItem([lb.text], lb.start, lb.end, "label", lb.cx, lb.cy))
    music = None
    if spec.music:
        rec = lock.get("music")
        if not rec:
            raise errors.usage("the music is not made yet", next_action="run `gvids film make` first")
        music = MusicSpec(Path(rec["file"]), spec.mix.music_lufs, spec.music.fit, spec.music.duck)
    tl = Timeline(canvas=Canvas(w, h, 24), video=chain.parts(lock, len(spec.segments)), texts=texts, voices=voices,
                  music=music, video_audio_lufs=spec.mix.video_audio_lufs, voice_lufs=spec.mix.voice_lufs,
                  master_lufs=spec.mix.master_lufs, hold_end_s=spec.hold_end_s, font=spec.text.font, fx=_fx(spec, lock))
    tlm.check(tl)
    return tl


def fx_missing(spec: FilmSpec, lock: dict) -> list[str]:
    """The sound effects the film asks for that compose leaves out (not fetched yet, or the cached file is gone
    or changed): `film make` fetches them again."""
    return _fx_records(spec, lock)[1]


def _fx(spec: FilmSpec, lock: dict) -> list:
    return _fx_records(spec, lock)[0]


def _fx_records(spec: FilmSpec, lock: dict) -> tuple[list, list[str]]:
    if not spec.sfx:  # nothing here touches a film without sound effects
        return [], []
    from .. import ops
    from ..sfx import gain_db
    from .plan import sfx_key
    out, missing = [], []
    for i, fx in enumerate(spec.sfx, 1):
        rec = lock.get(f"sfx{i}")
        f = Path((rec or {}).get("file") or "")
        try:
            same = f.is_file() and ops.sha256(f) == (rec or {}).get("sha256")
        except OSError:  # unreadable: left out like a missing one
            same = False
        if not rec or rec.get("input_key") != sfx_key(fx) or not same:
            missing.append(f"sfx{i} ({fx.query})")
            continue
        out.append(tlm.FxItem(Path(rec["file"]), fx.at, float(rec.get("seconds") or fx.seconds),
                              gain_db(float(rec["lufs"]), spec.mix.fx_lufs, fx.gain_db), rec.get("attribution") or ""))
    return out, missing


def write(spec: FilmSpec, tl: Timeline) -> Path:
    p = spec.base / f"{spec.path.stem}.timeline.json"
    tmp = p.with_name("." + p.name + ".part")
    tmp.write_text(json.dumps(tlm.to_dict(tl), ensure_ascii=False, indent=1) + "\n")
    tmp.replace(p)
    return p
