"""Offline fault tests for the money paths: no browser, no Google, a fake Session (ported from the private
suite: account rotation, the global breaker and watermark removal are not in gvids, so their cases are gone)."""
import asyncio
import os
import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from gvids import admission, errors, ops, wire
from gvids.store import Store

MP4 = (16).to_bytes(4, "big") + b"ftyp" + b"\0" * 8 + (24).to_bytes(4, "big") + b"moov" + b"\0" * 16 \
    + (40).to_bytes(4, "big") + b"mdat" + b"\0" * 32
GOOD = ('[[[[[null,null,null,null,null,null,[null,null,null,null,["k","bard_storage","temp_data","lookup_temp_data",'
        '"https://contribution-rt.usercontent.google.com/download?c=X\\u0026filename=video.mp4",720,1280,["4",1]]]]]]],'
        '[[null,["500",null,"96",1,null,null,["1798790400"],0],"4",[9],1,26,36]]]')


class FakeSession:
    def __init__(self, profile="default", reply=GOOD, download_error=None):
        self.profile, self.reply, self.download_error, self.sent = profile, reply, download_error, 0
        self.bodies = []

    async def quota(self, feature, tag=1189):
        return [wire.Quota(36, "video_seconds", 500, 100, 400, False, None)]

    async def genai(self, method, body, timeout_s=60):
        self.sent += 1
        self.bodies.append(body)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    async def download(self, url, dest, check="mp4"):
        if self.download_error:
            raise self.download_error
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(MP4)
        return dest


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    s = Store()
    for p in ("default", "alt", "third"):
        s.set_doc(p, "DOC")
    return s


def t2v(sess, st, tmp_path, **kw):
    args = dict(prompt="a drop", seconds=4, orientation="portrait", resolution="720p", out=tmp_path / "o.mp4")
    args.update(kw)
    return asyncio.run(ops.omni_t2v(sess, st, **args))


def status(st):
    return [a["status"] for a in st.attempts(50)]


def test_happy_path_and_reuse_delivers_to_new_path(st, tmp_path):
    s = FakeSession()
    r = t2v(s, st, tmp_path)
    assert r["ok"] and r["charged_seconds"] == 4 and status(st) == ["ok"]
    assert st.attempt(r["attempt"])["url"] is None
    r2 = t2v(s, st, tmp_path, out=tmp_path / "copy.mp4")
    assert r2["reused"] and (tmp_path / "copy.mp4").read_bytes() == MP4 and s.sent == 1
    r3 = t2v(s, st, tmp_path, take=2)  # a second candidate is a new submit
    assert not r3.get("reused") and s.sent == 2


@pytest.mark.parametrize("exc", [asyncio.TimeoutError(), errors.server_error("genai/generate", 503), ValueError("parse")])
def test_unknown_outcome_blocks_resend_even_with_force(st, tmp_path, exc):
    s = FakeSession(reply=exc)
    with pytest.raises(errors.GvidsError) as e:
        t2v(s, st, tmp_path)
    assert e.value.exit_code == 61 and e.value.charged == "unknown" and status(st) == ["unknown"]
    s.reply = GOOD
    for force in (False, True):
        with pytest.raises(errors.GvidsError) as e2:
            t2v(s, st, tmp_path, force=force)
        assert e2.value.code == "input.pending"
    assert s.sent == 1


def test_server_error_does_not_cool_the_profile(st, tmp_path):
    with pytest.raises(errors.GvidsError):
        t2v(FakeSession(reply=errors.server_error("genai/generate", 500)), st, tmp_path)
    admission.gate(st, "default")  # no cooldown, no breaker


def test_refusal_is_not_charged_and_cools(st, tmp_path):
    with pytest.raises(errors.GvidsError) as e:
        t2v(FakeSession(reply=errors.refused("genai/generate", 403)), st, tmp_path)
    assert e.value.exit_code == 10 and st.attempts(1)[0]["charged"] == 0 and status(st) == ["failed"]
    with pytest.raises(errors.GvidsError) as c:
        admission.gate(st, "default")
    assert c.value.code == "profile.cooling"
    with pytest.raises(errors.GvidsError) as c2:  # a pinned resend is gated before anything is sent
        t2v(FakeSession(), st, tmp_path)
    assert c2.value.code == "profile.cooling"


def test_no_media_and_no_quota_reading_is_unknown_not_free(st, tmp_path):
    with pytest.raises(errors.GvidsError) as e:
        t2v(FakeSession(reply='[["nothing here"]]'), st, tmp_path)
    assert e.value.exit_code == 61 and status(st) == ["unknown"]


def test_any_download_failure_parks_as_fetch_pending(st, tmp_path):
    s = FakeSession(download_error=ConnectionResetError())
    with pytest.raises(errors.GvidsError) as e:
        t2v(s, st, tmp_path)
    a = st.attempts(1)[0]
    assert e.value.charged == "yes" and a["status"] == "fetch_pending" and a["url"]
    with pytest.raises(errors.GvidsError) as e2:
        t2v(FakeSession(), st, tmp_path)
    assert e2.value.code == "input.pending"


def test_resolve_void_unblocks(st, tmp_path):
    from gvids import cli
    with pytest.raises(errors.GvidsError):
        t2v(FakeSession(reply=asyncio.TimeoutError()), st, tmp_path)
    aid = st.attempts(1)[0]["id"]
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", aid, "--void"])
    assert r.exit_code == 0 and json.loads(r.output)["now"] == "void"
    assert t2v(FakeSession(), st, tmp_path)["ok"]


def test_reserve_is_atomic(st):
    st.reserve(profile="default", kind="k", feature=1, input_key="K", params={}, doc_id="D", quota_before=1)
    with pytest.raises(errors.GvidsError) as e:
        Store(st.path).reserve(profile="alt", kind="k", feature=1, input_key="K", params={}, doc_id="D", quota_before=1)
    assert e.value.code == "input.pending"


def test_batch_stops_at_unknown_and_validates_ids(st, tmp_path, monkeypatch):
    from gvids import cli
    calls = []

    async def fake(st_, profile, fn, **kw):
        calls.append(kw["task"])
        raise errors.unknown_outcome("genai/generate", "timeout")
    monkeypatch.setattr(cli, "with_profile", fake)
    m = tmp_path / "m.jsonl"
    m.write_text('{"id":"a","prompt":"x"}\n{"id":"b","prompt":"y"}\n')
    r = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    assert r.exit_code == 61 and calls == ["a"] and json.loads(r.output)["stopped"] == "submit.unknown_outcome"
    m.write_text('{"id":"../x","prompt":"x"}\n')
    r = CliRunner().invoke(cli.main, ["--json", "batch", str(m)])
    assert r.exit_code == 2 and json.loads(r.output)["error"] == "usage"


