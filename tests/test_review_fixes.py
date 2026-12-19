"""Fixes from the whole-run review: refusals seen while opening Vids pages, giving up a paid result only when
said, the gflow check using the configured command, and the local Flow check never running gflowx."""
from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest
from click.testing import CliRunner

from gvids import cli, errors, paths, session
from gvids.store import Store


class Page:
    def __init__(self, status):
        self.status, self.url = status, "https://docs.google.com/videos/u/0/"

    async def goto(self, url, **kw):
        class R:
            pass
        r = R()
        r.status = self.status
        return r


def _sess(status):
    paths.profile_dir("default").mkdir(parents=True, exist_ok=True)
    s = session.Session("default")
    pg = Page(status)

    async def page():
        return pg
    s.page = page
    return s


@pytest.mark.parametrize("status", [403, 429])
def test_a_refused_page_load_is_a_refusal_not_an_editor_change(status):
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(_sess(status).new_doc("portrait"))
    assert e.value.code == "remote.refused" and e.value.detail["status"] == status


def test_film_make_cools_the_profile_when_vids_refuses_outside_ops(tmp_path, monkeypatch):
    from gvids.film import make
    f = tmp_path / "f.film.yaml"
    f.write_text("version: 1\ncanvas: {orientation: portrait, resolution: 720p}\nsegments:\n"
                 "  - {prompt: one, seconds: 4}\n")
    d = paths.profile_dir("default")
    (d / "Default").mkdir(parents=True, exist_ok=True)
    for f_ in (d / "Preferences", d / "Default" / "Preferences"):
        f_.write_text(json.dumps({"account_info": [{"email": "one" + chr(64) + "example.com"}]}))

    class S:
        def __init__(self, *a, **k):
            self.profile = "default"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def refused(*a, **k):
        raise errors.refused("new Vids doc", 429)
    monkeypatch.setattr(cli, "Session", S)
    monkeypatch.setattr(make, "make", refused)
    r = CliRunner().invoke(cli.main, ["--json", "film", "make", str(f), "-p", "default", "--yes"])
    assert r.exit_code == 10, r.output
    row = Store().conn.execute("SELECT cooldown_until, refusals FROM admission WHERE profile='default'").fetchone()
    assert row["cooldown_until"] > time.time() and row["refusals"] == 1


def test_voiding_a_paid_operation_needs_abandon_paid(tmp_path):
    st = Store()
    aid = st.reserve(profile="default", kind="omni_t2v", feature=1, input_key="k" * 20, params={"p": 1},
                     doc_id="DOC", quota_before=400)
    st.finish(aid, "fetch_pending", url="op:operations/x", charged=4)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 2 and "abandon-paid" in r.output and Store().attempt(aid)["status"] == "fetch_pending"
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void", "--abandon-paid"])
    assert r.exit_code == 0 and Store().attempt(aid)["status"] == "void"


def test_gflow_check_runs_the_configured_command(tmp_path, monkeypatch):
    from gvids.bridge import gflow
    fake = tmp_path / "g.py"
    fake.write_text("import sys; print('gflow-cli 9.9.9') if '--version' in sys.argv else sys.exit(3)")
    monkeypatch.setenv("GVIDS_GFLOW_CMD", f"{sys.executable} {fake}")
    d = gflow.detect()
    assert d["found"] and d["version"] == "9.9.9" and d["ok"]


def test_a_paid_operation_needs_abandon_paid_even_when_the_charge_is_only_said(tmp_path):
    st = Store()
    aid = st.reserve(profile="default", kind="omni_t2v", feature=1, input_key="m" * 20, params={"p": 2},
                     doc_id="DOC", quota_before=400)
    st.finish(aid, "fetch_pending", url="op:operations/y")  # charge not known yet
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void", "--charged", "4"])
    assert r.exit_code == 2 and "abandon-paid" in r.output and Store().attempt(aid)["status"] == "fetch_pending"


def test_the_paid_check_reads_the_row_under_the_lease(tmp_path, monkeypatch):
    """Read `reserved` first; a make turns it paid before the lease is free: void must still ask."""
    st = Store()
    aid = st.reserve(profile="default", kind="omni_t2v", feature=1, input_key="n" * 20, params={"p": 3},
                     doc_id="DOC", quota_before=400)
    from gvids.profile_lease import ProfileLease
    real = ProfileLease.try_acquire

    def acquire(self):
        Store().finish(aid, "fetch_pending", url="op:operations/z", charged=4)  # landed meanwhile
        return real(self)
    monkeypatch.setattr(ProfileLease, "try_acquire", acquire)
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 2 and "abandon-paid" in r.output and Store().attempt(aid)["status"] == "fetch_pending"


def test_an_operation_whose_charge_is_not_known_yet_needs_abandon_paid(tmp_path):
    st = Store()
    aid = st.reserve(profile="default", kind="avatar", feature=1, input_key="q" * 20, params={"p": 4},
                     doc_id="DOC", quota_before=400)
    st.finish(aid, "fetch_pending", url="op:operations/w")  # the handle landed, the charge did not
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 2 and "abandon-paid" in r.output and Store().attempt(aid)["status"] == "fetch_pending"
    st2 = Store()
    aid2 = st2.reserve(profile="default", kind="avatar", feature=1, input_key="r" * 20, params={"p": 5},
                       doc_id="DOC", quota_before=400)
    st2.finish(aid2, "fetch_pending", url="op:operations/v", charged=0)  # known free: no flag needed
    assert CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid2, "--void"]).exit_code == 0
