"""gvids film offline: a fake Session answers every generation with real media made on the spot (lavfi clips of
the length a test asks for, a PNG, a narration WAV with real pauses), so spec checks, the lock, reruns,
the proxy and the sheet run for real without Google."""
import asyncio
import json
import math
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from click.testing import CliRunner
from PIL import Image

from gvids import admission, cli, errors, ops, wire
from gvids.film import chain, lock, make, narration_split, plan, sheet, spec, to_timeline
from gvids.store import Store

from fixtures import synth

ROOT = Path(__file__).resolve().parents[1]
GOOD = ('[[[[[null,null,null,null,null,null,[null,null,null,null,["k","bard_storage","temp_data","lookup_temp_data",'
        '"https://contribution-rt.usercontent.google.com/download?c=X\\u0026filename=video.mp4",720,1280,["4",1]]]]]]],'
        '[[null,["500",null,"96",1,null,null,["1798790400"],0],"4",[9],1,26,36]]]')


# ------------------------------------------------------------------ media made on the spot
def tone_wav(path: Path, parts: list[tuple[float, bool]], rate: int = 24000) -> Path:
    """A mono 16-bit WAV of (seconds, voiced) parts: voiced = a 300 Hz tone, else digital silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for secs, voiced in parts:
            for i in range(int(secs * rate)):
                v = int(9000 * math.sin(2 * math.pi * 300 * i / rate)) if voiced else 0
                frames += struct.pack("<h", v)
        w.writeframes(bytes(frames))
    return path


def clip(path: Path, seconds: float, size=(720, 1280)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=s={size[0]}x{size[1]}:r=24:d={seconds}", "-f", "lavfi", "-i", f"sine=f=440:d={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(path)], check=True, capture_output=True)
    return path


class FilmSession:
    """Answers like Vids. Video downloads come back as real clips: by default the chain grows by each
    request's own seconds; `lengths` overrides the n-th clip's total length."""

    def __init__(self, profile="default", lengths=None, size=(720, 1280), lines=3, reply=GOOD):
        self.profile, self.sent, self.kinds, self.uploads = profile, 0, [], []
        self.lengths, self.size, self.lines, self.reply = list(lengths or []), size, lines, reply
        self.total, self.clips = 0.0, 0
        self.uploaded = {}

    async def quota(self, feature, tag=1189):
        return [wire.Quota(36, "video_seconds", 500, 100, 400, False, None),
                wire.Quota(39, "images", 50, 40, 10, False, None),
                wire.Quota(19, "music_clips", 50, 40, 10, False, None),
                wire.Quota(20, "music_songs", 25, 20, 5, False, None)]

    async def genai(self, method, body, timeout_s=60):
        self.sent += 1
        self.last = body
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    async def new_doc(self, canvas="landscape"):
        return "DOC-" + canvas

    async def capture_ref_body(self, doc, imgs, marker):
        return synth.ref_capture(marker, doc)

    async def insert_files(self, doc, files, **kw):
        self.uploads.append(Path(files[0]))
        self.uploaded[Path(files[0]).name] = "TEST_DRIVE_" + str(len(self.uploads))
        return [Path(files[0]).name]

    async def download(self, url, dest, check="mp4"):
        dest = Path(dest)
        if dest.suffix == ".mp4":
            secs = self._seconds_of(self.last)
            self.clips += 1
            total = self.lengths[self.clips - 1] if len(self.lengths) >= self.clips else self.total + secs
            self.total = total
            clip(dest, total, self.size)
        elif dest.suffix == ".png":
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (self.size[0], self.size[1]), (40, 120, 200)).save(dest)
        elif dest.name.startswith("music"):
            tone_wav(dest, [(3.0, True)])
        else:  # narration: voiced lines with clear pauses between them
            parts = []
            for i in range(self.lines):
                parts.append((0.8, True))
                if i < self.lines - 1:
                    parts.append((0.45, False))
            tone_wav(dest, parts)
        return dest

    @staticmethod
    def _seconds_of(body) -> float:
        text = json.dumps(body)
        for s in (15, 12, 10, 8, 6, 5, 4, 3):
            if f'"{s}s"' in text or f"[{s}," in text or f", {s}]" in text:
                return float(s)
        return 3.0


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path / "home"))
    s = Store()
    s.set_doc("default", "DOC")
    return s


def yaml_film(tmp_path: Path, body: str, name="film.yaml") -> spec.FilmSpec:
    f = tmp_path / name
    f.write_text("version: 1\ncanvas: {orientation: portrait, resolution: 720p}\n" + body)
    return spec.load(f)


CHAIN3 = """segments:
  - {prompt: one, seconds: 3}
  - {prompt: two, seconds: 3}
  - {prompt: three, seconds: 3}
