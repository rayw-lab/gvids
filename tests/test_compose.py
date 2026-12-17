"""gvids compose: local ffmpeg compositing. Every input is generated here with ffmpeg's lavfi sources."""
import json
import re
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from gvids import errors
from gvids.compose import fonts, render, text, timeline
from gvids.compose.timeline import Canvas, HostSpec, MusicSpec, TextItem, Timeline, VideoPart, VoiceItem

C = Canvas(360, 640, 24)  # small canvas keeps the suite fast; the code scales by width


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def color_clip(path: Path, seconds: float, color="red", size="360x640", tone=None) -> Path:
    a = ["-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={seconds}"]
    if tone:
        a += ["-f", "lavfi", "-i", f"sine=f={tone}:d={seconds}:sample_rate=48000"]
    ff(*a, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
       *(["-c:a", "aac", "-shortest"] if tone else []), str(path))
    return path


def sine(path: Path, seconds: float, f=440) -> Path:
    ff("-f", "lavfi", "-i", f"sine=f={f}:d={seconds}:sample_rate=48000", str(path))
    return path


def probe(p):
    return render.probe(p)


def rms(file: Path, start: float, dur: float) -> float:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-ss", str(start), "-t", str(dur), "-i", str(file),
                        "-map", "0:a:0", "-af", "astats=metadata=0:reset=0", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"RMS level dB:\s+(-?[\d.]+|-inf)", r.stderr)
    return -200.0 if not m or m[-1] == "-inf" else float(m[-1])


def pixels(im: Image.Image) -> list[tuple]:
    n = len(im.getbands())
    b = im.tobytes()
    return [tuple(b[i:i + n]) for i in range(0, len(b), n)]


def region(file: Path, t: float, box) -> tuple:
    """Mean RGB of box=(x0,y0,x1,y1) in the frame at t."""
    png = file.with_name(f"{file.stem}-{t}.png")
    ff("-ss", str(t), "-i", str(file), "-frames:v", "1", str(png))
    px = pixels(Image.open(png).convert("RGB").crop(box))
    return tuple(sum(c[i] for c in px) / len(px) for i in range(3))


def tl(tmp, **kw) -> Timeline:
    base = dict(canvas=C, video=[VideoPart(color_clip(tmp / "a.mp4", 2.0), 0, 2.0)], video_audio_lufs=None)
    base.update(kw)
    return Timeline(**base)


def test_concat_duration_matches_sum(tmp_path):
    a = color_clip(tmp_path / "a.mp4", 2.0, "red")
    b = color_clip(tmp_path / "b.mp4", 3.0, "blue")
    r = render.render(tl(tmp_path, video=[VideoPart(a, 0, 2.0), VideoPart(b, 0.5, 3.0)]), tmp_path / "o.mp4")
    assert abs(r["duration"] - 4.5) <= 1 / 24 + 0.03 and (r["width"], r["height"]) == (360, 640)
    assert abs(r["fps"] - 24) < 0.01


def test_hold_end_adds_seconds(tmp_path):
    r = render.render(tl(tmp_path, hold_end_s=1.0), tmp_path / "o.mp4")
    assert abs(r["duration"] - 3.0) <= 1 / 24 + 0.03


def test_text_png_alpha_and_size(tmp_path):
    p = text.render_png(TextItem(["钻井平台下面", "藏着什么？"], 0, 1, "title", highlight_line=1), Canvas(),
                        fonts.find_font(), tmp_path / "t.png")
    im = Image.open(p)
    assert im.size == (1080, 1920) and im.mode == "RGBA"
    a = im.getchannel("A")
    assert a.getextrema() == (0, 255) and a.getpixel((5, 5)) == 0
    assert (247, 200, 58) in {px[:3] for px in pixels(im.crop((0, 1360, 1080, 1480))) if px[3] == 255}


def test_label_visible_only_in_window(tmp_path):
    t = tl(tmp_path, video=[VideoPart(color_clip(tmp_path / "a.mp4", 3.0, "red"), 0, 3.0)],
           texts=[TextItem(["导管架"], 1.0, 2.0, "label")])
    o = tmp_path / "o.mp4"
    render.render(t, o)
    cy = round(0.70 * 640)
    box = (130, cy - 12, 230, cy + 12)
    before, during, after = region(o, 0.5, box), region(o, 1.5, box), region(o, 2.6, box)
    assert before[1] < 30 and after[1] < 30  # plain red: no green channel
    assert during[1] > before[1] + 40  # white strokes and the dark glow change it


def test_label_too_wide_shrinks(tmp_path):
    item = TextItem(["这是一条特别特别特别特别长的标签文字"], 0, 1, "label")
    f = fonts.find_font()
    size = text.fit_size(item, Canvas(), f)
    assert size < 62
    p = text.render_png(item, Canvas(), f, tmp_path / "w.png")
    bbox = Image.open(p).getchannel("A").point(lambda v: 255 if v > 200 else 0).getbbox()
    assert bbox[2] - bbox[0] <= 0.9 * 1080 + 4