def test_unexpected_exception_still_prints_one_json(monkeypatch):
    from gvids import cli
    out = CliRunner().invoke(cli.main, ["--json", "jobs", "show", "missing"])
    assert out.exit_code == 2 and json.loads(out.output)["ok"] is False


# --- talking avatar: TTS prepare, streamGenerate answers an operation, poll until media ---------------------
TTS = ('[[[[[null,null,null,null,null,null,[null,"audio/mpeg","https://contribution-rt.usercontent.google.com/'
       'download?c=T",["' + "ab" * 24 + '","bard_storage"]]]]]]]')
OP = "agency_session_id/TEST_SESSION/operation_info/TEST_OP"
_HEAD = [None, None, [None] * 6 + [3, [None, None, None, None, [30]]]]
_OPROW = [[30] + [None] * 25 + [[[OP], [None, None, ""]]]]
_QROW = [[None, ["25", None, "23", 1, None, None, ["1798790400"], 0], "2", [9], 1, 26, 3]]
STREAM = json.dumps([[[_HEAD, _OPROW], _QROW, None, 1]], separators=(",", ":"))
DONE = ('[null,null,1,null,["type.googleapis.com/apps_espresso.GetOperationResponse",[[[[[[null,null,null,null,null,'
        'null,[null,null,null,null,["k","bard_storage","temp_data","lookup_temp_data","https://contribution-rt.'
        'usercontent.google.com/download?c=V",1280,720,["4",333000000]]]]]]]]]]]')


class AvatarSession(FakeSession):
    def __init__(self, polls_until_done=1, **kw):
        super().__init__(**kw)
        self.polls, self.until, self.bodies = 0, polls_until_done, []

    async def quota(self, feature, tag=1189):
        return [wire.Quota(3, "avatar_videos", 25, 24, 1, False, None)]

    async def genai(self, method, body, timeout_s=60):
        self.sent += 1
        self.bodies.append((method, body))
        return TTS if method == "generate" else STREAM

    async def operation(self, name, timeout_s=30):
        assert name == OP
        self.polls += 1
        return DONE if self.polls >= self.until else '[null,["type.googleapis.com/x",[]]]'


def avatar(sess, st, tmp_path, **kw):
    args = dict(text="Hi there, a drop of ink.", avatar="jingle", out=tmp_path / "a.mp4")
    args.update(kw)
    return asyncio.run(ops.avatar(sess, st, **args))