"""


def run_make(sp, sess, st, yes=True):
    return asyncio.run(make.make(sp, lock.load(sp.lock_path), sess, st, yes=yes, log=lambda m: None))


@pytest.fixture(autouse=True)
def fast_admission(monkeypatch):
    async def no_wait(*a, **k):
        return None
    monkeypatch.setattr(admission, "wait_launch", no_wait)
    monkeypatch.setattr(make.admission, "wait_launch", no_wait)


@pytest.fixture
def exact_seconds(monkeypatch):
    """Each video request's seconds, read from the request the ops layer builds."""
    sent_seconds = []
    real_t2v, real_clip = wire.omni_t2v_body, wire.omni_clip_body

    def t2v_body(doc, prompt, seconds, *a, **k):
        sent_seconds.append(seconds)
        return real_t2v(doc, prompt, seconds, *a, **k)

    def clip_body(mode, doc, drive, prompt, dur, seconds, *a, **k):
        sent_seconds.append(seconds)
        return real_clip(mode, doc, drive, prompt, dur, seconds, *a, **k)
    monkeypatch.setattr(wire, "omni_t2v_body", t2v_body)
    monkeypatch.setattr(wire, "omni_clip_body", clip_body)
    monkeypatch.setattr(FilmSession, "_seconds_of", staticmethod(lambda body: float(sent_seconds[-1])))
    return sent_seconds


# ------------------------------------------------------------------ spec and plan
def test_load_rejects_missing_segments(tmp_path):
    f = tmp_path / "f.yaml"
    f.write_text("version: 1\ncanvas: {orientation: portrait}\n")
    with pytest.raises(errors.GvidsError) as e:
        spec.load(f)
    assert e.value.exit_code == 2 and "segments" in e.value.message


def test_plan_budget_oil_rig(st):
    sp = spec.load(ROOT / "examples/oil-rig/film.yaml")
    p = plan.plan(sp, {}, st)
    assert p.budget == {"images": 1, "video_seconds": 30, "music_clips": 1}
    assert [s.name for s in p.steps] == ["key_image", "seg1", "seg2", "seg3", "narration", "narration_parts", "music"]
    assert all(s.status == "pending" for s in p.steps) and p.est_minutes > 0


