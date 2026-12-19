"""film.yaml v2: a key image made in Google Flow (the gflow bridge, stood in for here) before any Vids step."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gvids import cli, errors, session
from gvids.film import spec as spec_mod
from gvids.film.plan import plan
from gvids.store import Store
from test_gflow_bridge import FAKE, _fix  # noqa: F401  (the stand-in gflow)

V2 = """version: 2
canvas: {orientation: portrait, resolution: 720p}
key_image: {source: gflow, prompt: "a platform at dawn"}
segments:
  - {prompt: "the camera moves down", seconds: 4}
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    from gvids.bridge import gflow
    script = tmp_path / "fake_gflow.py"
    script.write_text(FAKE)
    cfg = tmp_path / "cfg.json"
    monkeypatch.setenv("GVIDS_GFLOW_CMD", f"python3 {script}")
    monkeypatch.setenv("FAKE_CFG", str(cfg))
    monkeypatch.setattr(gflow, "ARGV", None)

    def set_(**kw):
        cfg.write_text(json.dumps(kw))

    def calls():
        f = cfg.with_suffix(".calls")
        return f.read_text().splitlines() if f.exists() else []
    set_.calls = calls
    return set_


@pytest.fixture
def opened(monkeypatch):
    seen = []

    def no_browser():
        seen.append(1)
        raise RuntimeError("a Vids browser would open here")
    monkeypatch.setattr(session, "async_playwright", no_browser)
    return seen


def _film(tmp_path, text=V2):
    f = tmp_path / "f.film.yaml"
    f.write_text(text)
    return f


def test_v1_keeps_its_keys_and_plan():
    with pytest.raises(errors.GvidsError):
        spec_mod.parse({"version": 1, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}],
                        "key_image": {"source": "gflow", "prompt": "x"}}, Path("/tmp/a.yaml"))


@pytest.mark.parametrize("key,msg", [
    ({"source": "gflow", "file": "x.png"}, "no file"),
    ({"source": "gflow", "prompt": "x", "model": "nano-pro"}, "model"),
    ({"prompt": "x", "refs": ["a.png"]}, "source: gflow"),
    ({"source": "gflow", "prompt": "x", "refs": ["missing.png"]}, "not found"),
])
def test_v2_key_image_rules(tmp_path, key, msg):
    if key.get("file"):
        (tmp_path / "x.png").write_bytes(b"x")
    with pytest.raises(errors.GvidsError) as e:
        spec_mod.parse({"version": 2, "canvas": {}, "segments": [{"prompt": "x", "seconds": 4}], "key_image": key},
                       tmp_path / "a.yaml")
    assert msg in e.value.message


def test_v2_plan_prices_flow_apart_from_vids(tmp_path):
    s = spec_mod.load(_film(tmp_path))
    p = plan(s, {}, Store())
    assert p.steps[0].kind == "flow_image" and p.steps[0].cost == {} and p.steps[0].submits == 0
    assert "images" not in p.budget and p.to_dict()["flow"]["images"] == 1


def test_a_failed_flow_step_opens_no_vids_browser(fake, tmp_path, opened):
    fake(result=_fix("fail_transport_timeout_9"), rc=9)
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(_film(tmp_path)), "--yes"])
    assert r.exit_code == 64 and opened == [], r.output


def test_an_unknown_flow_step_stops_the_film_and_stays_locked(fake, tmp_path, opened):
    f = _film(tmp_path)
    fake(result=None, rc=0)
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    assert r.exit_code == 61 and opened == []
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    assert r.exit_code == 61 and "input.pending" in r.output and "--ok-file" in r.output and opened == []
    assert len(fake.calls()) == 1


def test_flow_runs_first_then_vids_and_a_rerun_does_not_remake_it(fake, tmp_path, opened):
    from PIL import Image
    d = _fix("ok_t2i")
    name = d["images"][0]["local_path"]
    f = _film(tmp_path)
    s = spec_mod.load(f)
    out = s.out_dir / "flow"
    out.mkdir(parents=True)
    Image.new("RGB", (153, 272)).save(out / name)  # a real portrait image where gflow says it saved one
    fake(result=d)
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    # Flow ran first; the Vids part then stops at the published sign-in check (no profile here)
    assert '"auth.signed_out"' in r.output and opened == [], r.output
    lk = json.loads(s.lock_path.read_text())
    assert lk["key_image"]["source"] == "gflow" and Path(lk["key_image"]["file"]).is_file()
    st = plan(s, lk, Store()).steps
    assert st[0].status == "done" and st[1].kind == "omni_i2v"
    CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    assert len(fake.calls()) == 1


