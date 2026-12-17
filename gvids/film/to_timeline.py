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
                  master_lufs=spec.mix.master_lufs, hold_end_s=spec.hold_end_s, font=spec.text.font)
    tlm.check(tl)
    return tl


def write(spec: FilmSpec, tl: Timeline) -> Path:
    p = spec.base / f"{spec.path.stem}.timeline.json"
    tmp = p.with_name("." + p.name + ".part")
    tmp.write_text(json.dumps(tlm.to_dict(tl), ensure_ascii=False, indent=1) + "\n")
    tmp.replace(p)
    return p
