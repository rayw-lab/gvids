"""Ledger, admission and paths: the parts that keep a single account from being charged twice or pushed too hard."""
from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import time
from pathlib import Path

import pytest

from gvids import admission, errors, paths
from gvids.file_integrity import clip_ok, matches_recorded_file, png_ok, wav_ok
from gvids.store import Store


@pytest.fixture
def st():
    s = Store()
    s.set_doc("default", "TEST_DOC")
    return s


def reserve(st, key="K", profile="default"):
    return st.reserve(profile=profile, kind="k", feature=1, input_key=key, params={}, doc_id="D", quota_before=1)


@pytest.mark.skipif(importlib.util.find_spec("gvids." + "local") is not None,
                    reason="maintainer checkout keeps its data apart; the published tree (CI) runs this")
def test_home_default_is_public_dir(monkeypatch):
    monkeypatch.delenv("GVIDS_HOME")
    assert paths.home().name == "gvids"
    assert paths.home().parent.name == "Application Support"


def test_home_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path / "x"))
    assert paths.home() == tmp_path / "x"


def test_chrome_missing_gives_fix(monkeypatch):
    monkeypatch.setattr(paths, "CHROME_CANDIDATES", ("/nonexistent/chrome",))
    with pytest.raises(errors.GvidsError) as e:
        paths.chrome_path()
    assert e.value.exit_code == 2 and "brew install" in e.value.next_action


def test_chrome_env_override(tmp_path, monkeypatch):
    f = tmp_path / "chrome"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    monkeypatch.setenv("GVIDS_CHROME", str(f))
    assert paths.chrome_path() == f


def test_db_is_owner_only(st):
    assert (st.path.stat().st_mode & 0o777) == 0o600


def test_reserve_is_atomic(st):
    reserve(st)
    with pytest.raises(errors.GvidsError) as e:
        Store(st.path).reserve(profile="other", kind="k", feature=1, input_key="K", params={}, doc_id="D",
                               quota_before=1)
    assert e.value.code == "input.pending" and e.value.exit_code == 61


@pytest.mark.parametrize("state", ["reserved", "unknown", "downloading", "fetch_pending"])
def test_unsettled_states_block_the_same_input(st, state):
    aid = reserve(st)
    st.finish(aid, state)
    with pytest.raises(errors.GvidsError) as e:
        reserve(st)
    assert e.value.code == "input.pending" and aid in e.value.next_action


@pytest.mark.parametrize("state", ["ok", "failed", "void"])
def test_settled_states_let_the_input_go_again(st, state):
    st.finish(reserve(st), state)
    reserve(st)


def test_fetch_pending_is_listed_as_unsettled(st):
    aid = reserve(st)
    st.finish(aid, "fetch_pending", url="op:x")
    assert [a["id"] for a in st.unsettled("default")] == [aid]


def test_refusal_cools_30_min_then_6_h_inside_two_hours(st):
    r1 = admission.record_refusal(st, "default", "403")
    assert r1["cooldown_s"] == admission.FIRST_COOLDOWN_S and not r1["repeat"]
    with pytest.raises(errors.GvidsError) as e:
        admission.gate(st, "default")
    assert e.value.code == "profile.cooling" and e.value.exit_code == 10 and "cooling --clear" in e.value.next_action
    r2 = admission.record_refusal(st, "default", "429")
    assert r2["cooldown_s"] == admission.REPEAT_COOLDOWN_S and r2["repeat"]


def test_cooling_blocks_reserve(st):
    admission.record_refusal(st, "default", "403")
    with pytest.raises(errors.GvidsError) as e:
        reserve(st)
    assert e.value.code == "profile.cooling"


def test_clear_cooling_lifts_it(st):
    admission.record_refusal(st, "default", "403")
    assert admission.cooling_status(st, "default")["cooling"]
    assert admission.clear_cooling(st, "default")
    admission.gate(st, "default")
    assert not admission.cooling_status(st, "default")["cooling"]
    assert not admission.clear_cooling(st, "default")


def test_cooling_of_one_profile_does_not_stop_another(st):
    admission.record_refusal(st, "default", "403")
    admission.record_refusal(st, "default", "403")
    admission.gate(st, "work")  # no machine-wide stop: each account cools on its own