def test_plan_counts_a_finished_flow_image_as_reusable(fake, tmp_path):
    from PIL import Image

    from gvids.bridge import gflow
    d = _fix("ok_t2i")
    name = d["images"][0]["local_path"]
    s = spec_mod.load(_film(tmp_path))
    out = tmp_path / "elsewhere"
    out.mkdir()
    Image.new("RGB", (153, 272)).save(out / name)
    fake(result=d)
    gflow.image(s.key_image.prompt, out=out, aspect=s.aspect)
    st = plan(s, {}, Store()).steps
    assert st[0].status == "reusable"


def test_version_true_still_reads_as_v1_and_v2_must_be_an_integer(tmp_path):
    base = {"canvas": {}, "segments": [{"prompt": "x", "seconds": 4}]}
    assert spec_mod.parse({"version": True, **base}, tmp_path / "a.yaml").key_image is None
    with pytest.raises(errors.GvidsError):
        spec_mod.parse({"version": 2.0, **base}, tmp_path / "a.yaml")


def test_plan_and_make_agree_when_one_of_the_flow_files_is_gone(fake, tmp_path, opened):
    from PIL import Image

    from gvids.bridge import gflow
    f = _film(tmp_path)
    s = spec_mod.load(f)
    out = s.out_dir / "flow"
    out.mkdir(parents=True)
    d = _fix("ok_t2i")
    first = d["images"][0]["local_path"]
    d["images"].append({**d["images"][0], "local_path": "second.png"})
    Image.new("RGB", (153, 272)).save(out / first)
    Image.new("RGB", (153, 272)).save(out / "second.png")
    fake(result=d)
    gflow.image(s.key_image.prompt, out=out, aspect=s.aspect)
    (out / "second.png").unlink()
    st = plan(s, {}, Store()).steps
    assert st[0].status == "reusable"  # the film uses the first image only
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "--yes"])
    assert len(fake.calls()) == 1 and '"auth.signed_out"' in r.output, r.output
    lk = json.loads(s.lock_path.read_text())
    assert lk["key_image"]["file"].endswith(first)


def test_a_reusable_key_image_that_vanishes_before_make_stops(fake, tmp_path, opened):
    import asyncio

    from PIL import Image

    from gvids.bridge import gflow
    from gvids.film import make
    s = spec_mod.load(_film(tmp_path))
    out = s.out_dir / "flow"
    out.mkdir(parents=True)
    d = _fix("ok_t2i")
    Image.new("RGB", (153, 272)).save(out / d["images"][0]["local_path"])
    fake(result=d)
    gflow.image(s.key_image.prompt, out=out, aspect=s.aspect)
    st = plan(s, {}, Store()).steps[0]
    assert st.status == "reusable"
    (out / d["images"][0]["local_path"]).unlink()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(make.flow_step(s, {}, st, Store(), log=lambda m: None))
    assert "plan" in e.value.next_action and len(fake.calls()) == 1


def test_ctrl_c_during_the_flow_step_ends_gflow_and_locks_the_input(tmp_path):
    import os
    import signal
    import subprocess
    import sys
    import time
    script = tmp_path / "fake_gflow.py"
    script.write_text(FAKE)
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"sleep": 60, "result": None}))
    f = _film(tmp_path)
    env = {**os.environ, "GVIDS_GFLOW_CMD": f"{sys.executable} {script}", "FAKE_CFG": str(cfg),
           "GVIDS_HOME": str(tmp_path / "home"), "GVIDS_GFLOWX": "/nonexistent"}
    cmd = [sys.executable, "-c", "from gvids.cli import main; main()", "--json", "film", "make", str(f), "--yes"]
    p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    calls = cfg.with_suffix(".calls")
    for _ in range(100):
        if calls.exists():
            break
        time.sleep(0.1)
    assert calls.exists()
    time.sleep(0.5)
    t0 = time.time()
    p.send_signal(signal.SIGINT)
    p.communicate(timeout=60)
    assert time.time() - t0 < 30
    ps = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout
    assert str(script) not in ps  # the stand-in and its group are gone
    rows = subprocess.run([sys.executable, "-c", "import json; from gvids.store import Store; "
                           "print(json.dumps([dict(r) for r in Store().conn.execute('select status, kind from attempts')]))"],
                          env=env, capture_output=True, text=True)
    assert json.loads(rows.stdout) == [{"status": "unknown", "kind": "flow_image"}], rows.stderr
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 61 and "input.pending" in r.stdout and "--ok-file" in r.stdout
    assert len(calls.read_text().splitlines()) == 1


def test_a_flow_image_needs_a_yes_even_with_no_vids_budget(fake, tmp_path, opened):
    fake(result=_fix("fail_bad_parameter"), rc=2)
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(_film(tmp_path))])
    assert r.exit_code != 0 and "flow_images" in r.output and fake.calls() == []


def test_a_key_image_that_changes_inside_the_vids_session_stops(tmp_path):
    import asyncio

    from gvids.film import make
    s = spec_mod.load(_film(tmp_path))
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(make.make(s, {}, object(), Store(), yes=True, log=lambda m: None))
    assert e.value.code == "film.flow_changed"
