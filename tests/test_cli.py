"""The CLI contract: one JSON object with --json, schema_version, spends need --yes, nothing private printed."""
import importlib.util
import json
import re
import zipfile

import pytest
from click.testing import CliRunner

from gvids import cli, errors, ops, wire
from gvids.guard import scan_text
from gvids.store import Store

OUTPUTS: list[str] = []
SECRET_URL = "https://contribution-rt.usercontent.google.com/download?c=X&Exp" + "ires=1&Signa" + "ture=abc"
ADDR = "someone" + "@" + "example.com"


def j(args, ok_codes=None):
    r = CliRunner().invoke(cli.main, args)
    OUTPUTS.append(r.output)
    if ok_codes is not None:
        assert r.exit_code in ok_codes, r.output
    assert r.stdout.count("\n") == 1, r.stdout  # exactly one JSON object, nothing else on stdout
    out = json.loads(r.stdout)
    out["_exit"] = r.exit_code
    return out


class FakeCtx:
    def __init__(self, profile, headless=True):
        self.profile = profile

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None


@pytest.fixture
def cli_fake(monkeypatch):
    """Every Google call replaced: quota answers, generations answer with a signed link and an address in
    the message, and `sent` counts what would have gone out."""
    state = type("State", (), {"sent": 0})()

    async def quota(sess, store):
        return [wire.Quota(36, "video_seconds", 500, 439, 61, False, None)]

    async def gen(sess, store, **kw):
        state.sent += 1
        return {"ok": True, "file": "/tmp/x.mp4", "url_seen": SECRET_URL, "note": f"made for {ADDR}"}
    monkeypatch.setattr(cli, "Session", FakeCtx)
    monkeypatch.setattr(ops, "quota", quota)
    for name in ("omni_t2v", "omni_i2v", "image", "music", "narration", "avatar"):
        monkeypatch.setattr(ops, name, gen)

    async def no_wait(*a, **k):
        return None
    monkeypatch.setattr(cli.admission, "wait_launch", no_wait)
    return state


@pytest.fixture
def cli_fake_unknown(cli_fake, monkeypatch):
    async def unknown(sess, store, **kw):
        cli_fake.sent += 1
        raise errors.unknown_outcome("genai/generate", "timeout")
    monkeypatch.setattr(ops, "omni_t2v", unknown)
    return cli_fake


def test_json_success_has_schema(cli_fake):
    r = j(["--json", "quota"], ok_codes={0})
    assert r["schema_version"] == 1 and r["ok"] and r["quota"][0]["remaining"] == 439


def test_json_error_contract(cli_fake_unknown):
    r = j(["--json", "omni", "t2v", "x", "-s", "4", "--yes"])
    assert r["_exit"] == 61 and r["exit_code"] == 61 and r["charged"] == "unknown" and r["next_action"]
    assert r["schema_version"] == 1 and r["ok"] is False


def test_spend_without_yes_in_json_mode_refuses(cli_fake):
    r = j(["--json", "image", "x"])
    assert r["_exit"] == 2 and r["error"] == "spend.unconfirmed" and cli_fake.sent == 0
    r = j(["--json", "omni", "t2v", "x", "-s", "6"])
    assert r["_exit"] == 2 and r["detail"]["budget"] == {"video_seconds": 6} and cli_fake.sent == 0
    assert j(["--json", "image", "x", "--yes"], ok_codes={0})["ok"] and cli_fake.sent == 1


@pytest.mark.parametrize("args,cost", [
    (["avatar", "你好"], {"avatar_videos": 1}),
    (["music", "calm piano"], {"music_clips": 1}),
    (["music", "calm piano", "--song"], {"music_songs": 1}),
    (["omni", "extend", "CLIP", "go on", "-s", "6"], {"video_seconds": 6}),
    (["omni", "edit", "CLIP", "make it blue"], {"video_seconds": 5}),
])
def test_every_spend_needs_yes(cli_fake, tmp_path, monkeypatch, args, cost):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"x")
    monkeypatch.setattr(ops, "_probe", lambda c: (5.0, 720, 1280))
    r = j(["--json", *[str(clip) if a == "CLIP" else a for a in args]])
    assert r["_exit"] == 2 and r["error"] == "spend.unconfirmed" and r["detail"]["budget"] == cost
    assert cli_fake.sent == 0


def test_narration_is_free_and_needs_no_yes(cli_fake):
    assert j(["--json", "narrate", "你好"], ok_codes={0})["ok"] and cli_fake.sent == 1


def test_doctor_offline_reports_missing_ffmpeg(monkeypatch):
    real = cli.shutil.which
    monkeypatch.setattr(cli.shutil, "which", lambda t: None if t in ("ffmpeg", "ffprobe") else real(t))
    r = j(["--json", "doctor", "--offline"])
    ff = next(c for c in r["checks"] if c["name"] == "ffmpeg")
    assert r["_exit"] == 1 and not ff["ok"] and "brew install ffmpeg" in ff["fix"]
    assert all(c["fix"] for c in r["checks"] if not c["ok"])


