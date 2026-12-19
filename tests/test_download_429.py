"""A 429 on the media download is Google rate-limiting the account: a refusal (the profile cools, a batch
stops), never a transport error to retry at once; the charged attempt stays fetchable."""
from __future__ import annotations

import asyncio
import time

import pytest

from gvids import errors, ops, paths, session
from gvids.store import Store


def test_download_429_is_a_refusal_with_no_second_knock(monkeypatch, tmp_path):
    import urllib.error
    import urllib.request
    paths.profile_dir("a").mkdir(parents=True, exist_ok=True)
    s = session.Session("a")

    async def cookies(url):
        return {}
    monkeypatch.setattr(s, "cookies", cookies)

    class Opener:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", {}, None)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())

    class Ctx:
        class request:
            @staticmethod
            async def get(*a, **k):
                raise AssertionError("knocked again from the browser")
    s.ctx = Ctx()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s.download("https://example.invalid/v.mp4", tmp_path / "v.mp4"))
    assert e.value.code == "remote.refused"


def test_charged_attempt_hit_by_download_429_stays_fetchable(tmp_path):
    from test_ops import FakeSession
    st = Store()
    st.set_doc("default", "DOC")
    s = FakeSession(download_error=errors.refused("download", 429))
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_t2v(s, st, prompt="p", seconds=4, orientation="portrait", resolution="720p",
                                 out=tmp_path / "o.mp4"))
    row = st.attempt(e.value.detail["attempt"])
    assert e.value.code == "remote.refused" and e.value.charged == "yes"
    assert row["status"] == "fetch_pending" and row["url"] and row["charged"] == 4
    # the profile cools here, inside ops, so `film make` (which calls ops directly) cools it too; the CLI wrapper
    # sees "cooling" in the detail and does not count the same refusal twice
    from gvids import admission
    import time
    c = admission.cooling_status(st, "default")
    row = st.conn.execute("SELECT cooldown_until, refusals FROM admission WHERE profile='default'").fetchone()
    assert row["cooldown_until"] > time.time() and row["refusals"] == 1 and "cooling" in e.value.detail, c
    with pytest.raises(errors.GvidsError) as g:
        admission.gate(st, "default")
    assert g.value.exit_code == 10


def test_resolve_void_waits_for_whoever_holds_the_profile(tmp_path):
    """A paid attempt is never voided under a running fetch or make: they hold the profile's lease."""
    from click.testing import CliRunner

    from gvids import cli
    from gvids.profile_lease import ProfileLease
    from test_ops import FakeSession
    st = Store()
    st.set_doc("default", "DOC")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_t2v(FakeSession(download_error=errors.refused("download", 429)), st, prompt="p",
                                 seconds=4, orientation="portrait", resolution="720p", out=tmp_path / "o.mp4"))
    aid = e.value.detail["attempt"]
    paths.profile_dir("default").mkdir(parents=True, exist_ok=True)
    held = ProfileLease(paths.profile_dir("default"))
    assert held.try_acquire()
    try:
        r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    finally:
        held.release()
    assert r.exit_code == 11, r.output
    row = Store().attempt(aid)
    assert row["status"] == "fetch_pending" and row["url"] and row["charged"] == 4
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 0 and Store().attempt(aid)["status"] == "void"


def test_film_make_download_429_cools_and_the_next_step_is_held(tmp_path):
    """The film path calls ops directly (no CLI wrapper): the refusal still cools the profile and stops the film."""
    import time

    from gvids import admission
    from gvids.film import make
    from gvids.film import spec as spec_mod
    from test_ops import FakeSession
    f = tmp_path / "f.film.yaml"
    f.write_text("version: 1\ncanvas: {orientation: portrait, resolution: 720p}\nsegments:\n"
                 "  - {prompt: one, seconds: 4}\n  - {prompt: two, seconds: 4}\n")
    s = spec_mod.load(f)
    st = Store()
    st.set_doc("default", "DOC")
    st.set_canvas("DOC", "portrait")
    sess = FakeSession(download_error=errors.refused("download", 429))
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(make.make(s, {}, sess, st, yes=True, log=lambda m: None))
    assert e.value.code == "remote.refused" and sess.sent == 1  # the second segment was never sent
    row = st.conn.execute("SELECT cooldown_until, refusals FROM admission WHERE profile='default'").fetchone()
    assert row["cooldown_until"] > time.time() and row["refusals"] == 1
    with pytest.raises(errors.GvidsError) as g:
        admission.gate(st, "default")
    assert g.value.exit_code == 10


def test_resolve_void_is_refused_while_another_process_holds_the_profile(tmp_path):
    import subprocess
    import sys

    from click.testing import CliRunner

    from gvids import cli
    from test_ops import FakeSession
    st = Store()
    st.set_doc("default", "DOC")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_t2v(FakeSession(download_error=errors.refused("download", 429)), st, prompt="q",
                                 seconds=4, orientation="portrait", resolution="720p", out=tmp_path / "o.mp4"))
    aid = e.value.detail["attempt"]
    paths.profile_dir("default").mkdir(parents=True, exist_ok=True)
    ready = tmp_path / "ready"
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from pathlib import Path; from gvids import paths; "
        "from gvids.profile_lease import ProfileLease; "
        "l = ProfileLease(paths.profile_dir('default')); assert l.try_acquire(); "
        f"Path({str(ready)!r}).write_text('1'); time.sleep(30)")])
    try:
        for _ in range(200):
            if ready.exists():
                break
            time.sleep(0.05)
        assert ready.exists()
        r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    finally:
        holder.kill()
        holder.wait()
    assert r.exit_code == 11, r.output
    row = Store().attempt(aid)
    assert row["status"] == "fetch_pending" and row["url"] and row["charged"] == 4


def test_resolve_void_takes_the_lease_even_while_the_profile_folder_is_swapped(tmp_path):
    """`profiles import --refresh` moves the folder away for a moment while holding the lease: void still waits."""
    import shutil

    from click.testing import CliRunner

    from gvids import cli
    from gvids.profile_lease import ProfileLease
    from test_ops import FakeSession
    st = Store()
    st.set_doc("default", "DOC")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_t2v(FakeSession(download_error=errors.refused("download", 429)), st, prompt="r",
                                 seconds=4, orientation="portrait", resolution="720p", out=tmp_path / "o.mp4"))
    aid = e.value.detail["attempt"]
    d = paths.profile_dir("default")
    d.mkdir(parents=True, exist_ok=True)
    held = ProfileLease(d)
    assert held.try_acquire()
    shutil.move(str(d), str(tmp_path / "moved-away"))  # the refresh's gap: the folder is not there
    try:
        r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    finally:
        held.release()
    assert r.exit_code == 11, r.output
    assert Store().attempt(aid)["status"] == "fetch_pending"