def test_avatar_tts_then_stream_then_poll(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    s = AvatarSession(polls_until_done=2)
    r = avatar(s, st, tmp_path)
    assert r["ok"] and status(st) == ["ok"] and s.polls == 2
    (m1, tts), (m2, gen) = s.bodies
    assert m1 == "generate" and tts[0] == 254 and tts[4][25] == ["puck", 1]
    assert m2 == "streamGenerate" and gen[0][0] == 124
    flat = json.dumps(gen)
    assert "ab" * 24 in flat and "audio/mpeg" in flat and "actor58" in flat
    assert st.attempt(r["attempt"])["charged"] == 1


async def _noop():
    return None


def test_avatar_poll_timeout_keeps_handle_and_fetch_resumes(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    monkeypatch.setattr(ops, "_poll", _timeout_poll)
    s = AvatarSession()
    with pytest.raises(errors.GvidsError) as e:
        avatar(s, st, tmp_path)
    assert e.value.code == "fetch.pending" and e.value.charged == "yes"
    a = st.attempts(1)[0]
    assert a["status"] == "fetch_pending" and a["url"] == "op:" + OP and a["charged"] == 1
    with pytest.raises(errors.GvidsError) as e2:  # same input must not be resent while the handle is open
        avatar(s, st, tmp_path, force=True)
    assert e2.value.code == "input.pending" and s.sent == 2
    monkeypatch.setattr(ops, "_poll", _real_poll)
    r = asyncio.run(ops.fetch(s, st, a["id"], tmp_path / "late.mp4"))
    assert r["ok"] and st.attempt(a["id"])["status"] == "ok" and st.attempt(a["id"])["url"] is None


_real_poll = ops._poll


def test_fetch_never_overwrites_a_settlement_made_while_it_polled(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    monkeypatch.setattr(ops, "_poll", _timeout_poll)
    s = AvatarSession()
    with pytest.raises(errors.GvidsError):
        avatar(s, st, tmp_path)
    a = st.attempts(1)[0]

    async def voided_meanwhile(sess, op, timeout_s, every_s=8):
        with st.tx() as c:
            c.execute("UPDATE attempts SET status='void', url=NULL WHERE id=?", (a["id"],))
        return await _real_poll(sess, op, timeout_s, every_s)
    monkeypatch.setattr(ops, "_poll", voided_meanwhile)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(s, st, a["id"], tmp_path / "late.mp4"))
    row = st.attempt(a["id"])
    assert e.value.code == "fetch.settled" and row["status"] == "void" and row["charged"] == 1


def test_fetch_hands_over_the_file_but_keeps_a_settlement_made_while_it_downloaded(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    monkeypatch.setattr(ops, "_poll", _timeout_poll)
    s = AvatarSession()
    with pytest.raises(errors.GvidsError):
        avatar(s, st, tmp_path)
    a = st.attempts(1)[0]
    monkeypatch.setattr(ops, "_poll", _real_poll)
    real_download = s.download

    async def voided_meanwhile(url, dest, check=None):
        await real_download(url, dest, check=check)
        with st.tx() as c:
            c.execute("UPDATE attempts SET status='void', url=NULL WHERE id=?", (a["id"],))
    monkeypatch.setattr(s, "download", voided_meanwhile)
    r = asyncio.run(ops.fetch(s, st, a["id"], tmp_path / "late.mp4"))
    assert r["ok"] and Path(r["file"]).is_file() and "settled by hand" in r["warnings"][0]
    assert st.attempt(a["id"])["status"] == "void"


async def _timeout_poll(sess, op, timeout_s, every_s=8):
    raise TimeoutError("not done")


def test_avatar_unknown_name_is_usage(st, tmp_path):
    with pytest.raises(errors.GvidsError) as e:
        avatar(AvatarSession(), st, tmp_path, avatar="nobody")
    assert e.value.code == "usage" or e.value.exit_code == 2



def test_cooldown_set_during_wait_stops_the_send(st, tmp_path):
    class Slow(FakeSession):
        async def quota(self, feature, tag=1189):
            admission.record_refusal(st, "default", "x")
            return await super().quota(feature, tag)
    s = Slow()
    with pytest.raises(errors.GvidsError) as e:
        t2v(s, st, tmp_path)
    assert e.value.code == "profile.cooling" and s.sent == 0


def test_narration_without_media_is_unknown_and_blocks(st, tmp_path):
    s = FakeSession(reply='[[null,"nothing here"]]')
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.narration(s, st, text="一句话", voice="Achernar", out=tmp_path / "n.wav"))
    assert e.value.exit_code == 61 and status(st) == ["unknown"]
    with pytest.raises(errors.GvidsError) as e2:
        asyncio.run(ops.narration(s, st, text="一句话", voice="Achernar", out=tmp_path / "n.wav", force=True))
    assert e2.value.code == "input.pending" and s.sent == 1


def test_resolve_void_keeps_known_charge(st, tmp_path):
    from gvids import cli
    s = FakeSession(download_error=errors.GvidsError("x", "boom", exit_code=9))
    with pytest.raises(errors.GvidsError):
        t2v(s, st, tmp_path)
    a = st.attempts(1)[0]
    assert a["status"] == "fetch_pending" and a["charged"] == 4
    r = CliRunner().invoke(cli.main, ["--json", "jobs", "resolve", a["id"], "--void"])
    assert r.exit_code == 0, r.output
    assert st.attempt(a["id"])["status"] == "void" and st.attempt(a["id"])["charged"] == 4


def test_batch_refusal_holds_the_manifest(st, tmp_path, monkeypatch):
    from gvids import cli
    calls = []

    async def refused(st_, profile, fn, **kw):
        calls.append(kw["task"])
        raise errors.refused("genai/generate", 403)
    monkeypatch.setattr(cli, "with_profile", refused)
    m = tmp_path / "m.jsonl"
    m.write_text('{"id":"a","prompt":"x"}\n{"id":"b","prompt":"y"}\n')
    r = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    assert r.exit_code == 10 and calls == ["a"]
    r2 = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    assert r2.exit_code == 10 and json.loads(r2.output)["error"] == "batch.held" and calls == ["a"]


# --- Omni modify / extend a local clip ---------------------------------------------------------------------
def test_omni_clip_bodies():
    e = wire.omni_clip_body("edit", "DOC", "CLIPID", "make it blue", 4.032, 4, "portrait")
    x = wire.omni_clip_body("extend", "DOC", "CLIPID", "keep pushing", 4.032, 6, "portrait", "1080p")
    assert e[0] == 377 and x[0] == 378
    assert e[4][15][7] == [4, 32000000] and e[4][15][8] == 4 and e[4][15][4] == wire.ASPECT[("portrait", "720p")]
    assert x[4][15][8] == 6 and x[4][15][4] == wire.ASPECT[("portrait", "1080p")]
    for b in (e, x):
        s = json.dumps(b)
        assert s.count("CLIPID") == 2 and s.count('"DOC"') == 2 and "{{" not in s


def test_omni_edit_uploads_once(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.032, 720, 1280))

    class S(FakeSession):
        inserts = 0

        async def insert_files(self, doc, files, **kw):
            S.inserts += 1
            self.uploaded = {files[0].name: "DRIVEID123"}
            return [files[0].name]

        async def genai(self, method, body, timeout_s=60):
            assert "DRIVEID123" in json.dumps(body) and body[0] == 377
            return await super().genai(method, body, timeout_s)
    s = S()
    r = asyncio.run(ops.omni_clip(s, st, clip=clip, prompt="blue", mode="edit", out=tmp_path / "e1.mp4"))
    assert r["ok"] and r["source_drive_id"] == "DRIVEID123"
    r2 = asyncio.run(ops.omni_clip(s, st, clip=clip, prompt="red", mode="edit", out=tmp_path / "e2.mp4"))
    assert r2["ok"] and S.inserts == 1 and s.sent == 2


# --- M2c: charged-but-unclear results stay blocked; risk state is honoured up to the send -----------------
def test_op_name_survives_an_unreadable_tail(st, tmp_path, monkeypatch):
    class S(AvatarSession):
        async def genai(self, method, body, timeout_s=60):
            self.sent += 1
            return TTS if method == "generate" else STREAM + '[[1,"trunc'
    s = S()
    with pytest.raises(errors.GvidsError) as e:
        avatar(s, st, tmp_path)
    a = st.attempts(1)[0]
    assert e.value.code == "fetch.pending" and a["status"] == "fetch_pending" and a["url"] == "op:" + OP
    assert e.value.detail["raw"] and Path(e.value.detail["raw"]).read_text().startswith(STREAM[:20])


def test_charged_without_media_or_handle_blocks_the_input(st, tmp_path):
    reply = GOOD.replace("https://contribution-rt", "https://elsewhere")  # quota drops 4, nothing to download
    s = FakeSession(reply=reply)
    with pytest.raises(errors.GvidsError) as e:
        t2v(s, st, tmp_path)
    assert e.value.exit_code == 61 and e.value.charged == "yes" and status(st) == ["unknown"]
    with pytest.raises(errors.GvidsError):
        t2v(s, st, tmp_path, force=True)
    assert s.sent == 1


def test_poll_refusal_cools_the_profile_and_keeps_the_handle(st, tmp_path, monkeypatch):
    class S(AvatarSession):
        async def operation(self, name, timeout_s=30):
            raise errors.refused("operations/get", 429)
    with pytest.raises(errors.GvidsError) as e:
        avatar(S(), st, tmp_path)
    assert e.value.code == "remote.refused" and e.value.charged == "yes" and "cooling" in e.value.detail
    a = st.attempts(1)[0]
    assert a["status"] == "fetch_pending" and a["url"] == "op:" + OP
    assert st.admission_row("default")["cooldown_until"] > time.time()


def test_cooling_set_between_reserve_and_send_stops_it(st, tmp_path, monkeypatch):
    real = st.reserve

    def reserve(**kw):
        aid = real(**kw)
        with st.tx() as c:  # another process sets a cooldown right after our reservation commits
            c.execute("INSERT INTO admission(profile, cooldown_until, cooling_why) VALUES('default', 9e12, 'test') ON CONFLICT(profile) DO UPDATE SET cooldown_until=excluded.cooldown_until")
        return aid
    monkeypatch.setattr(st, "reserve", reserve)
    s = FakeSession()
    with pytest.raises(errors.GvidsError):
        t2v(s, st, tmp_path)
    assert s.sent == 0 and status(st) == ["void"] and st.attempts(1)[0]["charged"] == 0
    assert st.recent_failures(st.attempts(1)[0]["input_key"]) == 0


def test_download_failure_reports_the_ledgers_charge(st, tmp_path):
    s = FakeSession(download_error=errors.GvidsError("download.http", "boom", exit_code=9))
    with pytest.raises(errors.GvidsError) as e:
        t2v(s, st, tmp_path)
    assert e.value.charged == "yes" and st.attempts(1)[0]["charged"] == 4 and status(st) == ["fetch_pending"]


def test_ok_drops_the_kept_reply(st, tmp_path):
    r = t2v(FakeSession(), st, tmp_path)
    assert r["ok"] and not list((tmp_path / "raw").glob("*.txt"))


def test_omni_edit_binds_the_clip_by_the_upload_reply(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))

    class S(FakeSession):
        async def drive_ids_in_doc(self, doc):  # whatever streams (old clips, late requests) is not consulted
            raise AssertionError("playback sniffing is not used to bind an upload")

        async def insert_files(self, doc, files, **kw):
            self.uploaded = {files[0].name: "NEWCLIP"}
            return [files[0].name]
    r = asyncio.run(ops.omni_clip(S(), st, clip=clip, prompt="blue", mode="edit", out=tmp_path / "e.mp4"))
    assert r["source_drive_id"] == "NEWCLIP"