def test_bundle_has_no_paths_or_prompts(tmp_path):
    st = Store()
    a = st.reserve(profile="default", kind="omni_t2v", feature=1, input_key="k1", doc_id=None, quota_before=None,
                   params={"prompt": "PROMPT_SENTINEL " + ADDR, "file": str(tmp_path)})
    st.finish(a, "failed", url=SECRET_URL, charged=0, error="wire.rejected: " + ADDR)
    z = tmp_path / "b.zip"
    r = j(["--json", "doctor", "--offline", "--bundle", str(z)])
    assert r["bundle"] == str(z)
    with zipfile.ZipFile(z) as zf:
        text = "\n".join(zf.read(n).decode() for n in zf.namelist())
    assert scan_text(text, "bundle", set()) == [] and "PROMPT_SENTINEL" not in text and "@" not in text
    assert '"kind": "omni_t2v"' in text and '"error": "wire.rejected"' in text


@pytest.mark.skipif(importlib.util.find_spec("gvids." + "local") is not None,
                    reason="maintainer checkout: its extensions add these; the published tree (CI) runs this")
def test_no_fleet_or_clean_commands():
    banned = {"fl" + "eet", "clean", "profiles", "preflight"}
    assert banned.isdisjoint(cli.main.commands)
    assert "avatar" not in [p.name for p in cli.main.commands["omni"].commands["t2v"].params]


def test_batch_dry_run_sums_budget_and_sends_nothing(cli_fake, tmp_path):
    m = tmp_path / "b.jsonl"
    m.write_text('{"id":"a","prompt":"x","seconds":8}\n{"id":"b","prompt":"y","seconds":6}\n'
                 '{"id":"c","kind":"image","prompt":"z"}\n{"id":"d","kind":"narration","text":"t"}\n')
    r = j(["--json", "batch", str(m), "--dry-run"], ok_codes={0})
    assert r["budget"] == {"video_seconds": 14, "images": 1} and cli_fake.sent == 0
    r = j(["--json", "batch", str(m)])
    assert r["_exit"] == 2 and r["error"] == "spend.unconfirmed" and cli_fake.sent == 0


@pytest.mark.parametrize("bad", [
    '{"id":"b","prompt":"dog","seconds":-5}',  # would cancel the 5 s before it: audit M6 P0-1
    '{"id":"b","prompt":"dog","seconds":null}',
    '{"id":"b","prompt":"dog","seconds":true}',
    '{"id":"b","prompt":"dog","seconds":16}',
    '{"id":"b","prompt":"dog","take":0}',
    '{"id":"b","prompt":"dog","orientation":"square"}',
    '{"id":"b","prompt":""}',
    '{"id":"b","kind":"narration"}',
    '{"id":"b","kind":"image","prompt":"z","aspect":"4:3"}',
    '["not","an","object"]',
    '{"id":"b","prompt":"dog","orientation":["landscape"]}',
    '{"id":"b","kind":"image","prompt":"z","aspect":["1:1"]}',
    '{"id":"b","kind":"image","prompt":"z","style":"oil"}',
    '{"id":"b","kind":"music","prompt":"z","song":"false"}',
    '{"id":"b","kind":"avatar","text":"z","avatar":"nobody"}',
])
def test_batch_refuses_a_bad_line_before_pricing_or_sending(cli_fake, tmp_path, bad):
    m = tmp_path / "b.jsonl"
    m.write_text('{"id":"a","prompt":"cat","seconds":5}\n' + bad + "\n")
    for args in (["--dry-run"], [], ["--yes"]):
        r = j(["--json", "batch", str(m), *args])
        assert r["_exit"] == 2 and r["error"] == "usage" and "line 2" in r["message"], (bad, args, r)
    assert cli_fake.sent == 0


def test_json_never_has_email_or_signed_url(cli_fake):
    OUTPUTS.clear()
    for args in (["image", "x", "--yes"], ["narrate", "x"], ["music", "x", "--yes"], ["avatar", "x", "--yes"],
                 ["omni", "t2v", "x", "--yes"]):
        j(["--json", *args], ok_codes={0})
    everything = "\n".join(OUTPUTS)
    assert not re.search(r"@|Signature=|Expires=", everything)


def test_cooling_clear_requires_yes_in_json(cli_fake):
    from gvids import admission
    admission.record_refusal(Store(), "default", "test")
    assert j(["--json", "cooling"])["cooling"]
    assert j(["--json", "cooling", "--clear"])["_exit"] == 2
    assert j(["--json", "cooling"])["cooling"]
    assert j(["--json", "cooling", "--clear", "--yes"], ok_codes={0})["cleared"]
    assert not j(["--json", "cooling"])["cooling"]