def test_plan_marks_done_from_lock(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    p = plan.plan(sp, lock.load(sp.lock_path), st)
    assert [s.status for s in p.steps] == ["done"] * 3 and p.budget == {}


def test_plan_invalidates_downstream_on_prompt_change(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    sp2 = yaml_film(tmp_path, CHAIN3.replace("prompt: two", "prompt: TWO"))
    p = plan.plan(sp2, lock.load(sp2.lock_path), st)
    assert [s.status for s in p.steps] == ["done", "stale", "stale"]
    assert p.budget == {"video_seconds": 6}


# ------------------------------------------------------------------ make
def test_make_stops_on_spec_mismatch(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    s = FilmSession(lengths=[3.0, 2.0])  # seg2 comes back shorter than seg1 + 3 s
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, s, st)
    assert e.value.code == "film.spec_mismatch" and e.value.exit_code == 62
    lk = lock.load(sp.lock_path)
    assert "seg1" in lk and "seg2" not in lk and s.sent == 2  # nothing more went out after the bad clip


def test_make_stops_on_wrong_size(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, FilmSession(size=(1280, 720)), st)
    assert e.value.code == "film.spec_mismatch" and "seg1" not in lock.load(sp.lock_path)


def test_make_accepts_small_duration_jitter(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    r = run_make(sp, FilmSession(lengths=[73 / 24, 142 / 24, 218 / 24]), st)  # whole frames: +1, -2, +2
    lk = lock.load(sp.lock_path)
    assert r["ok"] and [round(lk[f"seg{k}"]["duration"], 1) for k in (1, 2, 3)] == [3.0, 5.9, 9.1]


@pytest.mark.parametrize("body,msg", [
    ("narration: {lines: one line only}\n", "narration.lines: must be a list"),
    ("text: {labels: [{text: a, start: 3, end: 2}]}\n", "text.labels[0]: end"),
    ("text: {title: {lines: [a], start: 2, end: 2}}\n", "text.title: end"),
])
def test_spec_catches_shape_mistakes_before_any_spend(tmp_path, body, msg):
    """Audit M3 P2-3: these used to surface only at compose, after the money was spent."""
    with pytest.raises(errors.GvidsError) as e:
        yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n" + body)
    assert msg in e.value.message


def test_plan_counts_a_ledger_result_only_while_its_file_is_whole(tmp_path, st, exact_seconds):
    """Audit M3 P0-1: a finished input whose file is gone must be priced again, and make must not send unpriced."""
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    lk = lock.load(sp.lock_path)
    Path(lk["seg2"]["file"]).unlink()
    sp.lock_path.unlink()  # lock lost too: only the ledger remembers
    p = plan.plan(sp, {}, st)
    assert [s.status for s in p.steps] == ["reusable", "pending", "pending"]
    assert p.budget == {"video_seconds": 6}
    s = FilmSession(lengths=[6.0, 9.0])  # the fake knows nothing of seg1: give seg2 and seg3 their chain lengths
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, s, st, yes=False)
    assert e.value.code == "spend.unconfirmed" and s.sent == 0
    run_make(sp, s, st)
    # seg1 comes from the ledger without a send. The fake remakes seg2 byte for byte, so seg3's input is
    # unchanged and it is reused too; a real remake would send seg3 as priced. Never more than priced.
    assert 1 <= s.sent <= sum(x.submits for x in p.steps if x.status in ("pending", "stale"))
    assert [x.status for x in plan.plan(sp, lock.load(sp.lock_path), st).steps] == ["done"] * 3


def test_plan_reuses_the_whole_chain_from_the_ledger_when_the_lock_is_lost(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    sp.lock_path.unlink()
    p = plan.plan(sp, {}, st)
    assert [s.status for s in p.steps] == ["reusable"] * 3 and p.budget == {}
    run_make(sp, None, st)  # no session at all: nothing may need one
    assert [x.status for x in plan.plan(sp, lock.load(sp.lock_path), st).steps] == ["done"] * 3


def test_changed_upstream_never_prices_downstream_from_the_old_file(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    sp2 = yaml_film(tmp_path, CHAIN3.replace("prompt: one", "prompt: ONE"))
    p = plan.plan(sp2, lock.load(sp2.lock_path), st)
    assert [s.status for s in p.steps] == ["stale"] * 3 and p.budget == {"video_seconds": 9}


def test_stale_step_still_shows_its_unsettled_attempt(tmp_path, st, exact_seconds):
    """Audit M3 P1-1."""
    sp = yaml_film(tmp_path, CHAIN3)
    run_make(sp, FilmSession(), st)
    sp2 = yaml_film(tmp_path, CHAIN3.replace("prompt: three", "prompt: THREE"))
    with pytest.raises(errors.GvidsError):
        run_make(sp2, FilmSession(reply=asyncio.TimeoutError()), st)
    p = plan.plan(sp2, lock.load(sp2.lock_path), st)
    assert p.steps[2].status == "stale" and p.steps[2].detail.get("unsettled_attempt")


def test_make_rerun_after_interrupt_does_not_resend(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    s = FilmSession(reply=asyncio.TimeoutError())
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, s, st)
    assert e.value.exit_code == 61 and s.sent == 1
    p = plan.plan(sp, lock.load(sp.lock_path), st)
    assert p.steps[0].status == "pending" and p.steps[0].detail.get("unsettled_attempt")
    s.reply = GOOD
    with pytest.raises(errors.GvidsError) as e2:
        run_make(sp, s, st)
    assert e2.value.code == "input.pending" and s.sent == 1


def test_make_resumes_from_lock(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)

    class Stops(FilmSession):  # Vids turns the third request down (not charged, not a refusal)
        async def genai(self, method, body, timeout_s=60):
            if self.sent == 2:
                self.sent += 1
                raise errors.bad_request("genai/generate", 400)
            return await super().genai(method, body, timeout_s)
    s = Stops()
    with pytest.raises(errors.GvidsError):
        run_make(sp, s, st)
    assert s.sent == 3 and set(lock.load(sp.lock_path)) == {"seg1", "seg2"}
    s2 = FilmSession()  # a new session: only seg3 is left
    s2.total = 6.0
    r = run_make(sp, s2, st)
    assert s2.sent == 1 and [x["step"] for x in r["ran"]] == ["seg3"]


def test_bad_clip_is_kept_not_paid_for_again(tmp_path, st, exact_seconds):
    """A clip that fails the check was charged and stays in the ledger: rerunning the same input hands the
    same clip back (and stops again) instead of paying twice; changing the prompt or seconds moves on."""
    sp = yaml_film(tmp_path, CHAIN3)
    s = FilmSession(lengths=[3.0, 6.0, 4.0])
    with pytest.raises(errors.GvidsError):
        run_make(sp, s, st)
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, s, st)
    assert e.value.code == "film.spec_mismatch" and s.sent == 3 and "prompt" in e.value.next_action


def test_make_uses_proxy_over_limit(tmp_path, st, exact_seconds, monkeypatch):
    monkeypatch.setattr(ops, "UPLOAD_LIMIT_MB", 0.0001)
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n  - {prompt: two, seconds: 3}\n")
    s = FilmSession()
    run_make(sp, s, st)
    assert len(s.uploads) == 1 and s.uploads[0].parent.name == "proxies"


def test_make_refuses_without_yes(tmp_path, st):
    sp = yaml_film(tmp_path, CHAIN3)
    s = FilmSession()
    with pytest.raises(errors.GvidsError) as e:
        run_make(sp, s, st, yes=False)
    assert e.value.code == "spend.unconfirmed" and e.value.detail["budget"] == {"video_seconds": 9} and s.sent == 0


# ------------------------------------------------------------------ narration
def test_split_n_pieces(tmp_path):
    w = tone_wav(tmp_path / "n.wav", [(1.0, True), (0.5, False), (1.0, True), (0.5, False), (1.0, True)])
    pieces, warnings = narration_split.split(w, 3, ["一二三", "四五六", "七八九"], tmp_path / "out")
    assert len(pieces) == 3 and all(p.is_file() for p in pieces) and warnings == []
    d = [narration_split._duration(p) for p in pieces]  # cut at the middle of each pause
    assert d == pytest.approx([1.25, 1.5, 1.25], abs=0.03)


def test_split_prefers_the_cut_the_text_puts_there_over_a_long_comma():
    """M6: a joined English take held a comma (0.50 s) longer than a full stop (0.39 s); the n-1 longest
    pauses cut line 8 in two and merged lines 4 and 5. These are that take's measured pauses."""
    gaps = [(1.43, 1.74), (2.48, 3.34), (6.31, 6.92), (8.52, 8.93), (10.36, 10.97), (12.59, 12.89),
            (14.30, 14.70), (17.70, 18.26), (20.89, 21.51), (22.52, 22.71), (25.10, 25.63), (27.38, 27.88)]
    chars = [34, 37, 47, 36, 42, 44, 49, 52]
    assert narration_split.choose_cuts(gaps, 28.93, chars) == [1, 2, 4, 6, 7, 8, 10]


def test_split_errors_when_too_few_silences(tmp_path):
    w = tone_wav(tmp_path / "n.wav", [(1.0, True), (0.5, False), (1.0, True)])
    with pytest.raises(errors.GvidsError) as e:
        narration_split.split(w, 3, ["a", "b", "c"], tmp_path / "out")
    assert e.value.exit_code == 2 and "per_line" in e.value.next_action


def test_split_warns_on_implausible_piece_lengths(tmp_path):
    w = tone_wav(tmp_path / "n.wav", [(2.0, True), (0.5, False), (0.5, True)])
    _, warnings = narration_split.split(w, 2, ["短", "这一句的字数要多得多才对"], tmp_path / "out")
    assert warnings and "line 1" in warnings[0]


def test_per_line_mode_sends_n_requests(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n"
                             "narration: {mode: per_line, lines: [第一句, 第二句, 第三句]}\n")
    p = plan.plan(sp, {}, st)
    assert [s.submits for s in p.steps] == [1, 3]
    s = FilmSession(lines=1)
    run_make(sp, s, st)
    assert s.sent == 1 + 3 and len(lock.load(sp.lock_path)["narration_parts"]["files"]) == 3


def test_joined_mode_one_request_then_split(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n"
                             "narration: {lines: [第一句, 第二句, 第三句]}\n")
    s = FilmSession(lines=3)
    r = run_make(sp, s, st)
    lk = lock.load(sp.lock_path)
    assert s.sent == 2 and len(lk["narration_parts"]["files"]) == 3 and not r.get("warnings")


def test_chain_only_film_needs_no_narration_or_music(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, CHAIN3)
    assert sp.narration is None and sp.music is None and sp.key_image is None
    r = run_make(sp, FilmSession(), st)
    assert [x["step"] for x in r["ran"]] == ["seg1", "seg2", "seg3"]
    tl = to_timeline.build(sp, lock.load(sp.lock_path))
    assert tl.voices == [] and tl.music is None and [(v.in_s, v.out_s) for v in tl.video][-1][1] == 9.0


def test_narrate_from_file_split_outputs_n_files(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path / "home"))
    lines = tmp_path / "lines.txt"
    lines.write_text("第一句\n\n第二句\n第三句\n")

    async def fake_with_profile(st, profile, fn, **kw):
        assert kw["text"].count("。") == 3
        w = tone_wav(Path(kw["out"]) if kw.get("out") else tmp_path / "n.wav",
                     [(0.8, True), (0.45, False), (0.8, True), (0.45, False), (0.8, True)])
        return {"ok": True, "file": str(w), "profile": profile}
    monkeypatch.setattr(cli, "with_profile", fake_with_profile)
    r = CliRunner().invoke(cli.main, ["--json", "narrate", "--from-file", str(lines), "--split", str(tmp_path / "parts"),
                                      "-o", str(tmp_path / "n.wav")])
    out = json.loads(r.stdout)
    assert r.exit_code == 0, r.output
    assert len(out["parts"]) == 3 and all(Path(p).is_file() for p in out["parts"])


# ------------------------------------------------------------------ chain, sheet, timeline
def test_chain_parts_new_part_rule():
    lk = {f"seg{k}": {"file": f"/x/seg{k}.mp4", "duration": d} for k, d in ((1, 10.03), (2, 20.03), (3, 30.04))}
    parts = chain.parts(lk, 3)
    assert [(p.file.name, p.in_s, p.out_s) for p in parts] == [("seg1.mp4", 0.0, 10.03), ("seg2.mp4", 10.03, 20.03),
                                                              ("seg3.mp4", 20.03, 30.04)]


def test_sheet_outputs_exist(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n  - {prompt: two, seconds: 3}\n"
                             "narration: {lines: [第一句, 第二句, 第三句]}\n")
    run_make(sp, FilmSession(lines=3), st)
    r = sheet.sheet(sp, lock.load(sp.lock_path), tmp_path / "sheet")
    for k in ("seconds", "seams", "seams_json", "narration"):
        assert Path(r[k]).is_file(), k
    seams = json.loads(Path(r["seams_json"]).read_text())
    assert seams["spike_above"] == 40 and len(seams["seams"]) == 1 and len(seams["seams"][0]["diffs"]) == 5
    nar = json.loads(Path(r["narration"]).read_text())
    assert nar["suggested_at"][0] == 0.3 and len(nar["suggested_at"]) == 3
    assert nar["suggested_at"][1] == pytest.approx(0.3 + nar["lines"][0]["duration"] + 0.25, abs=0.01)


def test_timeline_requires_narration_at(tmp_path, st, exact_seconds):
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n"
                             "narration: {lines: [第一句, 第二句, 第三句]}\n"
                             "text: {title: {lines: [上, 下], highlight_line: 2}}\n")
    run_make(sp, FilmSession(lines=3), st)
    with pytest.raises(errors.GvidsError) as e:
        to_timeline.build(sp, lock.load(sp.lock_path))
    assert e.value.exit_code == 2 and "sheet" in e.value.next_action
    sp2 = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n"
                              "narration: {lines: [第一句, 第二句, 第三句], at: [0.3, 1.2, 2.1]}\n"
                              "text: {title: {lines: [上, 下], highlight_line: 2}}\n")
    tl = to_timeline.build(sp2, lock.load(sp2.lock_path))
    assert [v.start for v in tl.voices] == [0.3, 1.2, 2.1] and tl.texts[0].highlight_line == 1
    assert to_timeline.write(sp2, tl).name == "film.timeline.json"


