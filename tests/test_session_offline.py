"""Session and `auth login` without a browser: one profile, the person closes the window, no address printed."""
import asyncio
import json

import pytest
from click.testing import CliRunner

from gvids import cli, errors, paths, wire
from gvids.session import Session


def test_missing_profile_points_to_login():
    with pytest.raises(errors.GvidsError) as e:
        Session("nope")
    assert e.value.code == "auth.signed_out" and "gvids auth login" in e.value.next_action
    with pytest.raises(errors.GvidsError) as e2:
        Session()
    assert e2.value.next_action == "gvids auth login"


class FakeProc:
    """A Chrome window the person closes after `closes_after` polls."""

    def __init__(self, closes_after=None):
        self.polls, self.closes_after, self.terminated, self.killed = 0, closes_after, False, False

    def poll(self):
        self.polls += 1
        if self.terminated or (self.closes_after is not None and self.polls > self.closes_after):
            return 0
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def run_login(signed_in_after, user_closes_after, timeout=60, enter_pressed=None, notify=None, close_after=60):
    proc = FakeProc(closes_after=user_closes_after)
    calls = {"n": 0}

    def signed_in(_d):
        calls["n"] += 1
        return calls["n"] > signed_in_after

    ok = asyncio.run(cli.login_window(proc, paths.home(), timeout, signed_in=signed_in,
                                      enter_pressed=enter_pressed, notify=notify, poll_s=0,
                                      close_after=close_after))
    return ok, proc


def test_login_lets_the_person_close_the_window_before_the_countdown():
    ok, proc = run_login(signed_in_after=1, user_closes_after=5)
    assert ok and proc.terminated is False and proc.polls > 5


def test_login_closes_the_window_by_itself_after_signin():
    # 12-17 stranger run: signed in, then sat waiting for a window nobody knew to close.
    ok, proc = run_login(signed_in_after=1, user_closes_after=None, close_after=0.05)
    assert ok and proc.terminated


def test_login_close_after_zero_closes_right_after_signin():
    ok, proc = run_login(signed_in_after=1, user_closes_after=None, close_after=0)
    assert ok and proc.terminated and proc.polls <= 3


def test_login_countdown_never_starts_before_signin():
    ok, proc = run_login(signed_in_after=10 ** 9, user_closes_after=None, timeout=0.05, close_after=0)
    assert not ok and proc.terminated  # only the sign-in timeout closed it


def test_login_enter_ends_the_wait_after_signin():
    ok, proc = run_login(signed_in_after=1, user_closes_after=None, enter_pressed=lambda: True)
    assert ok and proc.terminated  # Enter is the person's choice; only then gvids closes the window


def test_login_notifies_once_on_signin_and_still_waits_for_the_person():
    said = []
    ok, proc = run_login(signed_in_after=1, user_closes_after=5, notify=said.append)
    assert ok and said == [cli.SIGNED_IN_BANNER.format(s=60)] and proc.terminated is False


def test_login_does_not_notify_before_signin():
    said = []
    ok, proc = run_login(signed_in_after=10 ** 9, user_closes_after=None, timeout=0.05, notify=said.append)
    assert not ok and said == []


def test_desktop_notify_passes_the_message_as_an_argument(monkeypatch):
    seen = []
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli.subprocess, "run", lambda args, **kw: seen.append(args))
    cli._desktop_notify()('a "quoted" message')
    assert seen[0][0] == "osascript" and seen[0][-1] == 'a "quoted" message'
    assert all('quoted' not in a for a in seen[0][:-1])


