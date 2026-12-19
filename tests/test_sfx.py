"""Sound effects (Openverse): search cache and count, the pick, levels, the film's sfx entries, compose."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from gvids import cli, errors, sfx
from gvids.compose import render
from gvids.compose import timeline as tlm
from gvids.film import spec as spec_mod
from test_compose import C, color_clip, sine

FIX = Path(__file__).parent / "fixtures" / "openverse"


def _fix(name):
    return json.loads((FIX / f"{name}.json").read_text())


@pytest.fixture
def server(monkeypatch):
    """Openverse stood in: answers from fixtures, counts calls."""
    calls = []
    state = {"status": 200, "left": "7", "raise": None}

    def get(url, timeout=30):
        calls.append(url)
        if state["raise"]:
            raise state["raise"]
        if "q=" in url:
            q = re.search(r"q=([^&]+)", url).group(1)
            body = json.dumps(_fix(q)).encode() if (FIX / f"{q}.json").is_file() else b'{"results": []}'
            return state["status"], {"X-RateLimit-Available-Anon_Search": state["left"]}, body
        return 200, {}, state.get("audio", b"")
    monkeypatch.setattr(sfx, "_get", get)
    get.calls, get.state = calls, state
    return get


def test_a_query_is_searched_once_then_read_from_the_cache(server):
    a = sfx.search("whoosh")
    b = sfx.search("  WHOOSH ")
    assert not a["cached"] and b["cached"] and len(server.calls) == 1
    assert a["searches_left"] == 7 and b["results"] == a["results"]
    assert "license=cc0%2Cby" in server.calls[0]


@pytest.mark.parametrize("how", ["429", "network", "garbage"])
def test_a_failed_search_is_never_cached_as_no_result(server, how):
    if how == "429":
        server.state["status"] = 429
    elif how == "network":
        server.state["raise"] = OSError("reset")
    else:
        server.state["status"] = 200
        server.state["left"] = "x"
    if how == "garbage":
        import gvids.sfx as m
        orig = m._get
        m._get = lambda url, timeout=30: (orig(url) and (200, {}, b"<html>"))
    with pytest.raises(errors.GvidsError) as e:
        sfx.search("whoosh")
    assert e.value.code == ("sfx.search_exhausted" if how == "429" else "sfx.unavailable")
    assert not list((sfx._dir("search")).glob("*.json"))


def test_after_a_429_no_new_search_is_sent_today_but_the_cache_still_answers(server):
    sfx.search("whoosh")
    server.state["status"] = 429
    with pytest.raises(errors.GvidsError):
        sfx.search("waves")
    n = len(server.calls)
    with pytest.raises(errors.GvidsError) as e:
        sfx.search("drill")
    assert e.value.code == "sfx.search_exhausted" and len(server.calls) == n
    assert sfx.search("whoosh")["cached"]


def test_the_pick_is_the_shortest_long_enough_else_the_longest():
    rs = [{"id": "b", "url": "u", "license": "cc0", "duration": 3000},
          {"id": "a", "url": "u", "license": "by", "duration": 3000},
          {"id": "c", "url": "u", "license": "cc0", "duration": 9000},
          {"id": "d", "url": "u", "license": "by-nc", "duration": 2500},
          {"id": "e", "url": None, "license": "cc0", "duration": 2600}]
    assert sfx.pick(rs, 2.5)["id"] == "a"
    assert sfx.pick(rs, 20)["id"] == "c"
    assert sfx.pick([], 1) is None
    assert sfx.pick(_fix("whoosh")["results"], 1)["duration"] == 3155


def test_gain_is_measured_and_clamped():
    assert sfx.gain_db(-14.6, -30) == -15.4
    assert sfx.gain_db(-80, -30) == 20.0 and sfx.gain_db(-80, -30, 3) == 23.0


def test_the_measured_part_reads_its_own_loudness(tmp_path):
    f = sine(tmp_path / "s.wav", 3)
    lufs, length = sfx.measure(f, 1.0)
    assert -30 < lufs < -10 and abs(length - 1.0) < 0.1


def test_sfx_and_fx_lufs_are_v2_only(tmp_path):
    base = {"canvas": {}, "segments": [{"prompt": "x", "seconds": 4}]}
    for extra in ({"sfx": [{"query": "w", "at": 1}]}, {"mix": {"fx_lufs": -28}}):
        with pytest.raises(errors.GvidsError) as e:
            spec_mod.parse({"version": 1, **base, **extra}, tmp_path / "a.yaml")
        assert "sfx" not in e.value.message.split("known:")[-1] or "fx_lufs" in str(extra)
    s = spec_mod.parse({"version": 2, **base, "sfx": [{"query": " deep  whoosh ", "at": 1.5}],
                        "mix": {"fx_lufs": -28}}, tmp_path / "a.yaml")
    assert s.sfx[0].query == "deep whoosh" and s.sfx[0].seconds == 2.0 and s.mix.fx_lufs == -28


def test_a_v1_error_lists_the_same_known_fields(tmp_path):
    with pytest.raises(errors.GvidsError) as e:
        spec_mod.parse({"version": 1, "canvas": {}, "segments": [], "bogus": 1}, tmp_path / "a.yaml")
    assert "sfx" not in e.value.message


def test_a_timeline_without_effects_has_no_fx_key_and_no_fx_chain(tmp_path):
    clip = color_clip(tmp_path / "c.mp4", 2, tone=440)
    tl = tlm.Timeline(canvas=C, video=[tlm.VideoPart(clip, 0, 2)])
    assert "fx" not in tlm.to_dict(tl)
    argv = render.render(tl, tmp_path / "o.mp4", dry_run=True)["argv"]
    assert "[fx]" not in " ".join(argv)


def test_effects_mix_in_at_their_time_and_credits_list_only_what_played(tmp_path):
    from test_compose import rms
    clip = color_clip(tmp_path / "c.mp4", 4)
    boom = sine(tmp_path / "boom.wav", 3, f=200)
    lufs, _ = sfx.measure(boom, 1.0)
    tl = tlm.Timeline(canvas=C, video=[tlm.VideoPart(clip, 0, 4)], video_audio_lufs=None, fx=[
        tlm.FxItem(boom, 2.0, 1.0, sfx.gain_db(lufs, -30), '"Boom" by A is licensed under CC BY 4.0.'),
        tlm.FxItem(boom, 9.0, 1.0, 0.0, '"Late" by B is marked with CC0 1.0.')])  # after the end: not played
    r = render.render(tl, tmp_path / "f.mp4")
    assert abs(r["lufs"] - (-15)) < 1.0
    assert rms(Path(r["file"]), 0.2, 1.5) < -60 and rms(Path(r["file"]), 2.1, 0.7) > -40
    credits = Path(r["credits"]).read_text()
    assert "Boom" in credits and "Late" not in credits
    tl2 = tlm.Timeline(canvas=C, video=[tlm.VideoPart(clip, 0, 4)], video_audio_lufs=None)
    render.render(tl2, tmp_path / "f.mp4")
    assert not Path(r["credits"]).exists()  # the render without effects leaves no stale credits


V2 = """version: 2
canvas: {orientation: portrait, resolution: 720p}
key_image: {file: k.png}
segments:
  - {prompt: "the camera moves down", seconds: 4}
