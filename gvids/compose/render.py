"""Render a Timeline to MP4 with one ffmpeg filter graph. No Google, no quota.

Pictures: the clips' [in, out] windows end to end, scaled to fill the canvas, the last frame held for
hold_end_s; words fade in and out over them; an optional host video sits in a corner.
Sound: the clips' own sound (video_audio_lufs, or dropped), the narration lines at their start times
(voice_lufs), the music fitted to the film (stretch / loop / trim, optionally ducked under the voice), then
a two-pass loudnorm to master_lufs, measured once more on the result.
The file is written next to the target first and replaces it only after it probes and decodes cleanly."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .. import errors
from . import fonts, text
from .timeline import Timeline

STRETCH_RANGE = (0.8, 1.25)
FADE_S = 0.18
SR = 48000


def _run(args: list[str], timeout: float = 3600) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise errors.usage(f"{args[0]} not found", next_action="brew install ffmpeg") from e


def probe(file: Path) -> dict:
    r = _run(["ffprobe", "-v", "error", "-show_entries",
              "format=duration:stream=codec_type,width,height,r_frame_rate", "-of", "json", str(file)], 120)
    if r.returncode != 0:
        raise errors.GvidsError("media.invalid", f"cannot read {Path(file).name}: {r.stderr.strip()[-200:]}",
                                exit_code=62)
    d = json.loads(r.stdout or "{}")
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    fps = None
    if v and v.get("r_frame_rate") and v["r_frame_rate"] != "0/0":
        n, m = v["r_frame_rate"].split("/")
        fps = float(n) / float(m or 1)
    return {"duration": float(d.get("format", {}).get("duration") or 0),
            "has_video": v is not None, "has_audio": any(s.get("codec_type") == "audio" for s in streams),
            "width": v.get("width") if v else None, "height": v.get("height") if v else None, "fps": fps}


def measure_lufs(file: Path) -> float | None:
    r = _run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(file), "-map", "0:a:0", "-filter:a", "ebur128",
              "-f", "null", "-"], 1800)
    m = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", r.stderr)
    if not m or m[-1] == "-inf":
        return None
    return float(m[-1])


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


class Graph:
    """The ffmpeg inputs and filter chains of one timeline."""

    def __init__(self, tl: Timeline, pngs: list[Path]):
        self.tl, self.T = tl, tl.duration
        self.inputs: list[list[str]] = []
        self.parts = [self._add(["-i", str(p.file)]) for p in tl.video]
        self.text_in = [self._add(["-loop", "1", "-framerate", str(tl.canvas.fps), "-t", f"{self.T:.3f}",
                                   "-i", str(png)]) for png in pngs]
        self.host_in = self._add(["-i", str(tl.host.file)]) if tl.host else None
        self.voice_in = [self._add(["-i", str(v.file)]) for v in tl.voices]
        self.music_in = None
        self.stretch = None
        if tl.music:
            loop = ["-stream_loop", "-1"] if tl.music.fit == "loop" else []
            self.music_in = self._add(loop + ["-i", str(tl.music.file)])
            if tl.music.fit == "stretch":
                md = probe(tl.music.file)["duration"]
                self.stretch = round(md / self.T, 4)
                lo, hi = STRETCH_RANGE
                if not lo <= self.stretch <= hi:
                    raise errors.usage(f"music is {md:.1f} s for a {self.T:.1f} s film: stretching by "
                                       f"{self.stretch:.2f} is outside {lo}–{hi}",
                                       next_action='set music.fit to "loop" (or "trim"), or use a music clip '
                                                   "closer to the film's length")
        self.part_audio = [probe(p.file)["has_audio"] for p in tl.video] if tl.video_audio_lufs is not None else []
        # last, so no earlier input moves; only the effects that start inside the film are opened at all
        end_ms = int(round(self.T * 1000)) - 50
        self.fx_played_items = [x for x in tl.fx if int(round(x.start * 1000)) < end_ms]
        self.fx_in = [self._add(["-i", str(x.file)]) for x in self.fx_played_items]

    def _add(self, args: list[str]) -> int:
        self.inputs.append(args)
        return len(self.inputs) - 1

    def argv_inputs(self) -> list[str]:
        return [a for inp in self.inputs for a in inp]

    # ---------------------------------------------------------------- pictures
    def video_chains(self) -> list[str]:
        tl, W, H, fps = self.tl, self.tl.canvas.width, self.tl.canvas.height, self.tl.canvas.fps
        fc = []
        for k, (i, p) in enumerate(zip(self.parts, tl.video)):
            fc.append(f"[{i}:v]trim=start={p.in_s}:end={p.out_s},setpts=PTS-STARTPTS,"
                      f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={fps},setsar=1,"
                      f"format=yuv420p[vp{k}]")
        n = len(self.parts)
        cat = "".join(f"[vp{k}]" for k in range(n))
        fc.append(f"{cat}concat=n={n}:v=1:a=0[vcat]" if n > 1 else "[vp0]null[vcat]")
        last = "vcat"
        if tl.hold_end_s > 0:
            fc.append(f"[vcat]tpad=stop_mode=clone:stop_duration={tl.hold_end_s}[vhold]")
            last = "vhold"
        for k, (i, t) in enumerate(zip(self.text_in, tl.texts)):
            fd = min(FADE_S, (t.end - t.start) / 2)
            fc.append(f"[{i}:v]format=rgba,fade=t=in:st={t.start}:d={fd}:alpha=1,"
                      f"fade=t=out:st={t.end - fd:.3f}:d={fd}:alpha=1[tx{k}]")
            fc.append(f"[{last}][tx{k}]overlay=0:0:enable='between(t,{t.start},{t.end})'[vt{k}]")
            last = f"vt{k}"
        if tl.host:
            h = tl.host
            hw = _even(W * h.width_pct / 100)
            m = round(W * h.margin_pct / 100)
            x = {"tl": str(m), "bl": str(m)}.get(h.corner, f"main_w-overlay_w-{m}")
            y = {"tl": str(m), "tr": str(m)}.get(h.corner, f"main_h-overlay_h-{m}")
            fc.append(f"[{self.host_in}:v]scale={hw}:-2,setsar=1,setpts=PTS-STARTPTS+{h.start}/TB[host]")
            fc.append(f"[{last}][host]overlay=x={x}:y={y}:eof_action=pass:"
                      f"enable='between(t,{h.start},{h.end})'[vhost]")
            last = "vhost"
        fc.append(f"[{last}]format=yuv420p[vout]")
        return fc

    # ---------------------------------------------------------------- sound
    def audio_chains(self, master: str) -> list[str]:
        tl, T = self.tl, self.T
        fmt = f"aresample={SR},aformat=sample_fmts=fltp:channel_layouts=stereo"
        fc, mix = [], []
        if tl.video_audio_lufs is not None and any(self.part_audio):
            for k, (i, p, has) in enumerate(zip(self.parts, tl.video, self.part_audio)):
                if has:
                    fc.append(f"[{i}:a]atrim=start={p.in_s}:end={p.out_s},asetpts=PTS-STARTPTS,{fmt}[ap{k}]")
                else:
                    fc.append(f"anullsrc=r={SR}:cl=stereo,atrim=0:{p.out_s - p.in_s},{fmt}[ap{k}]")
            n = len(self.parts)
            cat = "".join(f"[ap{k}]" for k in range(n))
            fc.append(f"{cat}concat=n={n}:v=0:a=1[acat]" if n > 1 else "[ap0]anull[acat]")
            fc.append(f"[acat]loudnorm=I={tl.video_audio_lufs}:TP=-3,{fmt},apad=whole_dur={T}[sfx]")
            mix.append("[sfx]")
        duck = bool(tl.music and tl.music.duck and tl.voices)
        if tl.voices:
            for k, (i, v) in enumerate(zip(self.voice_in, tl.voices)):
                ms = int(round(v.start * 1000))
                fc.append(f"[{i}:a]{fmt},adelay={ms}:all=1,apad=whole_dur={T}[n{k}]")
            parts = "".join(f"[n{k}]" for k in range(len(tl.voices)))
            nar = "[nmix]" if len(tl.voices) > 1 else "[n0]"
            if len(tl.voices) > 1:
                fc.append(f"{parts}amix=inputs={len(tl.voices)}:normalize=0[nmix]")
            fc.append(f"{nar}loudnorm=I={tl.voice_lufs}:TP=-2,{fmt}" + (",asplit=2[nar][nsc]" if duck else "[nar]"))
            mix.append("[nar]")
        if tl.music:
            mu = tl.music
            fit = f"atempo={self.stretch}," if mu.fit == "stretch" else ""
            fo = min(mu.fade_out_s, T / 2)
            out = "[mus0]" if duck else "[mus]"
            fc.append(f"[{self.music_in}:a]{fmt},{fit}atrim=0:{T},asetpts=PTS-STARTPTS,"
                      f"loudnorm=I={mu.gain_lufs}:TP=-3,{fmt},apad=whole_dur={T},"
                      f"afade=t=out:st={T - fo:.3f}:d={fo}{out}")
            if duck:
                fc.append("[mus0][nsc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=400[mus]")
            mix.append("[mus]")
        if played := self.fx_played():
            from ..sfx import TRIM_HEAD
            for k, (i, x) in enumerate(played):
                s = min(x.seconds, max(0.05, T - x.start))
                fo = min(0.15, s / 3)
                fc.append(f"[{i}:a]{fmt},{TRIM_HEAD},atrim=0:{s},asetpts=PTS-STARTPTS,"
                          f"afade=t=out:st={s - fo:.3f}:d={fo:.3f},volume={x.gain_db}dB,"
                          f"adelay={int(round(x.start * 1000))}:all=1,apad=whole_dur={T}[fx{k}]")
            parts = "".join(f"[fx{k}]" for k in range(len(played)))
            fc.append(f"{parts}amix=inputs={len(played)}:normalize=0[fx]" if len(played) > 1 else "[fx0]anull[fx]")
            mix.append("[fx]")
        if not mix:
            fc.append(f"anullsrc=r={SR}:cl=stereo,atrim=0:{T}[aout]")
            return fc
        pre = "".join(mix)
        if len(mix) > 1:
            fc.append(f"{pre}amix=inputs={len(mix)}:normalize=0:duration=longest,atrim=0:{T}[amix]")
        else:
            fc.append(f"{pre}atrim=0:{T}[amix]")
        fc.append(f"[amix]{master},{fmt}[aout]")
        return fc

    def fx_played(self) -> list[tuple[int, object]]:
        """(input, item) of the effects that start inside the film: the mix and the credits use this one list."""
        return list(zip(self.fx_in, self.fx_played_items))

    @property
    def has_sound(self) -> bool:
        tl = self.tl
        return bool(tl.voices or tl.music or self.fx_played() or (tl.video_audio_lufs is not None and any(self.part_audio)))


def _measure_master(g: Graph, target: float) -> dict | None:
    if not g.has_sound:
        return None
    fc = g.audio_chains(f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json")
    r = _run(["ffmpeg", "-hide_banner", "-nostats", *g.argv_inputs(), "-filter_complex", ";".join(fc),
              "-map", "[aout]", "-f", "null", "-"])
    if r.returncode != 0:
        raise errors.GvidsError("compose.failed", f"ffmpeg (loudness pass) failed: {r.stderr.strip()[-400:]}",
                                exit_code=62)
    m = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr)
    if not m:
        return None
    d = json.loads(m[-1])
    if d.get("input_i") in ("-inf", None):
        return None
    return d


def _master_filter(target: float, measured: dict | None) -> str:
    if not measured:
        return f"loudnorm=I={target}:TP=-1.5:LRA=11"
    return (f"loudnorm=I={target}:TP=-1.5:LRA=11:measured_I={measured['input_i']}:"
            f"measured_TP={measured['input_tp']}:measured_LRA={measured['input_lra']}:"
            f"measured_thresh={measured['input_thresh']}:offset={measured['target_offset']}:linear=true")


def _encode_argv(g: Graph, fc: list[str], dest: Path) -> list[str]:
    tl = g.tl
    return ["ffmpeg", "-hide_banner", "-nostats", "-y", *g.argv_inputs(), "-filter_complex", ";".join(fc),
            "-map", "[vout]", "-map", "[aout]", "-t", f"{g.T:.3f}", "-r", str(tl.canvas.fps),
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-movflags", "+faststart", str(dest)]


def render(tl: Timeline, out: Path, *, dry_run: bool = False) -> dict:
    out = Path(out)
    with tempfile.TemporaryDirectory(prefix="gvids-compose-") as tmp:
        if dry_run:
            pngs = [Path(tmp) / f"text{k}.png" for k in range(len(tl.texts))]
        else:
            font = fonts.find_font(tl.font) if tl.texts else None
            pngs = [text.render_png(t, tl.canvas, font, Path(tmp) / f"text{k}.png") for k, t in enumerate(tl.texts)]
        g = Graph(tl, pngs)
        if dry_run:
            fc = g.video_chains() + g.audio_chains(_master_filter(tl.master_lufs, None))
            return {"ok": True, "dry_run": True, "duration": g.T, "stretch": g.stretch,
                    "argv": _encode_argv(g, fc, out)}
        measured = _measure_master(g, tl.master_lufs)
        fc = g.video_chains() + g.audio_chains(_master_filter(tl.master_lufs, measured))
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(f".{out.stem}.part.mp4")
        try:
            r = _run(_encode_argv(g, fc, part))
            if r.returncode != 0:
                raise errors.GvidsError("compose.failed", f"ffmpeg failed: {r.stderr.strip()[-400:]}", exit_code=62)
            info = probe(part)
            if not info["has_video"] or abs(info["duration"] - g.T) > 1.5 / tl.canvas.fps + 0.05:
                raise errors.GvidsError("media.invalid", f"the render is {info['duration']:.2f} s, expected {g.T:.2f}",
                                        exit_code=62)
            dec = _run(["ffmpeg", "-v", "error", "-xerror", "-i", str(part), "-f", "null", "-"])
            if dec.returncode != 0 or dec.stderr.strip():
                raise errors.GvidsError("media.invalid", f"the render does not decode cleanly: "
                                        f"{dec.stderr.strip()[-200:]}", exit_code=62)
            lufs = measure_lufs(part) if g.has_sound else None
            os.replace(part, out)
        finally:
            part.unlink(missing_ok=True)
    res = {"ok": True, "file": str(out), "duration": round(info["duration"], 3), "width": info["width"],
           "height": info["height"], "fps": info["fps"], "lufs": lufs, "stretch": g.stretch}
    if credits := write_credits([x for _, x in g.fx_played()], out):
        res["credits"] = str(credits)
    return res


def write_credits(used: list, out: Path) -> Path | None:
    """<film>.CREDITS.md next to the film: the attribution of every sound effect mixed into it."""
    lines = list(dict.fromkeys(x.credit.strip() for x in used if x.credit.strip()))
    f = out.with_name(f"{out.stem}.CREDITS.md")
    if not lines:
        f.unlink(missing_ok=True)  # an older credits file would name sounds this render does not have
        return None
    f.write_text("# Credits\n\nSound effects (via Openverse, openverse.org):\n\n"
                 + "".join(f"- {ln}\n" for ln in lines))
    return f