def test_upload_reply_names_the_drive_file():
    from gvids.session import upload_entries
    reply = {"sessionStatus": {"state": "FINALIZED", "additionalInfo": {"uploader_service": {"GoogleRupioAdditionalInfo":
             {"completionInfo": {"status": "SUCCESS", "customerSpecificInfo": {
                 "sizeBytes": "2329044", "name": "clip.mp4", "serviceId": "VIDEO", "id": "TEST_DRIVE_ID_" + "0" * 30}}}}}}}
    assert upload_entries(reply) == [{"id": "TEST_DRIVE_ID_" + "0" * 30, "name": "clip.mp4", "size": 2329044,
                                      "service": "VIDEO"}]
    assert upload_entries({"sessionStatus": {"state": "ACTIVE"}}) == []


def test_omni_edit_shape_limits(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (20.0, 720, 1280))
    with pytest.raises(errors.GvidsError):
        asyncio.run(ops.omni_clip(FakeSession(), st, clip=clip, prompt="x", mode="edit"))
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))
    with pytest.raises(errors.GvidsError):
        asyncio.run(ops.omni_clip(FakeSession(), st, clip=clip, prompt="x", mode="edit", seconds=8))


def test_done_is_marked_before_the_lease_goes(st, monkeypatch):
    from gvids import cli
    order = []

    class L:
        def __init__(self, p, headless=True):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            order.append("release")

    async def noop(*a, **k):
        return None

    async def fn(s, st_, **kw):
        order.append("run")
        return {"ok": True}
    monkeypatch.setattr(cli, "Session", L)
    monkeypatch.setattr(admission, "wait_launch", noop)
    monkeypatch.setattr(admission, "mark_done", lambda st_, p: order.append("done"))
    asyncio.run(cli.with_profile(st, "default", fn))
    assert order == ["run", "done", "release"]


def test_batch_hold_is_rechecked_under_the_lock(st, tmp_path, monkeypatch):
    from gvids import cli
    calls = []

    async def gen(st_, profile, fn, **kw):
        calls.append(kw["task"])
        return {"ok": True}
    monkeypatch.setattr(cli, "with_profile", gen)
    m = tmp_path / "m.jsonl"
    m.write_text('{"id":"a","prompt":"x"}\n')
    import hashlib
    mkey = hashlib.sha1(str(m.resolve()).encode()).hexdigest()[:16]
    import fcntl
    real = fcntl.flock

    def flock(fd, op):  # a run that just stopped on refusals sets the hold while we wait for the lock
        real(fd, op)
        Store().set_hold(f"batch:{mkey}", 1800, "test")
    monkeypatch.setattr(fcntl, "flock", flock)
    r = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    assert r.exit_code == 10 and calls == []


def test_batch_stopped_by_cooling_is_held_too(st, tmp_path, monkeypatch):
    from gvids import cli

    async def cooling(st_, profile, fn, **kw):
        raise errors.cooling(profile, time.time() + 600)
    monkeypatch.setattr(cli, "with_profile", cooling)
    m = tmp_path / "m.jsonl"
    m.write_text('{"id":"a","prompt":"x"}\n{"id":"b","prompt":"y"}\n')
    CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    r2 = CliRunner().invoke(cli.main, ["--json", "batch", str(m), "-p", "default", "--yes"])
    assert r2.exit_code == 10 and json.loads(r2.output)["error"] == "batch.held"


def _real_session(st, get_status=200, get_text="{}"):
    """A Session with a fake browser request API, wired to admission like ops does."""
    from gvids.session import Session
    sent = []

    class Resp:
        status = get_status

        async def text(self):
            return get_text

    class Req:
        async def post(self, *a, **k):
            sent.append(("post", time.time()))
            return Resp()

        async def get(self, *a, **k):
            sent.append(("get", time.time()))
            return Resp()

    class Ctx:
        request = Req()
    s = Session.__new__(Session)
    s.profile, s.ctx = "default", Ctx()
    s.seen_key = "TEST_CLIENT_KEY"  # the key is read from the page in real runs; no page here

    async def headers():
        return {}
    s.headers = headers
    s.admit = lambda spacing=True: admission.admitted(st, "default", spacing=spacing)
    return s, sent


def test_cooling_written_while_the_headers_are_made_stops_the_post(st):
    s, sent = _real_session(st)

    async def headers():  # another process sets a cooldown while we compute SAPISIDHASH
        with st.tx() as c:
            c.execute("INSERT INTO admission(profile, cooldown_until, cooling_why) VALUES('default', 9e12, 'test') ON CONFLICT(profile) DO UPDATE SET cooldown_until=excluded.cooldown_until")
        return {}
    s.headers = headers
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s.genai("generate", [1]))
    assert e.value.code == "profile.cooling" and sent == []