sfx:
  - {query: whoosh, at: 0.5, seconds: 1}
  - {query: nothing-like-this, at: 2, seconds: 1}
"""


def test_film_make_fetches_effects_first_and_a_missing_one_is_a_warning(tmp_path, monkeypatch, server):
    from PIL import Image

    from gvids import session
    Image.new("RGB", (90, 160)).save(tmp_path / "k.png")
    f = tmp_path / "f.film.yaml"
    f.write_text(V2)
    server.state["audio"] = (sine(tmp_path / "w.wav", 2)).read_bytes()
    opened = []
    monkeypatch.setattr(session, "async_playwright", lambda: opened.append(1) or (_ for _ in ()).throw(RuntimeError))
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    out = json.loads(r.output.strip().splitlines()[-1])  # the log lines come first
    assert opened == [] and out["error"] == "auth.signed_out"  # Vids comes after, at the sign-in check
    lk = json.loads((tmp_path / "f.film.lock.json").read_text())
    assert "sfx1" in lk and "sfx2" not in lk and lk["sfx1"]["attribution"]
    p = json.loads(CliRunner().invoke(cli.main, ["--json", "film", "plan", str(f)]).output.strip().splitlines()[-1])
    st = {s["name"]: s for s in p["steps"]}
    assert st["sfx1"]["status"] == "done" and st["sfx2"]["status"] == "pending" and "video_seconds" in p["budget"]
    assert all(s["submits"] == 0 for s in p["steps"] if s["kind"] == "sfx")


def test_sfx_phase_turns_only_sfx_errors_into_warnings(tmp_path, monkeypatch):
    from gvids.film import make
    from gvids.store import Store
    (tmp_path / "k.png").write_bytes(b"x")
    f = tmp_path / "f.film.yaml"
    f.write_text(V2)
    s = spec_mod.load(f)
    monkeypatch.setattr(sfx, "fetch", lambda q, sec: (_ for _ in ()).throw(
        errors.GvidsError("sfx.search_exhausted", "none left", exit_code=63)))
    ran, warn = make.sfx_phase(s, {}, Store(), log=lambda m: None)
    assert ran == [] and len(warn) == 2
    monkeypatch.setattr(sfx, "fetch", lambda q, sec: (_ for _ in ()).throw(RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        make.sfx_phase(s, {}, Store(), log=lambda m: None)


def test_sfx_search_command_reports_the_pick(server):
    r = CliRunner().invoke(cli.main, ["--json", "sfx", "search", "whoosh", "--seconds", "1"])
    d = json.loads(r.output)
    assert d["pick"]["duration"] == 3155 and not d["cached"] and d["searches_left"] == 7


# ---- M5 review, round 1
def test_a_film_without_effects_never_reads_the_key_image_to_compose(tmp_path, monkeypatch):
    from gvids.film import plan as plan_mod
    from gvids.film import to_timeline
    s = spec_mod.parse({"version": 2, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}]}, tmp_path / "a.yaml")
    monkeypatch.setattr(plan_mod, "steps_of", lambda spec: (_ for _ in ()).throw(AssertionError("read")))
    assert to_timeline._fx(s, {}) == []


def test_two_searches_of_the_same_words_at_once_spend_one(server, monkeypatch):
    import threading
    gate = threading.Barrier(2)
    real_get = server

    def get(url, timeout=30):
        import time
        time.sleep(0.3)  # long enough for the other search to reach the cache check
        return real_get(url, timeout)
    monkeypatch.setattr(sfx, "_get", get)
    out = []
    ts = [threading.Thread(target=lambda: (gate.wait(), out.append(sfx.search("whoosh")))) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(server.calls) == 1 and sorted(r["cached"] for r in out) == [False, True]


def test_a_reply_cut_short_is_an_sfx_error(monkeypatch):
    import http.client
    class Short:
        status, headers = 200, {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"{", 100)
    monkeypatch.setattr(sfx.urllib.request, "urlopen", lambda req, timeout=30: Short())
    with pytest.raises(errors.GvidsError) as e:
        sfx.search("whoosh")
    assert e.value.code == "sfx.unavailable"


def test_an_error_page_served_as_audio_is_not_kept(server, tmp_path):
    server.state["audio"] = b"<html>busy</html>"
    with pytest.raises(errors.GvidsError) as e:
        sfx.fetch("whoosh", 1)
    assert e.value.code == "sfx.unavailable" and not list(sfx._dir("audio").glob("*.mp3"))
    server.state["audio"] = sine(tmp_path / "ok.wav", 2).read_bytes()
    assert sfx.fetch("whoosh", 1)["lufs"] > -40  # downloaded again, the search from the cache
    assert sum("q=" in u for u in server.calls) == 1


def test_a_silent_sound_is_not_used(tmp_path):
    from test_compose import ff
    f = tmp_path / "silent.wav"
    ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "3", str(f))
    with pytest.raises(errors.GvidsError) as e:
        sfx.measure(f, 1)
    assert e.value.code == "sfx.unavailable"


def test_a_changed_cached_sound_is_left_out_of_the_film(tmp_path):
    from gvids import ops
    from gvids.film import to_timeline
    from gvids.film.plan import _key
    a = sine(tmp_path / "a.wav", 2)
    s = spec_mod.parse({"version": 2, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}],
                        "sfx": [{"query": "w", "at": 1}]}, tmp_path / "f.yaml")
    rec = {"input_key": _key("sfx", "w", 2.0), "file": str(a), "sha256": ops.sha256(a), "lufs": -20, "seconds": 2,
           "attribution": "A"}
    assert len(to_timeline._fx(s, {"sfx1": rec})) == 1
    sine(tmp_path / "a.wav", 2, f=880)  # another sound now under that name
    assert to_timeline._fx(s, {"sfx1": rec}) == []


def test_an_effect_that_starts_at_the_very_end_is_neither_mixed_nor_credited(tmp_path):
    clip = color_clip(tmp_path / "c.mp4", 4, tone=300)
    boom = sine(tmp_path / "b.wav", 2)
    tl = tlm.Timeline(canvas=C, video=[tlm.VideoPart(clip, 0, 4)], fx=[tlm.FxItem(boom, 3.9999, 1, 0, "Late")])
    r = render.render(tl, tmp_path / "f.mp4")
    assert "credits" not in r and "[fx]" not in " ".join(render.render(tl, tmp_path / "g.mp4", dry_run=True)["argv"])


def test_make_then_compose_keeps_every_effect_and_a_changed_cache_is_downloaded_again(server, tmp_path):
    from gvids.film import make, to_timeline
    from gvids.store import Store
    (tmp_path / "k.png").write_bytes(b"x")
    f = tmp_path / "f.film.yaml"
    f.write_text(V2.replace("nothing-like-this", "whoosh"))
    s = spec_mod.load(f)
    server.state["audio"] = sine(tmp_path / "w.wav", 2).read_bytes()
    lock: dict = {}
    ran, warn = make.sfx_phase(s, lock, Store(), log=lambda m: None)
    assert len(ran) == 2 and not warn and len(to_timeline._fx(s, lock)) == 2
    cached = Path(lock["sfx1"]["file"])
    sine(cached, 2, f=880)  # another sound now in the cache
    assert to_timeline.fx_missing(s, lock) == ["sfx1 (whoosh)", "sfx2 (whoosh)"]
    downloads = sum("q=" not in u for u in server.calls)
    make.sfx_phase(s, lock, Store(), log=lambda m: None)
    assert sum("q=" not in u for u in server.calls) == downloads + 1  # downloaded again, not reused
    assert len(to_timeline._fx(s, lock)) == 2 and sum("q=" in u for u in server.calls) == 1


# ---- M5 review, round 2
def test_a_cut_short_wav_with_a_good_header_is_not_kept(server, tmp_path):
    whole = sine(tmp_path / "w.wav", 2).read_bytes()
    server.state["audio"] = whole[:len(whole) // 3]
    with pytest.raises(errors.GvidsError):
        sfx.fetch("whoosh", 1)
    assert not [p for p in sfx._dir("audio").iterdir() if not p.name.startswith(".")]


def test_an_effect_after_the_end_is_not_even_opened(tmp_path):
    clip = color_clip(tmp_path / "c.mp4", 2, tone=300)
    tl = tlm.Timeline(canvas=C, video=[tlm.VideoPart(clip, 0, 2)],
                      fx=[tlm.FxItem(tmp_path / "gone.wav", 5, 1, 0, "Gone")])
    r = render.render(tl, tmp_path / "f.mp4")
    assert r["ok"] and "credits" not in r


def test_an_unreadable_cached_effect_is_left_out_with_a_warning(tmp_path):
    import os

    from gvids import ops
    from gvids.film import to_timeline
    from gvids.film.plan import sfx_key
    a = sine(tmp_path / "a.wav", 2)
    s = spec_mod.parse({"version": 2, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}],
                        "sfx": [{"query": "w", "at": 1}]}, tmp_path / "f.yaml")
    rec = {"input_key": sfx_key(s.sfx[0]), "file": str(a), "sha256": ops.sha256(a), "lufs": -20, "seconds": 2}
    os.chmod(a, 0)
    try:
        assert to_timeline.fx_missing(s, {"sfx1": rec}) == ["sfx1 (w)"]
    finally:
        os.chmod(a, 0o644)


def test_plan_counts_an_unreadable_cached_effect_as_still_to_fetch(tmp_path):
    import os

    from gvids import ops
    from gvids.film import plan as plan_mod
    from gvids.store import Store
    a = sine(tmp_path / "a.wav", 2)
    s = spec_mod.parse({"version": 2, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}],
                        "sfx": [{"query": "w", "at": 1}]}, tmp_path / "f.yaml")
    rec = {"input_key": plan_mod.sfx_key(s.sfx[0]), "file": str(a), "sha256": ops.sha256(a)}
    os.chmod(a, 0)
    try:
        p = plan_mod.plan(s, {"sfx1": rec}, Store())
    finally:
        os.chmod(a, 0o644)
    assert next(st for st in p.steps if st.name == "sfx1").status != "done"


def test_fetch_says_whether_the_sound_was_downloaded_now(server, tmp_path):
    server.state["audio"] = sine(tmp_path / "w.wav", 2).read_bytes()
    a = sfx.fetch("whoosh", 1)
    b = sfx.fetch("whoosh", 1)
    assert a["cached_download"] is False and b["cached_download"] is True and b["cached_search"] is True