def test_film_cli_plan_and_make_needs_yes_in_json(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path / "home"))
    f = ROOT / "examples/oil-rig/film.yaml"
    r = CliRunner().invoke(cli.main, ["--json", "film", "plan", str(f)])
    out = json.loads(r.stdout)
    assert r.exit_code == 0 and out["budget"] == {"images": 1, "video_seconds": 30, "music_clips": 1}
    assert out["profile"] == {"name": "default", "signed_in": False}
    assert any("gvids auth login default" in w for w in out["warnings"])  # said before the user is asked to pay
    copy = tmp_path / "film.yaml"
    copy.write_text(f.read_text())
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(copy)])
    out = json.loads(r.stdout)
    assert r.exit_code == 2 and out["error"] == "spend.unconfirmed" and not (tmp_path / "film.lock.json").exists()


def test_seam_spike_flags_a_hard_cut(tmp_path):
    """Two unrelated pictures butted together must read as a spike; one moving picture must not."""
    a = tmp_path / "a.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x101010:s=720x1280:r=24:d=3",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(a)], check=True)
    b = clip(tmp_path / "b.mp4", 6.0)  # bright test pattern from 0 s
    sp = yaml_film(tmp_path, "segments:\n  - {prompt: one, seconds: 3}\n  - {prompt: two, seconds: 3}\n")
    lk = {"seg1": {"file": str(a), "duration": 3.0}, "seg2": {"file": str(b), "duration": 6.0}}
    r = sheet.sheet(sp, lk, tmp_path / "s1")
    assert r["seam_spikes"] == [1]
    lk["seg1"]["file"] = str(clip(tmp_path / "b3.mp4", 3.0))  # the same pattern carries on: no seam
    r2 = sheet.sheet(sp, lk, tmp_path / "s2")
    assert r2["seam_spikes"] == []