def test_a_refusal_cannot_commit_while_a_send_is_being_admitted(st):
    """The two orders only: refusal first (send stopped) or send admitted first (refusal waits for it)."""
    import sqlite3
    s, sent = _real_session(st)
    seen = []

    class Req:
        async def post(self, *a, **k):
            other = sqlite3.connect(st.path, isolation_level=None, timeout=0)
            try:  # another process tries to cool the profile while the request is being handed to the browser
                other.execute("BEGIN IMMEDIATE")
                seen.append("refusal committed")
                other.execute("ROLLBACK")
            except sqlite3.OperationalError:
                seen.append("refusal waited")
            finally:
                other.close()

            class R:
                status = 200

                async def text(self):
                    return "{}"
            return R()
    s.ctx.request = Req()
    asyncio.run(s.genai("generate", [1]))
    assert seen == ["refusal waited"]


def test_global_spacing_counts_the_actual_sends(st, monkeypatch):
    monkeypatch.setattr(admission, "GLOBAL_GAP_S", 0.4)
    s, sent = _real_session(st)

    async def two():
        await s.genai("generate", [1])
        await s.genai("generate", [2])
        await s.genai("quotaSummary", [3])  # reading quota is not a send: no wait, not gated
    asyncio.run(two())
    assert len(sent) == 3 and sent[1][1] - sent[0][1] >= 0.35 and sent[2][1] - sent[1][1] < 0.2


def test_each_poll_is_admitted_so_a_cooldown_stops_the_next_one(st, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    s, sent = _real_session(st, get_text='[null,["type.googleapis.com/x",[]]]')
    real_get = s.ctx.request.get

    async def get(*a, **k):
        r = await real_get(*a, **k)

        class After:  # the reply is read after the admission committed; another process sets a cooldown then
            status = 200

            async def text(self):
                with st.tx() as c:
                    c.execute("INSERT INTO admission(profile, cooldown_until, cooling_why) VALUES('default', 9e12, 'test') ON CONFLICT(profile) DO UPDATE SET cooldown_until=excluded.cooldown_until")
                return await r.text()
        return After()
    s.ctx.request.get = get
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops._poll(s, OP, 60, every_s=0))
    assert e.value.code == "profile.cooling" and [k for k, _ in sent] == ["get"]


def test_first_poll_failure_is_reported_as_failed_not_pending(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())

    class Failing(AvatarSession):
        async def operation(self, name, timeout_s=30):
            self.polls += 1
            return '{"name":"x","done":true,"error":{"code":3,"message":"no"}}'
    s = Failing()
    with pytest.raises(errors.GvidsError) as e:
        avatar(s, st, tmp_path)
    a = st.attempt(e.value.detail["attempt"])
    assert e.value.code == "operation.failed" and e.value.charged == "yes" and s.polls == 1
    assert a["status"] == "fetch_pending" and a["url"].startswith("op:")
    # following the hint as written settles it (no loop back to `jobs fetch`)
    import shlex

    from click.testing import CliRunner

    from gvids import cli
    hint = e.value.next_action.split("`")[3].replace("<id>", a["id"])
    assert "--abandon-paid" in hint
    r = CliRunner().invoke(cli.main, ["--json", *shlex.split(hint)[1:]])
    assert r.exit_code == 0, r.output
    assert st.attempt(a["id"])["status"] == "void"


def test_fetch_stopped_by_cooling_still_reports_the_ledgers_charge(st, tmp_path):
    aid = st.reserve(profile="default", kind="avatar", feature=124, input_key="kc", params={}, doc_id="DOC",
                     quota_before=25, batch=None, task=None)
    st.finish(aid, "fetch_pending", url="op:" + OP, charged=1)
    admission.record_refusal(st, "default", "test")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(AvatarSession(), st, aid, tmp_path / "x.mp4"))
    assert e.value.code == "profile.cooling" and e.value.charged == "yes"


_real_sleep = asyncio.sleep


async def _fast_sleep(s=0, *a):
    await _real_sleep(0)


def test_fetch_does_not_poll_a_cooling_profile(st, tmp_path):
    aid = st.reserve(profile="default", kind="avatar", feature=124, input_key="k", params={}, doc_id="DOC",
                     quota_before=25, batch=None, task=None)
    st.finish(aid, "fetch_pending", url="op:" + OP, charged=1)
    admission.record_refusal(st, "default", "test")
    s = AvatarSession()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(s, st, aid, tmp_path / "x.mp4"))
    assert e.value.code == "profile.cooling" and s.polls == 0
    assert st.attempt(aid)["url"] == "op:" + OP and st.attempt(aid)["status"] == "fetch_pending"


def test_fetch_network_error_reports_the_ledgers_charge(st, tmp_path):
    aid = st.reserve(profile="default", kind="avatar", feature=124, input_key="k2", params={}, doc_id="DOC",
                     quota_before=25, batch=None, task=None)
    st.finish(aid, "fetch_pending", url="op:" + OP, charged=1)

    class S(AvatarSession):
        async def operation(self, name, timeout_s=30):
            raise ConnectionResetError()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(S(), st, aid, tmp_path / "x.mp4"))
    assert e.value.charged == "yes" and e.value.exit_code == 9 and st.attempt(aid)["url"] == "op:" + OP


def test_omni_edit_stops_when_the_upload_reply_was_not_seen(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))

    class S(FakeSession):
        async def drive_ids_in_doc(self, doc):  # old and new clips both stream; none of it is trusted
            return ["OLDCLIP", "NEWCLIP"]

        async def insert_files(self, doc, files, **kw):
            self.uploaded = {}
            return [files[0].name]
    s = S()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_clip(s, st, clip=clip, prompt="x", mode="edit", out=tmp_path / "e.mp4"))
    assert e.value.exit_code == 23 and s.sent == 0 and st.upload_for(ops.sha256(clip), "default", "DOC") is None


from fixtures import synth  # noqa: E402

DOC0 = synth.DOC
REF376 = synth.ref_capture("GVIDSPROMPTSLOT", DOC0)