def test_same_profile_gap(st, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(admission.time, "time", lambda: clock[0])
    monkeypatch.setattr(admission, "GLOBAL_GAP_S", 0)
    admission.mark_done(st, "default")

    async def tick(s):
        clock[0] += s
    monkeypatch.setattr(admission.asyncio, "sleep", tick)
    asyncio.run(admission.wait_launch(st, "default"))
    assert clock[0] - 1000.0 >= admission.PROFILE_GAP_S - 0.01


def test_hourly_cap_waits_for_the_oldest_to_age_out(st, monkeypatch):
    clock = [10_000.0]
    monkeypatch.setattr(admission.time, "time", lambda: clock[0])
    monkeypatch.setattr(admission, "GLOBAL_GAP_S", 0)
    monkeypatch.setattr(admission, "PROFILE_GAP_S", 0)
    with st.tx() as c:
        for i in range(admission.MAX_SUBMITS_PER_HOUR):
            c.execute("INSERT INTO attempts(id, created_at, profile, kind, input_key, params, status) "
                      "VALUES(?,?,?,?,?,?,?)", (f"a{i}", clock[0] - 3000 + i, "default", "k", f"K{i}", "{}", "ok"))

    async def tick(s):
        clock[0] += s
    monkeypatch.setattr(admission.asyncio, "sleep", tick)
    asyncio.run(admission.wait_launch(st, "default"))
    assert clock[0] >= 10_000.0 + 600 - 0.01  # oldest was 3000 s ago: 600 s left in its hour


def test_launch_under_the_cap_does_not_wait(st, monkeypatch):
    slept = []

    async def tick(s):
        slept.append(s)
    monkeypatch.setattr(admission.asyncio, "sleep", tick)
    asyncio.run(admission.wait_launch(st, "default"))
    assert slept == []


def test_admitted_refuses_a_cooling_profile(st):
    admission.record_refusal(st, "default", "403")

    async def go():
        async with admission.admitted(st, "default"):
            pass
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(go())
    assert e.value.code == "profile.cooling"


def test_a_refusal_waits_while_a_send_is_admitted(st):
    seen = []

    async def go():
        async with admission.admitted(st, "default"):
            other = sqlite3.connect(st.path, isolation_level=None, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                seen.append("committed")
                other.execute("ROLLBACK")
            except sqlite3.OperationalError:
                seen.append("waited")
            finally:
                other.close()
    asyncio.run(go())
    assert seen == ["waited"]


def test_cache_quota_roundtrip(st):
    class Q:
        def __init__(self, b, r):
            self.b, self.r = b, r

        def to_dict(self):
            return {"bucket": self.b, "remaining": self.r}
    admission.cache_quota(st, "default", [Q(36, 120), Q(39, 3)])
    assert admission.cached_remaining(st, "default") == 120
    assert admission.cached_remaining(st, "default", 39) == 3
    assert admission.cached_remaining(st, "nobody") is None


def test_holds_expire(st, monkeypatch):
    st.set_hold("batch:x", 60, "test")
    assert st.hold("batch:x")["why"] == "test"
    real = time.time
    monkeypatch.setattr("gvids.store.time.time", lambda: real() + 61)
    assert st.hold("batch:x") is None


def test_newer_schema_is_refused(tmp_path):
    p = tmp_path / "future.db"
    c = sqlite3.connect(p)
    c.execute("PRAGMA user_version=99")
    c.close()
    with pytest.raises(errors.GvidsError) as e:
        Store(p)
    assert e.value.code == "data.store"


MP4 = (16).to_bytes(4, "big") + b"ftyp" + b"\0" * 8 + (24).to_bytes(4, "big") + b"moov" + b"\0" * 16 \
    + (40).to_bytes(4, "big") + b"mdat" + b"\0" * 32


def test_file_checks(tmp_path):
    f = tmp_path / "a.mp4"
    f.write_bytes(MP4)
    assert clip_ok(f)
    f.write_bytes(MP4[:-5])
    assert not clip_ok(f)
    f.write_bytes(b"<!doctype html><html>sign in</html>")
    assert not clip_ok(f)
    w = tmp_path / "a.wav"
    data = b"\0" * 8
    body = b"WAVE" + b"fmt " + (16).to_bytes(4, "little") + b"\0" * 16 + b"data" + len(data).to_bytes(4, "little") + data
    w.write_bytes(b"RIFF" + len(body).to_bytes(4, "little") + body)
    assert wav_ok(w)
    w.write_bytes(w.read_bytes()[:-3])
    assert not wav_ok(w)
    p = tmp_path / "a.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 20 + b"\0\0\0\0IEND\xaeB`\x82")
    assert png_ok(p)
    import hashlib
    assert matches_recorded_file(f, sha256=hashlib.sha256(f.read_bytes()).hexdigest())
    assert not matches_recorded_file(Path(tmp_path / "missing"), sha256="00")