def test_desktop_notify_is_off_elsewhere_and_never_raises(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert cli._desktop_notify() is None
    monkeypatch.setattr(cli.sys, "platform", "darwin")

    def boom(*a, **k):
        raise OSError("no osascript")
    monkeypatch.setattr(cli.subprocess, "run", boom)
    cli._desktop_notify()("x")


def test_login_timeout_closes_the_window():
    ok, proc = run_login(signed_in_after=10 ** 9, user_closes_after=None, timeout=0.05)
    assert not ok and proc.terminated


@pytest.fixture
def fake_login(monkeypatch, tmp_path):
    """auth login with no Chrome: the 'window' signs in at once and is closed by the person."""
    chrome = tmp_path / "chrome"
    chrome.write_text("")
    monkeypatch.setenv("GVIDS_CHROME", str(chrome))
    addr = "someone" + "@" + "example.com"

    def popen(args, **kw):
        d = paths.profile_dir("default")
        (d / "Default").mkdir(parents=True, exist_ok=True)
        (d / "Default" / "Preferences").write_text(json.dumps({"account_info": [{"email": addr}]}))
        return FakeProc(closes_after=2)
    monkeypatch.setattr(cli.subprocess, "Popen", popen)
    monkeypatch.setattr(cli, "_signed_in", lambda d: True)
    monkeypatch.setattr(cli, "_desktop_notify", lambda: None)

    class S:
        def __init__(self, profile, headless=True):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

    async def quota(sess, store):
        return [wire.Quota(36, "video_seconds", 500, 439, 61, False, None)]
    monkeypatch.setattr(cli, "Session", S)
    monkeypatch.setattr(cli.ops, "quota", quota)
    monkeypatch.setattr(cli.asyncio, "sleep", _no_sleep)
    return addr


async def _no_sleep(*a, **k):
    return None


def test_login_output_has_no_email(fake_login):
    r = CliRunner().invoke(cli.main, ["--json", "auth", "login"])
    assert r.exit_code == 0, r.output
    out = json.loads(r.stdout)
    assert "@" not in r.output and out["signed_in"] and out["buckets"]["video_seconds"] == 439
    assert "omni_t2v" in out["features"]
    f = paths.profile_dir("default") / ".gvids_account"
    assert f.read_text() == fake_login and (f.stat().st_mode & 0o777) == 0o600


# --- auth: SAPISIDHASH, the client key read from the page, its cache ----------------------------------------
from contextlib import asynccontextmanager  # noqa: E402

from gvids import auth  # noqa: E402

KEY_A = "TEST_KEY_" + "a" * 30
KEY_B = "TEST_KEY_" + "b" * 30


def test_sapisidhash_shape_and_headers():
    import hashlib
    jar = {"SAP" + "ISID": "TESTVALUE", "__Secure-3PAP" + "ISID": "TESTVALUE3"}
    h = auth.sapisidhash(jar, now=1700000000)
    first, third = h.split(" SAPISID3PHASH ")
    want = hashlib.sha1(b"1700000000 TESTVALUE https://docs.google.com").hexdigest()
    assert first == "SAPISIDHASH 1700000000_" + want and third.startswith("1700000000_")
    assert auth.sapisidhash({}) == ""
    hd = auth.headers(jar)
    assert hd["authorization"].startswith("SAPISIDHASH ") and hd["origin"] == "https://docs.google.com"


def test_key_found_in_url_and_html_only_when_unambiguous():
    assert auth.key_in_url("https://example.test/v1/genai/quotaSummary?key=" + KEY_A + "&alt=json") == KEY_A
    assert auth.key_in_url("https://example.test/x?k=1") is None
    field = wire.CLIENT_KEY_FIELD
    assert auth.key_in_html('{"a":1,"' + field + '":"' + KEY_A + '"}') == KEY_A
    assert auth.key_in_html('"' + field + '":"' + KEY_A + '" "' + field + '":"' + KEY_B + '"') is None  # two: no guess
    assert auth.key_in_html("<html></html>") is None


def test_key_rejected_only_for_key_complaints():
    assert auth.key_rejected(400, '{"error":{"message":"API key not valid. Please pass a valid API key."}}')
    assert auth.key_rejected(403, "API_KEY_INVALID")
    assert not auth.key_rejected(403, '{"error":{"status":"PERMISSION_DENIED"}}')
    assert not auth.key_rejected(500, "API key")


def test_key_cache_is_private_and_reused():
    auth.save_key(KEY_A)
    f = paths.home() / "client_key.json"
    assert (f.stat().st_mode & 0o777) == 0o600 and auth.cached_key() == KEY_A

    class S:
        seen_key = None
    assert asyncio.run(auth.client_key(S())) == KEY_A  # cached: no page needed


class Resp:
    def __init__(self, status, text="{}"):
        self.status, self._text = status, text

    async def text(self):
        return self._text


def genai_session(replies, monkeypatch):
    """A Session with a fake request API answering `replies` in order; counts heals and key refreshes."""
    s = Session.__new__(Session)
    s.profile, s.seen_key = "default", KEY_A
    s.calls = {"posts": [], "heal": 0, "refresh": 0}

    class Req:
        async def post(self, url, **k):
            s.calls["posts"].append(url)
            r = replies.pop(0)
            if isinstance(r, BaseException):  # a transport failure under the request
                raise r
            return r

    class Ctx:
        request = Req()
    s.ctx = Ctx()

    async def headers():
        return {}

    async def heal():
        s.calls["heal"] += 1
    s.headers, s.heal = headers, heal

    @asynccontextmanager
    async def admit(spacing=True):
        yield
    s.admit = admit

    async def client_key(sess, refresh=False, wait_s=45):
        if refresh:
            s.calls["refresh"] += 1
            return KEY_B
        return KEY_A
    monkeypatch.setattr(auth, "client_key", client_key)
    return s


def test_quota_read_retries_through_the_real_request_path(monkeypatch, capsys):
    # pass-c / pass-e of the M6 chain gate, end to end below Session.quota: the request API itself fails
    from playwright.async_api import Error as PwError
    from playwright.async_api import TimeoutError as PwTimeout
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    monkeypatch.setattr(wire, "parse_quota", lambda text: [text])
    s = genai_session([PwError("APIRequestContext.post: read ECONNRESET"), PwTimeout("Timeout 30000ms exceeded"),
                       Resp(200, "quota-reply")], monkeypatch)
    s.admit = None  # `gvids quota` reads without admission
    assert asyncio.run(s.quota(1)) == ["quota-reply"]
    assert len(s.calls["posts"]) == 3
    err = capsys.readouterr().err
    assert "retry 1/2" in err and "retry 2/2" in err and KEY_A not in err
    assert [S._backoff(0), S._backoff(1)] == [2.0, 4.0] or S.QUOTA_READ_BACKOFF_S == 0


def test_quota_read_backoff_is_two_then_four_seconds():
    import gvids.session as S
    assert (S._backoff(0), S._backoff(1)) == (2.0, 4.0)


def test_quota_read_gives_up_with_a_masked_no_charge_error(monkeypatch):
    from playwright.async_api import Error as PwError
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    first = f"APIRequestContext.post: read ECONNRESET at https://x/v1/genai/quotaSummary?key={KEY_A}"
    s = genai_session([PwError(first), PwError(first), PwError(first)], monkeypatch)
    with pytest.raises(errors.GvidsError) as ei:
        asyncio.run(s.quota(1))
    e = ei.value
    assert (e.code, e.exit_code, e.charged, e.retryable) == ("transport.network", 9, "no", True)
    assert "ECONNRESET" in e.message and KEY_A not in e.message and "<key>" in e.message
    assert len(s.calls["posts"]) == 3


@pytest.mark.parametrize("status", [401, 403, 429, 400, 500])
def test_quota_read_never_retries_what_google_answered(status, monkeypatch):
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    replies = [Resp(status, "{}")] * 4  # 401 heals once inside genai; nothing else is resent
    s = genai_session(list(replies), monkeypatch)
    with pytest.raises(errors.GvidsError):
        asyncio.run(s.quota(1))
    assert len(s.calls["posts"]) == (2 if status == 401 else 1)


def test_quota_read_does_not_retry_a_closed_browser(monkeypatch):
    from playwright.async_api import Error as PwError
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)

    class TargetClosedError(PwError):  # Playwright's own is not exported; gvids recognises it by name
        pass
    s = genai_session([TargetClosedError("Target page, context or browser has been closed")] * 3, monkeypatch)
    with pytest.raises(errors.GvidsError) as ei:
        asyncio.run(s.quota(1))
    assert ei.value.code == "transport.network" and len(s.calls["posts"]) == 1