def test_i2v_captures_in_prepare_and_sends_once(st, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff" + b"0" * 100)

    class S(FakeSession):
        captures = 0

        async def capture_ref_body(self, doc, images, marker):
            S.captures += 1
            return json.loads(json.dumps(REF376).replace(DOC0, doc))
    s = S()
    r = asyncio.run(ops.omni_i2v(s, st, images=[img], prompt="推近", seconds=4, orientation="portrait",
                                 resolution="720p", out=tmp_path / "o.mp4"))
    assert S.captures == 1 and s.sent == 1 and r["ok"]
    assert s.bodies[-1][0] == 376 and s.bodies[-1][4][15][8] == 4
    asyncio.run(ops.omni_i2v(s, st, images=[img], prompt="推近", seconds=4, orientation="portrait",
                             resolution="720p", out=tmp_path / "o2.mp4"))
    assert S.captures == 1 and s.sent == 1  # same input: reused, no second capture or send


def test_poll_sees_a_finished_failed_operation_at_once(st, tmp_path):
    aid = st.reserve(profile="default", kind="avatar", feature=124, input_key="k3", params={}, doc_id="DOC",
                     quota_before=25, batch=None, task=None)
    st.finish(aid, "fetch_pending", url="op:" + OP, charged=1)

    class S(AvatarSession):
        async def operation(self, name, timeout_s=30):
            self.polls += 1
            return json.dumps({"name": name, "done": True, "error": {"code": 13, "message": "internal"}})
    s = S()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(s, st, aid, tmp_path / "x.mp4"))
    assert e.value.code == "operation.failed" and s.polls == 1 and e.value.charged == "yes"
    assert st.attempt(aid)["url"] == "op:" + OP


def test_quota_moving_during_capture_stops_before_the_send(st, tmp_path):
    """Independent of the fence: if the editor's own click got out and was charged, gvids does not send again."""
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff" + b"0" * 100)

    class Leaky(FakeSession):
        reads = 0

        async def quota(self, feature, tag=1189):
            Leaky.reads += 1
            left = 400 if Leaky.reads == 1 else 396
            return [wire.Quota(36, "video_seconds", 500, left, 500 - left, False, None)]

        async def capture_ref_body(self, doc, images, marker):
            return json.loads(json.dumps(REF376).replace(DOC0, doc))
    s = Leaky()
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_i2v(s, st, images=[img], prompt="推近", seconds=4, orientation="landscape",
                                 resolution="720p", out=tmp_path / "o.mp4"))
    assert e.value.code == "prepare.quota_moved" and e.value.exit_code == 61 and s.sent == 0
    a = st.attempt(e.value.detail["attempt"])
    assert a["status"] == "unknown" and a["charged"] == 4


def test_a_send_without_admission_does_not_leave(st):
    s, sent = _real_session(st)
    s.admit = None
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s.genai("generate", [1]))
    assert e.value.code == "send.unadmitted" and sent == []
    asyncio.run(s.genai("quotaSummary", [1]))  # quota reads stay free
    assert [k for k, _ in sent] == ["post"]


def test_avatar_tts_in_prepare_is_admitted(st, tmp_path, monkeypatch):
    """A cooldown commits while the quota is read; the avatar's setup TTS must not go out after it."""
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())

    class S(AvatarSession):
        posts = 0

        async def quota(self, feature, tag=1189):
            with st.tx() as c:  # another process sets a cooldown here
                c.execute("INSERT INTO admission(profile, cooldown_until, cooling_why) VALUES('default', 9e12, 'test') ON CONFLICT(profile) DO UPDATE SET cooldown_until=excluded.cooldown_until")
            return await super().quota(feature, tag)

        async def genai(self, method, body, timeout_s=60):
            async with self.admit():  # what Session._admitted does for every gated send
                S.posts += 1
            return await super().genai(method, body, timeout_s)
    s = S()
    with pytest.raises(errors.GvidsError) as e:
        avatar(s, st, tmp_path)
    assert e.value.code == "profile.cooling" and S.posts == 0


def test_failed_capture_that_moved_the_quota_holds_the_input(st, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff" + b"0" * 100)

    class Leaky(FakeSession):
        reads = captures = 0

        async def quota(self, feature, tag=1189):
            Leaky.reads += 1
            left = 400 if Leaky.reads == 1 else 396
            return [wire.Quota(36, "video_seconds", 500, left, 500 - left, False, None)]

        async def capture_ref_body(self, doc, images, marker):
            Leaky.captures += 1
            raise errors.ui_drift("panel changed after the click")
    s = Leaky()
    kw = dict(images=[img], prompt="推近", seconds=4, orientation="landscape", resolution="720p", out=tmp_path / "o.mp4")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_i2v(s, st, **kw))
    assert e.value.code == "prepare.quota_moved" and st.attempt(e.value.detail["attempt"])["status"] == "unknown"
    with pytest.raises(errors.GvidsError) as e2:
        asyncio.run(ops.omni_i2v(s, st, **kw))
    assert e2.value.code == "input.pending" and Leaky.captures == 1 and s.sent == 0


def test_unconfirmed_capture_holds_the_input(st, tmp_path):
    img = tmp_path / "a.jpg"
    img.write_bytes(b"\xff\xd8\xff" + b"0" * 100)

    class S(FakeSession):
        async def capture_ref_body(self, doc, images, marker):
            raise errors.GvidsError("capture.unconfirmed", "not confirmed stopped", exit_code=61, charged="unknown")
    s = S()
    kw = dict(images=[img], prompt="推近", seconds=4, orientation="landscape", resolution="720p", out=tmp_path / "o.mp4")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_i2v(s, st, **kw))
    assert e.value.code == "capture.unconfirmed" and st.attempt(e.value.detail["attempt"])["status"] == "unknown"
    with pytest.raises(errors.GvidsError) as e2:
        asyncio.run(ops.omni_i2v(s, st, **kw))
    assert e2.value.code == "input.pending"


# ---------------------------------------------------------------- opening the editor
def _editor_page(editor_at, dialogs_at, clock):
    """A fake editor page on a virtual clock: the editor shows at editor_at s, a start dialog at each dialogs_at s."""
    from gvids import locales
    start_rx, clip_rx = locales.match("dialog.start").pattern, locales.match("editor.ai_clip").pattern
    state = {"open_dialogs": [d for d in dialogs_at], "handled": [], "pressed": []}

    class Loc:
        def __init__(self, kind):
            self.kind = kind

        async def count(self):
            now = clock[0]
            if self.kind == "start":
                return int(any(d <= now for d in state["open_dialogs"]))
            if self.kind == "clip":
                return int(now >= editor_at)
            return 0

        @property
        def first(self):
            return self

        async def is_visible(self):
            return await self.count() > 0

        async def all(self):
            return []

    class Kb:
        async def press(self, k):
            state["pressed"].append((k, clock[0]))

    class Pg:
        url = "https://docs.google.com/videos/d/x/edit"
        keyboard = Kb()

        async def goto(self, *a, **k):
            return None

        def get_by_role(self, role, name=None):
            if role == "dialog" and getattr(name, "pattern", None) == start_rx:
                return Loc("start")
            if role == "button" and getattr(name, "pattern", None) == clip_rx:
                return Loc("clip")
            return Loc("other")

        async def wait_for_timeout(self, ms):
            clock[0] += ms / 1000

    return Pg(), state


