"""The gflow bridge, offline: a stand-in `gflow` replays redacted real results (tests/fixtures/gflow) and the
five outcome classes are checked against the ledger."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from gvids import cli, errors, paths
from gvids.bridge import gflow
from gvids.store import Store

FIX = Path(__file__).parent / "fixtures" / "gflow"

FAKE = r'''
import json, os, sys, time
from pathlib import Path
cfg = json.loads(Path(os.environ["FAKE_CFG"]).read_text())
log = Path(os.environ["FAKE_CFG"]).with_suffix(".calls")
with open(log, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
time.sleep(cfg.get("sleep", 0))
res = cfg.get("result")
out = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else Path(".")
for name in cfg.get("write", []):
    (out / name).write_bytes(b"\x89PNG fake")
sys.stderr.write("some progress on stderr, " + "x" + chr(64) + "example.com https://example.com/signed?sig=1\n")
if cfg.get("prefix"):
    print(cfg["prefix"])
if res is not None:
    print(res if isinstance(res, str) else json.dumps(res), flush=True)
time.sleep(cfg.get("sleep_after", 0))
sys.exit(cfg.get("rc", 0))
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_gflow.py"
    script.write_text(FAKE)
    cfg = tmp_path / "cfg.json"
    monkeypatch.setenv("GVIDS_GFLOW_CMD", f"{sys.executable} {script}")
    monkeypatch.setenv("FAKE_CFG", str(cfg))
    monkeypatch.setattr(gflow, "ARGV", None)
    monkeypatch.setattr(gflow, "PROFILE_OF", None)

    def set_(**kw):
        cfg.write_text(json.dumps(kw))

    def calls():
        f = cfg.with_suffix(".calls")
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
    set_.calls = calls
    return set_


def _fix(name):
    return json.loads((FIX / f"{name}.json").read_text())


def _ok(name="ok_t2i"):
    d = _fix(name)
    return d, [im["local_path"] for im in d["images"]]


def _row(aid):
    return Store().attempt(aid)


def test_ok_lands_a_row_and_the_same_input_is_reused(fake, tmp_path):
    d, names = _ok()
    fake(result=d, write=names, prefix="[gate] a wrapper's line before the JSON")
    out = tmp_path / "out"
    r = gflow.image("a platform", out=out)
    assert Path(r["file"]).is_file() and r["width"] == 1530 and r["height"] == 2720 and not r["reused"]
    row = _row(r["attempt"])
    assert row["status"] == "ok" and row["charged"] == 0 and row["kind"] == "flow_image"
    assert row["profile"] == gflow.FLOW_PROFILE
    again = gflow.image("a platform", out=out)
    assert again["reused"] and again["attempt"] == r["attempt"] and len(fake.calls()) == 1
    args = fake.calls()[0]
    assert args[:2] == ["image", "t2i"] and "--model" in args and args[args.index("--model") + 1] == "nano3"


def test_stderr_goes_only_to_a_redacted_private_log(fake, tmp_path):
    d, names = _ok()
    fake(result=d, write=names)
    r = gflow.image("a platform", out=tmp_path / "out")
    log = (paths.debug_dir() / f"flow-{r['attempt']}.log").read_text()
    assert "x" + chr(64) + "example.com" not in log and "sig=1" not in log and "<email>" in log


def test_two_refs_go_as_small_jpegs(fake, tmp_path):
    from PIL import Image
    refs = []
    for i in range(2):
        p = tmp_path / f"big{i}.png"
        Image.new("RGB", (3000, 2000), (i * 90, 20, 40)).save(p)
        refs.append(p)
    d, names = _ok("ok_i2i_two_refs")
    fake(result=d, write=names)
    gflow.image("same platform at night", out=tmp_path / "out", refs=refs)
    args = fake.calls()[0]
    assert args[:2] == ["image", "i2i"]
    sent = [Path(args[i + 1]) for i, a in enumerate(args) if a == "--ref"]
    assert len(sent) == 2
    for s in sent:
        with Image.open(s) as im:
            assert im.format == "JPEG" and max(im.size) <= gflow.REF_LONG_SIDE


def test_three_refs_are_refused_before_anything_is_sent(fake, tmp_path):
    refs = [tmp_path / f"r{i}.png" for i in range(3)]
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out", refs=refs)
    assert e.value.exit_code == 2 and fake.calls() == [] and Store().attempts() == []


def test_partial_keeps_the_saved_images(fake, tmp_path):
    d, names = _ok()
    d["status"] = "partial"
    fake(result=d, write=names, rc=80)
    r = gflow.image("a platform", out=tmp_path / "out")
    assert r["warning"].startswith("partial") and _row(r["attempt"])["status"] == "ok"


@pytest.mark.parametrize("name,exit_code", [
    ("fail_transport_timeout_9", 64),
    ("fail_upscale_unavailable_22", 64),
    ("fail_bad_parameter", 2),
])
def test_structured_failures_settle_the_row_and_free_the_input(fake, tmp_path, name, exit_code):
    fake(result=_fix(name), rc=_fix(name)["error"]["exit_code"])
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.code.startswith("flow.") and e.value.exit_code == exit_code and e.value.charged == "no"
    assert _row(e.value.detail["attempt"])["status"] == "failed"
    with pytest.raises(errors.GvidsError) as again:  # not pending: the same input may be sent again
        gflow.image("x", out=tmp_path / "out")
    assert again.value.code != "input.pending" and len(fake.calls()) == 2


def test_the_upload_timeout_locks_the_input_until_checked(fake, tmp_path):
    fake(result=_fix("fail_upload_rejected_27"), rc=27)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61 and "--ok-file" in e.value.next_action and len(fake.calls()) == 1
    aid = e.value.detail["attempt"]
    with pytest.raises(errors.GvidsError) as again:
        gflow.image("x", out=tmp_path / "out")
    assert again.value.code == "input.pending" and len(fake.calls()) == 1
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 0 and _row(aid)["status"] == "void"


def test_another_account_does_not_get_round_a_pending_input(fake, tmp_path):
    fake(result=None, rc=0)
    with pytest.raises(errors.GvidsError):
        gflow.image("x", out=tmp_path / "out")
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out", profile="other")
    assert e.value.code == "input.pending" and len(fake.calls()) == 1


@pytest.mark.parametrize("rc", [10, 47])
def test_a_stop_exit_without_a_result_is_unknown_not_failed(fake, tmp_path, rc):
    fake(result="{broken", rc=rc, write=["x.png"])
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61 and _row(e.value.detail["attempt"])["status"] == "unknown"


def test_a_result_printed_before_a_timeout_still_settles(fake, tmp_path):
    d, names = _ok()
    fake(result=d, write=names, sleep_after=30)
    r = gflow.image("a platform", out=tmp_path / "out", timeout=2)
    assert Path(r["file"]).is_file() and _row(r["attempt"])["status"] == "ok"


def test_resolve_ok_file_settles_a_made_image(fake, tmp_path):
    fake(result=None, rc=0)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    img = tmp_path / "found.png"
    img.write_bytes(b"\x89PNG found")
    aid = e.value.detail["attempt"]
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--ok-file", str(img)])
    assert r.exit_code == 0, r.output
    assert _row(aid)["status"] == "ok" and _row(aid)["sha256"]
    again = gflow.image("x", out=tmp_path / "out")
    assert again["reused"] and again["file"] == str(img.resolve()) and len(fake.calls()) == 1


def test_partial_keeps_every_saved_file_for_reuse(fake, tmp_path):
    d, names = _ok()
    d["images"] = [dict(d["images"][0]), dict(d["images"][0], local_path="second.png"),
                   dict(d["images"][0], local_path="missing.png")]
    d["status"] = "partial"
    fake(result=d, write=names + ["second.png"], rc=80)
    r = gflow.image("a platform", out=tmp_path / "out")
    assert len(r["files"]) == 2 and r["warning"]
    again = gflow.image("a platform", out=tmp_path / "out")
    assert again["reused"] and again["files"] == r["files"]


def test_a_malformed_result_is_unknown_not_left_reserved(fake, tmp_path):
    fake(result={"status": "fail", "error": "not an object"}, rc=1)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61 and _row(e.value.detail["attempt"])["status"] == "unknown"


def test_charged_yes_is_kept(fake, tmp_path):
    d = _fix("fail_transport_timeout_9")
    d["error"]["charged"] = "yes"
    fake(result=d, rc=9)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.charged == "yes" and _row(e.value.detail["attempt"])["charged"] == 1


def test_flow_rows_are_not_vids_submits_even_under_the_same_name(fake, tmp_path):
    d, names = _ok()
    fake(result=d, write=names)
    gflow.image("a platform", out=tmp_path / "out")
    assert Store().submits_since(gflow.FLOW_PROFILE, 0) == 0


def test_http_urls_are_redacted_too():
    assert "sig" not in gflow._redact("see HTTP://Example.com/a?sig=1 and http://x.y/z")


def test_a_failure_without_its_own_exit_code_uses_the_process_exit(fake, tmp_path):
    d = _fix("fail_host_migrated_36")
    d["error"].pop("exit_code", None)
    fake(result=d, rc=36)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 64 and e.value.detail["gflow_exit"] == 36


@pytest.mark.parametrize("rc", [10, 41, 43, 47])
def test_stop_exits_say_send_nothing_more(fake, tmp_path, rc):
    d = _fix("fail_transport_timeout_9")
    d["error"]["exit_code"] = rc
    fake(result=d, rc=rc)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 63 and e.value.code != "remote.refused"
    assert Store().admission_row(gflow.FLOW_PROFILE)["refusals"] == 0  # never counted as a Vids refusal


@pytest.mark.parametrize("rc", [41, 43])
def test_a_wrapper_that_stops_before_sending_leaves_no_lock(fake, tmp_path, rc):
    fake(result=None, rc=rc)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.code == "flow.stopped" and e.value.exit_code == 63 and e.value.charged == "no"
    assert _row(e.value.detail["attempt"])["status"] == "failed"


@pytest.mark.parametrize("cfg", [
    {"result": None, "rc": 0},                                     # nothing printed
    {"result": "{not json", "rc": 1},                              # broken JSON
    {"result": None, "rc": -9},                                    # killed
    {"result": "OK_NO_FILE", "rc": 0},                             # ok, but no file on disk
    {"result": "MAYBE", "rc": 9},                                  # gflow says charged: maybe
])
def test_unknown_outcomes_lock_the_input(fake, tmp_path, cfg):
    if cfg["result"] == "OK_NO_FILE":
        cfg["result"] = _ok()[0]
    if cfg["result"] == "MAYBE":
        d = _fix("fail_transport_timeout_9")
        d["error"]["charged"] = "maybe"
        cfg["result"] = d
    if cfg["rc"] == -9:
        cfg = {"result": None, "rc": 0, "sleep": 0}
        fake(**cfg)
        orig = gflow.subprocess.Popen

        class Killed(orig):
            @property
            def returncode(self):
                return -9

            @returncode.setter
            def returncode(self, v):
                pass
        gflow.subprocess.Popen = Killed
        try:
            with pytest.raises(errors.GvidsError) as e:
                gflow.image("x", out=tmp_path / "out")
        finally:
            gflow.subprocess.Popen = orig
    else:
        fake(**cfg)
        with pytest.raises(errors.GvidsError) as e:
            gflow.image("x", out=tmp_path / "out")
    assert e.value.code == "flow.unknown" and e.value.exit_code == 61 and e.value.charged == "unknown"
    assert _row(e.value.detail["attempt"])["status"] == "unknown"
    with pytest.raises(errors.GvidsError) as again:
        gflow.image("x", out=tmp_path / "out")
    assert again.value.code == "input.pending"


def test_a_timeout_kills_only_its_own_process_and_locks_the_input(fake, tmp_path):
    fake(result=None, sleep=30)
    t0 = time.time()
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out", timeout=1)
    assert time.time() - t0 < 15 and e.value.code == "flow.unknown"
    assert _row(e.value.detail["attempt"])["status"] == "unknown"


def test_a_vids_machine_stop_does_not_hold_flow_back(fake, tmp_path):
    from gvids import admission
    st = Store()
    with st.tx() as c:
        c.execute("INSERT INTO holds(name, until, why) VALUES(?,?,?)", (admission.MACHINE_HOLD, time.time() + 600,
                                                                       "test"))
    d, names = _ok()
    fake(result=d, write=names)
    assert gflow.image("a platform", out=tmp_path / "out")["file"]


def test_jobs_fetch_does_not_open_vids_for_a_flow_row(fake, tmp_path, monkeypatch):
    from gvids import session
    fake(result=None, rc=0)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")

    def boom(*a, **k):
        raise AssertionError("a browser would open")
    monkeypatch.setattr(session, "async_playwright", boom)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "fetch", e.value.detail["attempt"]])
    assert r.exit_code == 2 and "Flow image" in r.output


def test_parse_finds_the_result_among_other_lines():
    d = {"status": "ok", "images": []}
    assert gflow.parse("[gate] waiting 0 s\n" + json.dumps(d) + "\n") == d
    assert gflow.parse("noise\n" + json.dumps(d, indent=1)) == d
    assert gflow.parse('{"other": 1}\nnothing') is None


def test_detect_reads_the_version(monkeypatch):
    monkeypatch.setattr(gflow.shutil, "which", lambda n: None)
    assert gflow.detect()["found"] is False

    class R:
        stdout = "gflow, version 0.118.9.post1\n"
    monkeypatch.setattr(gflow.shutil, "which", lambda n: "/x/gflow")
    monkeypatch.setattr(gflow.subprocess, "run", lambda *a, **k: R)
    assert gflow.detect()["ok"] is False
    R.stdout = "gflow, version 0.119.0.post2026121802\n"
    assert gflow.detect() == {"ok": True, "found": True, "version": "0.119.0", "fix": ""}


# ---------------------------------------------------------------- second review
@pytest.mark.parametrize("rc", [41, 43])
def test_broken_json_with_a_stop_exit_stays_locked(fake, tmp_path, rc):
    fake(result='{"status": "ok", "images": [', rc=rc, write=["x.png"])
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61
    with pytest.raises(errors.GvidsError) as again:
        gflow.image("x", out=tmp_path / "out")
    assert again.value.code == "input.pending" and len(fake.calls()) == 1


def test_exit_27_stays_locked_whatever_next_action_says(fake, tmp_path):
    d = _fix("fail_upload_rejected_27")
    d["error"]["next_action"] = "retry"
    fake(result=d, rc=27)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61


def test_flow_rows_do_not_fill_a_same_named_vids_profiles_hourly_cap(tmp_path):
    import asyncio

    from gvids import admission
    st = Store()
    for i in range(admission.MAX_SUBMITS_PER_HOUR + 1):
        aid = st.reserve(profile=gflow.FLOW_PROFILE, kind=gflow.KIND, feature=None, input_key=f"k{i}",
                         params={}, doc_id=None, quota_before=None, hold=True)
        st.finish(aid, "unknown")
    t0 = time.time()
    asyncio.run(asyncio.wait_for(admission.wait_launch(st, gflow.FLOW_PROFILE), 5))
    assert time.time() - t0 < 5 and st.unsettled(gflow.FLOW_PROFILE) == []


def test_a_hand_settlement_is_not_overwritten_by_a_late_failure(fake, tmp_path):
    img = tmp_path / "found.png"
    img.write_bytes(b"\x89PNG found")
    d = _fix("fail_transport_timeout_9")

    def resolve_meanwhile():
        aid = Store().unsettled()[0]["id"]
        r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--ok-file", str(img)])
        assert r.exit_code == 0, r.output
        return aid
    orig = gflow.parse

    def parse_after_resolving(text):
        parse_after_resolving.aid = resolve_meanwhile()
        return orig(text)
    fake(result=d, rc=9)
    gflow.parse = parse_after_resolving
    try:
        with pytest.raises(errors.GvidsError):
            gflow.image("x", out=tmp_path / "out")
    finally:
        gflow.parse = orig
    assert _row(parse_after_resolving.aid)["status"] == "ok"
    assert gflow.image("x", out=tmp_path / "out")["reused"]


def test_an_explicit_command_wins_over_a_wrapper_hook(monkeypatch):
    monkeypatch.setattr(gflow, "ARGV", lambda a, p: ["wrapper", *a])
    monkeypatch.setenv("GVIDS_GFLOW_CMD", "my-gflow")
    assert gflow.argv(["image"], None) == ["my-gflow", "image"]
    monkeypatch.delenv("GVIDS_GFLOW_CMD")
    assert gflow.argv(["image"], None) == ["wrapper", "image"]


def test_ctrl_c_stops_gflow_and_leaves_the_row_unknown(fake, tmp_path, monkeypatch):
    fake(result=None, sleep=30)
    started = []
    orig = gflow.subprocess.Popen

    class Interrupted(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            started.append(self)

        def communicate(self, *a, **k):
            if k.get("timeout") and k["timeout"] > 20:
                raise KeyboardInterrupt
            return super().communicate(*a, **k)
    monkeypatch.setattr(gflow.subprocess, "Popen", Interrupted)
    with pytest.raises(KeyboardInterrupt):
        gflow.image("x", out=tmp_path / "out")
    assert started[0].poll() is not None  # the child is gone
    assert Store().unsettled()[0]["status"] == "unknown"


def test_tests_never_reach_a_real_gflow():
    import os
    assert os.environ["GVIDS_GFLOW_CMD"] == "false" and gflow.argv(["image"], None)[0] == "false"


# ---------------------------------------------------------------- last review
@pytest.mark.parametrize("out", ['"status": "ok"}', "garbage"])
def test_any_output_with_a_stop_exit_stays_locked(fake, tmp_path, out):
    fake(result=out, rc=41, write=["x.png"])
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.exit_code == 61


def test_a_known_wrapper_line_alone_is_still_a_stop(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(gflow, "NOISE", r"\[gate\] ")
    fake(result=None, prefix="[gate] queued 0 s", rc=43)
    with pytest.raises(errors.GvidsError) as e:
        gflow.image("x", out=tmp_path / "out")
    assert e.value.code == "flow.stopped"


def test_void_does_not_overwrite_a_result_that_landed_meanwhile(fake, tmp_path, monkeypatch):
    d, names = _ok()
    fake(result=d, write=names)
    r = gflow.image("a platform", out=tmp_path / "out")
    st = Store()
    with st.tx() as c:  # as `--void` read it: still unknown, before the bridge settled it
        c.execute("UPDATE attempts SET status='unknown' WHERE id=?", (r["attempt"],))
    real_attempt = Store.attempt

    def stale_then_settle(self, aid):
        a = real_attempt(self, aid)
        with self.tx() as c:
            c.execute("UPDATE attempts SET status='ok' WHERE id=?", (aid,))
        return a
    monkeypatch.setattr(Store, "attempt", stale_then_settle)
    res = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", r["attempt"], "--void"])
    monkeypatch.setattr(Store, "attempt", real_attempt)
    assert res.exit_code == 2 and _row(r["attempt"])["status"] == "ok"


def test_a_fresh_reserved_flow_row_is_not_voided(fake, tmp_path):
    st = Store()
    aid = st.reserve(profile=gflow.FLOW_PROFILE, kind=gflow.KIND, feature=None, input_key="k", params={},
                     doc_id=None, quota_before=None, hold=True)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 2 and _row(aid)["status"] == "reserved"


def test_a_timeout_also_ends_a_child_that_ignores_term(tmp_path, monkeypatch):
    import os
    import signal as sig
    script = tmp_path / "leader.py"
    pidf = tmp_path / "child.pid"
    script.write_text(
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pidf)!r}, 'w').write(str(c.pid))\n"
        "time.sleep(60)\n")
    monkeypatch.setenv("GVIDS_GFLOW_CMD", f"{sys.executable} {script}")
    monkeypatch.setattr(gflow, "ARGV", None)
    with pytest.raises(errors.GvidsError):
        gflow.image("x", out=tmp_path / "out", timeout=2)
    child = int(pidf.read_text())
    time.sleep(0.5)
    try:
        os.kill(child, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    if alive:
        os.kill(child, sig.SIGKILL)
    assert not alive