def test_voice_starts_at_offset(tmp_path):
    t = tl(tmp_path, video=[VideoPart(color_clip(tmp_path / "a.mp4", 3.0), 0, 3.0)],
           voices=[VoiceItem(sine(tmp_path / "v.wav", 1.0), 1.5)])
    o = tmp_path / "o.mp4"
    render.render(t, o)
    assert rms(o, 1.0, 0.4) < -60 and rms(o, 1.65, 0.4) > -40


def test_music_stretch_ratio(tmp_path):
    t = tl(tmp_path, music=MusicSpec(sine(tmp_path / "m.wav", 2.2, 330), -20, "stretch"))
    d = render.render(t, tmp_path / "o.mp4", dry_run=True)
    assert d["stretch"] == 1.1 and any("atempo=1.1" in a for a in d["argv"])
    r = render.render(t, tmp_path / "o.mp4")
    assert abs(r["duration"] - 2.0) <= 1 / 24 + 0.03 and rms(tmp_path / "o.mp4", 1.6, 0.3) > -40


def test_stretch_out_of_range_errors(tmp_path):
    t = tl(tmp_path, music=MusicSpec(sine(tmp_path / "m.wav", 4.0), -20, "stretch"))
    with pytest.raises(errors.GvidsError) as e:
        render.render(t, tmp_path / "o.mp4")
    assert e.value.exit_code == 2 and "loop" in e.value.next_action
    ok = tl(tmp_path, music=MusicSpec(tmp_path / "m.wav", -20, "trim"))
    assert render.render(ok, tmp_path / "o.mp4")["ok"]


def test_master_loudness_within_1lu(tmp_path):
    t = tl(tmp_path, video=[VideoPart(color_clip(tmp_path / "a.mp4", 6.0, tone=300), 0, 6.0)],
           video_audio_lufs=-30, voices=[VoiceItem(sine(tmp_path / "v.wav", 3.0, 500), 1.0)],
           music=MusicSpec(sine(tmp_path / "m.wav", 6.0, 200), -26, "trim", duck=True), master_lufs=-15)
    r = render.render(t, tmp_path / "o.mp4")
    assert r["lufs"] is not None and abs(r["lufs"] - (-15)) <= 1.0


def test_host_overlay_region(tmp_path):
    host = color_clip(tmp_path / "h.mp4", 2.0, "blue", "200x200")
    t = tl(tmp_path, host=HostSpec(host, 0.5, 2.0, "br", 24, 4))
    o = tmp_path / "o.mp4"
    render.render(t, o)
    hw, m = 86, round(360 * 0.04)  # 24% of 360 -> 86 (even), margin 14
    br = (360 - m - hw + 10, 640 - m - hw + 10, 360 - m - 10, 640 - m - 10)
    assert region(o, 1.0, br)[2] > 200 and region(o, 1.0, br)[0] < 40  # blue host
    assert region(o, 0.2, br)[0] > 200  # not yet: red
    assert region(o, 1.0, (10, 10, 60, 60))[0] > 200  # rest of the frame untouched


def test_atomic_no_partial_on_failure(tmp_path):
    out = tmp_path / "o.mp4"
    out.write_bytes(b"previous good film")
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"RIFF\x00\x00\x00\x00WAVEjunkjunk")
    t = tl(tmp_path)
    t = Timeline(**{**t.__dict__, "voices": [VoiceItem(bad, 0.2)]})
    with pytest.raises(errors.GvidsError):
        render.render(t, out)
    assert out.read_bytes() == b"previous good film"
    assert not [p for p in tmp_path.iterdir() if ".part" in p.name]


def test_compose_handles_cjk_paths(tmp_path):
    d = tmp_path / "钻井 平台"
    d.mkdir()
    color_clip(d / "片段 一.mp4", 2.0)
    sine(d / "旁白 1.wav", 1.0)
    (d / "时间表.json").write_text(json.dumps({
        "canvas": {"width": 360, "height": 640, "fps": 24},
        "video": [{"file": "片段 一.mp4", "in_s": 0, "out_s": 2.0}],
        "texts": [{"lines": ["导管架"], "start": 0.2, "end": 1.5}],
        "voices": [{"file": "旁白 1.wav", "start": 0.3}],
        "video_audio_lufs": None}, ensure_ascii=False))
    r = render.render(timeline.load(d / "时间表.json"), d / "成片 v1.mp4")
    assert Path(r["file"]).is_file() and r["file"].endswith("成片 v1.mp4")


def test_missing_font_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_FONT", str(tmp_path / "nope.ttf"))
    with pytest.raises(errors.GvidsError) as e:
        fonts.find_font()
    assert e.value.exit_code == 2 and "GVIDS_FONT" in e.value.next_action and "http" in e.value.next_action
    monkeypatch.delenv("GVIDS_FONT")
    monkeypatch.setattr(fonts, "SYSTEM_FONTS", (str(tmp_path / "none.ttc"),))
    with pytest.raises(errors.GvidsError) as e:
        fonts.find_font()
    assert "GVIDS_FONT" in e.value.next_action


def test_timeline_rejects_unknown_fields(tmp_path):
    color_clip(tmp_path / "a.mp4", 1.0)
    with pytest.raises(errors.GvidsError) as e:
        timeline.from_dict({"video": [{"file": "a.mp4", "in_s": 0, "out_s": 1, "speed": 2}]}, tmp_path)
    assert "video[0]" in e.value.message and "speed" in e.value.message