def test_a_transport_error_never_prints_the_api_key(cli_fake, monkeypatch):
    """M6 pass-c: a Playwright timeout quoted the quotaSummary URL, ?key=… and all, into --json."""
    from gvids import guard
    key = "AI" + "za" + "Sy" + "Q" * 33
    msg = ("TimeoutError: APIRequestContext.post: Timeout 30000ms exceeded.\n  - POST https://example.invalid/v1/"
           f"genai/quotaSummary?key={key}\n")
    assert key not in guard.redact_secrets(msg) and "?key=<key>" in guard.redact_secrets(msg)
    assert key not in guard.redact_secrets(f"the key is {key}.")

    async def boom(*a, **kw):
        raise RuntimeError(msg)
    monkeypatch.setattr(cli.ops, "quota", boom)
    OUTPUTS.clear()
    j(["--json", "quota"])
    assert OUTPUTS and not any(key in o for o in OUTPUTS)


def test_redaction_keeps_ids_that_merely_contain_aiza_and_masks_key_percent_3d():
    from gvids.guard import redact_secrets
    key = "AIza" + "SyFAKE" + "FAKE" * 6 + "1"  # pieces: the dev-tree guard flags any 25+ char id-shaped literal
    doc_id = "1AbCdEf" + "AIza" + "0123456789" + "ABCDEFGHIJ" + "KLMNOPQRSTuv"
    path = "/tmp/my" + "AIza" + "Project" + "1234567890" + "123456" + "/clip.mp4"
    assert redact_secrets(doc_id) == doc_id
    assert redact_secrets(path) == path
    assert redact_secrets(f"url=https%3A%2F%2Fx%3Fkey%3D{key}") == "url=https%3A%2F%2Fx%3Fkey%3D<key>"
    assert redact_secrets(f"q=%22{key}%22") == "q=%22<key>%22"
    assert redact_secrets(f"see {key} here") == "see <key> here"
    assert redact_secrets(f"https://x/a?alt=json&KEY={key}") == "https://x/a?alt=json&KEY=<key>"


def test_an_internal_error_masks_before_it_cuts():
    from gvids import errors as E
    key = "AIza" + "SyDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD"
    e = E.internal(RuntimeError("prefix " + "A" * 280 + " " + key))
    assert "AIzaSy" not in e.message


def test_quota_read_timeout_is_a_retryable_no_charge_timeout(monkeypatch):
    import asyncio
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    from playwright.async_api import TimeoutError as PwTimeout
    from gvids import errors as E
    from gvids.session import Session
    s = Session.__new__(Session)

    async def slow(*a, **kw):
        raise PwTimeout("Timeout 30000ms exceeded")
    s.genai = slow
    try:
        asyncio.run(s.quota(1))
    except E.GvidsError as e:
        assert e.code == "transport.timeout" and e.charged == "no" and e.retryable and e.exit_code == 9
    else:
        raise AssertionError("no error")


def test_quota_read_connection_reset_is_a_retryable_no_charge_network_error(monkeypatch):
    # pass-e of the M6 chain gate: `gvids quota` hit "APIRequestContext.post: read ECONNRESET" and was reported
    # as internal / exit 1 / charged unknown, telling the agent to go hunt for an unsettled attempt
    import asyncio
    from playwright.async_api import Error as PwError
    from gvids import errors as E
    from gvids.session import Session
    s = Session.__new__(Session)

    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    calls = []

    async def reset(*a, **kw):
        calls.append(1)
        raise PwError("APIRequestContext.post: read ECONNRESET at https://x/quotaSummary?key=AIzaSyFAKEFAKEFAKEFAKEFAKEFAKE"
                      "\nCall log:\n  - POST https://x/quotaSummary?key=AIzaSyFAKEFAKEFAKEFAKEFAKEFAKE")
    s.genai = reset
    try:
        asyncio.run(s.quota(1))
    except E.GvidsError as e:
        assert e.code == "transport.network" and e.charged == "no" and e.retryable and e.exit_code == 9
        assert "jobs" not in (e.next_action or "")
        assert "ECONNRESET" in e.message and "AIza" not in e.message and "Call log" not in e.message
    else:
        raise AssertionError("no error")
    assert len(calls) == S.QUOTA_READ_TRIES


def test_quota_read_retries_a_transport_blip_and_then_reads(monkeypatch, capsys):
    import asyncio
    from playwright.async_api import Error as PwError
    import gvids.session as S
    from gvids import wire
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    monkeypatch.setattr(wire, "parse_quota", lambda text: ["parsed:" + text])
    s = S.Session.__new__(S.Session)
    calls = []

    async def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise PwError("APIRequestContext.post: read ECONNRESET")
        return "reply"
    s.genai = flaky
    assert asyncio.run(s.quota(1)) == ["parsed:reply"]
    assert len(calls) == 2
    assert "retry 1/2" in capsys.readouterr().err


def test_quota_read_never_retries_a_refusal(monkeypatch):
    import asyncio
    import gvids.session as S
    from gvids import errors as E
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    s = S.Session.__new__(S.Session)
    calls = []

    async def refused(*a, **kw):
        calls.append(1)
        raise E.refused("genai/quotaSummary", 429)
    s.genai = refused
    try:
        asyncio.run(s.quota(1))
    except E.GvidsError as e:
        assert e.code == "remote.refused"
    else:
        raise AssertionError("no error")
    assert len(calls) == 1