@pytest.mark.parametrize("editor_at,dialogs_at", [(1, [6]), (8, [11]), (20, [25]), (1, [4.5]), (0.5, [0.2, 7])])
def test_a_late_start_dialog_is_handled_before_the_editor_counts_as_open(monkeypatch, editor_at, dialogs_at):
    from gvids import session as S
    clock = [0.0]
    monkeypatch.setattr(S.time, "time", lambda: clock[0])
    pg, state = _editor_page(editor_at, dialogs_at, clock)
    s = S.Session.__new__(S.Session)
    s.profile, s.canvas_of = "default", (lambda d: "portrait")

    async def page():
        return pg
    s.page = page

    async def start_dialog(p, canvas=None, wait_s=0):
        now = clock[0]
        state["handled"].append((now, canvas))
        state["open_dialogs"] = [d for d in state["open_dialogs"] if d > now]
        return True
    s._start_dialog = start_dialog
    asyncio.run(s._open_editor("x"))
    assert len(state["handled"]) == len(dialogs_at)  # every dialog was answered with 「空白视频」, none was closed as a promo
    assert all(c == "portrait" for _, c in state["handled"])  # the recorded canvas, not landscape
    assert clock[0] >= max(dialogs_at)  # it did not return before the last dialog came


def test_editor_that_never_shows_fails_in_60s_with_a_screenshot(monkeypatch):
    from gvids import session as S
    clock = [0.0]
    monkeypatch.setattr(S.time, "time", lambda: clock[0])
    pg, _ = _editor_page(10_000, [], clock)
    s = S.Session.__new__(S.Session)
    s.profile, s.canvas_of = "default", (lambda d: None)
    shots = []

    async def page():
        return pg

    async def shot(p, what):
        shots.append(what)
    s.page, s._debug_shot = page, shot
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s._open_editor("x"))
    assert e.value.exit_code == 23 and shots == ["editor-load"]


def test_doc_new_records_its_canvas_for_reopening(st):
    st.set_canvas("d1", "portrait")
    assert st.canvas_of("d1") == "portrait" and st.canvas_of("nope") is None


def test_a_hung_command_dumps_its_stacks_and_is_stopped(monkeypatch, tmp_path):
    from gvids import cli
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    monkeypatch.setenv("GVIDS_DUMP_S", "0.2")

    async def hangs():
        await asyncio.sleep(3600)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(cli._watched(hangs, 0.5))
    assert e.value.exit_code == 61 and e.value.code == "stalled"
    dumps = list((tmp_path / "debug").glob("stall-*.txt"))
    assert dumps and "hangs" in dumps[0].read_text()


def test_a_slow_command_under_its_limit_only_leaves_a_dump(monkeypatch, tmp_path):
    from gvids import cli
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path))
    monkeypatch.setenv("GVIDS_DUMP_S", "0.1")

    async def slow():
        await asyncio.sleep(0.35)
        return {"ok": True}
    assert asyncio.run(cli._watched(slow, 5)) == {"ok": True}



def test_the_grey_warning_card_is_found_and_white_blank_scenes_are_not(tmp_path):
    import subprocess as sp
    card, good = tmp_path / "card.mp4", tmp_path / "good.mp4"
    sp.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=0xF2F2F2:s=320x180:d=2", "-f", "lavfi", "-i",
            "color=c=white:s=320x180:d=2", "-filter_complex", "[0][1]concat=n=2:v=1", "-pix_fmt", "yuv420p", str(card)], check=True)
    sp.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=2", "-f", "lavfi", "-i",
            "color=c=white:s=320x180:d=2", "-filter_complex", "[0][1]concat=n=2:v=1", "-pix_fmt", "yuv420p", str(good)], check=True)
    assert ops.placeholder_seconds(card) == [0.0, 0.5, 1.0, 1.5]
    assert ops.placeholder_seconds(good) == []


# --- upload proxy: a large source goes up as an H.264 proxy, made once ---------------------------------------
def _lavfi_clip(path: Path, seconds: float, size: str = "320x568") -> Path:
    import subprocess
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:d={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


def _dur(p: Path) -> float:
    return ops._probe(p)[0]


def test_proxy_passthrough_under_limit(tmp_path):
    small = _lavfi_clip(tmp_path / "small.mp4", 1.0)
    assert ops.upload_proxy(small, 15.0) == small


def test_proxy_made_over_limit(tmp_path):
    src = _lavfi_clip(tmp_path / "src.mp4", 2.0)
    p = ops.upload_proxy(src, 0.01)
    assert p != src and p.parent.name == "proxies" and abs(_dur(p) - 2.0) < 0.05


def test_proxy_reused_second_time(tmp_path):
    src = _lavfi_clip(tmp_path / "src.mp4", 1.0)
    first = ops.upload_proxy(src, 0.01)
    m = first.stat().st_mtime_ns
    assert ops.upload_proxy(src, 0.01) == first and first.stat().st_mtime_ns == m


def test_extend_uploads_proxy_when_large(st, tmp_path, monkeypatch):
    src = _lavfi_clip(tmp_path / "big.mp4", 1.0)
    monkeypatch.setattr(ops, "UPLOAD_LIMIT_MB", 0.01)

    class S(FakeSession):
        uploaded_files: list = []

        async def insert_files(self, doc, files, **kw):
            S.uploaded_files = list(files)
            self.uploaded = {files[0].name: "DRIVEID123"}
            return [files[0].name]
    s = S()
    r = asyncio.run(ops.omni_clip(s, st, clip=src, prompt="go on", mode="extend", seconds=4,
                                  out=tmp_path / "x.mp4"))
    assert r["ok"] and S.uploaded_files[0].parent.name == "proxies"
    a = st.attempt(r["attempt"])
    assert json.loads(a["params"])["clip_sha256"] == ops.sha256(src)  # the input is the source, not the proxy


# --- audit M1: nothing remote before the ledger; a refusal always cools ------------------------------------
def test_clip_upload_waits_for_the_ledger_and_cooling(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))

    class S(FakeSession):
        inserts = 0

        async def insert_files(self, doc, files, **kw):
            S.inserts += 1
            self.uploaded = {files[0].name: "TEST_DRIVE"}
            return [files[0].name]
    params = {"clip_sha256": ops.sha256(clip), "prompt": "blue", "mode": "edit", "seconds": 4,
              "orientation": "portrait", "resolution": "720p"}
    aid = st.reserve(profile="default", kind="omni_edit", feature=1, input_key=ops.input_key("omni_edit", params),
                     params=params, doc_id="DOC", quota_before=None)
    st.finish(aid, "unknown")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_clip(S(profile="default"), st, clip=clip, prompt="blue", mode="edit"))
    assert e.value.code == "input.pending" and S.inserts == 0
    admission.record_refusal(st, "default", "test")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_clip(S(profile="default"), st, clip=clip, prompt="red", mode="edit"))
    assert e.value.code == "profile.cooling" and S.inserts == 0