def test_quota_read_lets_cancel_and_ctrl_c_through(monkeypatch):
    import gvids.session as S
    monkeypatch.setattr(S, "QUOTA_READ_BACKOFF_S", 0)
    for exc in (asyncio.CancelledError(), KeyboardInterrupt()):
        s = genai_session([exc, Resp(200, "x")], monkeypatch)
        with pytest.raises(type(exc)):
            asyncio.run(s.quota(1))
        assert len(s.calls["posts"]) == 1


def test_genai_401_heals_once_then_succeeds(monkeypatch):
    s = genai_session([Resp(401), Resp(200, "ok")], monkeypatch)
    assert asyncio.run(s.genai("generate", [1])) == "ok"
    assert s.calls["heal"] == 1 and len(s.calls["posts"]) == 2


def test_genai_401_twice_is_signed_out_not_a_third_send(monkeypatch):
    s = genai_session([Resp(401), Resp(401), Resp(200)], monkeypatch)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s.genai("generate", [1]))
    assert e.value.code == "auth.signed_out" and len(s.calls["posts"]) == 2


def test_genai_rejected_key_is_reread_once(monkeypatch):
    bad = Resp(400, '{"error":{"message":"API key not valid"}}')
    s = genai_session([bad, Resp(200, "ok")], monkeypatch)
    assert asyncio.run(s.genai("generate", [1])) == "ok"
    assert s.calls["refresh"] == 1 and KEY_B in s.calls["posts"][1]
    s2 = genai_session([Resp(400, "API key not valid"), Resp(400, "API key not valid"), Resp(200)], monkeypatch)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s2.genai("generate", [1]))
    assert e.value.code == "wire.rejected" and s2.calls["refresh"] == 1 and len(s2.calls["posts"]) == 2


def test_genai_plain_refusal_is_not_retried(monkeypatch):
    s = genai_session([Resp(429, "slow down"), Resp(200)], monkeypatch)
    with pytest.raises(errors.GvidsError) as e:
        asyncio.run(s.genai("generate", [1]))
    assert e.value.code == "remote.refused" and len(s.calls["posts"]) == 1 and s.calls["heal"] == 0


def test_fence_passes_quota_reads_and_aborts_everything_else():
    s = Session.__new__(Session)
    s.seen_key, s.fenced = None, []

    class Route:
        def __init__(self, method, url):
            self.request = type("R", (), {"method": method, "url": url, "post_data": "[]"})()
            self.done = None

        async def continue_(self):
            self.done = "continued"

        async def abort(self):
            self.done = "aborted"
    base = "https://appsgenaiserver-pa.clients6.google.com/v1/genai/"
    q, g = Route("POST", base + "quotaSummary?key=" + KEY_A), Route("POST", base + "generate?key=" + KEY_A)
    asyncio.run(s._fence(q))
    asyncio.run(s._fence(g))
    assert q.done == "continued" and g.done == "aborted" and s.seen_key == KEY_A
    assert len(s.fenced) == 1 and s.fenced[0]["aborted"]