def test_make_key_image_prompt_then_i2v(tmp_path, st, exact_seconds, monkeypatch):
    sp = yaml_film(tmp_path, "key_image: {prompt: a rig}\nsegments:\n  - {prompt: one, seconds: 3}\n")
    s = FilmSession()
    r = run_make(sp, s, st)
    lk = lock.load(sp.lock_path)
    assert [x["step"] for x in r["ran"]] == ["key_image", "seg1"] and Path(lk["key_image"]["file"]).suffix == ".png"
    assert s.sent == 2 and "GVIDSPROMPTSLOT" not in json.dumps(s.last)  # the reference body was patched


def test_make_key_image_file_is_always_the_yaml_one(tmp_path, st, exact_seconds):
    one, two = tmp_path / "one.png", tmp_path / "two.png"
    Image.new("RGB", (720, 1280), (200, 0, 0)).save(one)
    Image.new("RGB", (720, 1280), (0, 200, 0)).save(two)
    sp = yaml_film(tmp_path, "key_image: {file: one.png}\nsegments:\n  - {prompt: one, seconds: 3}\n")
    s = FilmSession()
    run_make(sp, s, st)
    assert lock.load(sp.lock_path)["key_image"]["file"] == str(one) and s.sent == 1
    sp2 = yaml_film(tmp_path, "key_image: {file: two.png}\nsegments:\n  - {prompt: one, seconds: 3}\n")
    p = plan.plan(sp2, lock.load(sp2.lock_path), st)
    assert [x.status for x in p.steps] == ["done", "stale"]
    s2 = FilmSession()
    run_make(sp2, s2, st)
    assert lock.load(sp2.lock_path)["key_image"]["file"] == str(two) and s2.sent == 1