def test_prepare_refusal_cools_even_when_the_quota_cannot_be_reread(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))

    class S(FakeSession):
        reads = 0

        async def quota(self, feature, tag=1189):
            S.reads += 1
            if S.reads > 1:
                raise errors.refused("genai/quotaSummary", 429)
            return await super().quota(feature, tag)

        async def insert_files(self, doc, files, **kw):
            raise errors.refused("upload", 429)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_clip(S(profile="default"), st, clip=clip, prompt="x", mode="edit"))
    assert e.value.exit_code == 61 and "cooling" in e.value.detail and "remote.refused" in e.value.message
    assert admission.cooling_status(st, "default")["cooling"]
    row = st.conn.execute("SELECT refusals, cooldown_until - last_refusal_at AS cool FROM admission "
                          "WHERE profile='default'").fetchone()
    assert row["refusals"] == 1 and row["cool"] == pytest.approx(30 * 60, abs=5)  # audit M6 P2-2: not 6 h
    assert e.value.detail["cooling"]["cooldown_s"] == pytest.approx(30 * 60, abs=5)


def test_attempt_prefix_is_exact_and_unambiguous(st):
    a = st.reserve(profile="default", kind="image", feature=1, input_key="k1", params={}, doc_id="D", quota_before=1)
    b = st.reserve(profile="default", kind="image", feature=1, input_key="k2", params={}, doc_id="D", quota_before=1)
    assert st.attempt(a)["id"] == a and st.attempt(a[:6])["id"] == a
    assert st.attempt("%") is None and st.attempt("_" * 6) is None and st.attempt(a[:3]) is None
    with st.tx() as c:  # make two ids share a prefix, as random ones sometimes will
        c.execute("UPDATE attempts SET id='deadbeef0001' WHERE id=?", (a,))
        c.execute("UPDATE attempts SET id='deadbeef0002' WHERE id=?", (b,))
    with pytest.raises(errors.GvidsError) as e:
        st.attempt("deadbeef")
    assert e.value.exit_code == 2
    assert st.attempt("deadbeef0002")["id"] == "deadbeef0002"


def test_private_dirs_are_this_user_only(tmp_path, monkeypatch):
    import stat as _st
    from gvids import paths
    monkeypatch.setenv("GVIDS_HOME", str(tmp_path / "h"))
    paths.db_path()
    paths.debug_dir()
    paths.private_dir(paths.profile_dir("default"))
    for d in (tmp_path / "h", tmp_path / "h" / "debug", tmp_path / "h" / "profile_default"):
        assert _st.S_IMODE(d.stat().st_mode) == 0o700, d
    mine = tmp_path / "mine"  # a GVIDS_HOME the user made is left as they set it; gvids' folders inside are not
    mine.mkdir(mode=0o755)
    os.chmod(mine, 0o755)
    monkeypatch.setenv("GVIDS_HOME", str(mine))
    paths.db_path()
    paths.debug_dir()
    assert _st.S_IMODE(mine.stat().st_mode) == 0o755 and _st.S_IMODE((mine / "debug").stat().st_mode) == 0o700


def test_prepare_ok_but_quota_reread_refused_still_reports_the_cooling(st, tmp_path, monkeypatch):
    clip = tmp_path / "src.mp4"
    clip.write_bytes(MP4)
    monkeypatch.setattr(ops, "_probe", lambda c: (4.0, 720, 1280))

    class S(FakeSession):
        reads = 0

        async def quota(self, feature, tag=1189):
            S.reads += 1
            if S.reads > 1:
                raise errors.refused("genai/quotaSummary", 429)
            return await super().quota(feature, tag)

        async def insert_files(self, doc, files, **kw):
            return [files[0].name]

        async def genai(self, *a, **kw):
            raise AssertionError("must not send once the bucket cannot be re-read")
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.omni_clip(S(profile="default"), st, clip=clip, prompt="x", mode="edit"))
    assert e.value.exit_code == 61 and e.value.detail.get("cooling"), e.value.detail


def test_fetch_of_an_expired_temp_url_says_how_to_give_it_up(st, tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", lambda s: _noop())
    monkeypatch.setattr(ops, "_poll", _timeout_poll)
    s = AvatarSession()
    with pytest.raises(errors.GvidsError):
        avatar(s, st, tmp_path)
    a = st.attempts(1)[0]
    monkeypatch.setattr(ops, "_poll", _real_poll)

    async def expired(url, dest, check=None):
        raise errors.GvidsError("download.failed", "download HTTP 403", exit_code=9, charged="yes",
                                next_action="gvids jobs fetch <id>")
    monkeypatch.setattr(s, "download", expired)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(ops.fetch(s, st, a["id"], tmp_path / "late.mp4"))
    assert "--abandon-paid" in e.value.next_action and a["id"] in e.value.next_action


def test_a_first_download_failure_names_the_attempt_and_the_way_out(st, tmp_path, monkeypatch):
    s = AvatarSession()

    async def expired(url, dest, check=None):
        raise errors.GvidsError("download.failed", "download HTTP 403", exit_code=9, charged="yes",
                                next_action="gvids jobs fetch <id>")
    monkeypatch.setattr(s, "download", expired)
    with pytest.raises(errors.GvidsError) as e:
        avatar(s, st, tmp_path)
    aid = e.value.detail["attempt"]
    assert "<id>" not in e.value.next_action and f"jobs fetch {aid}" in e.value.next_action
    assert "abandon-paid" in e.value.next_action
