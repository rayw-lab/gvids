"""One Google account = one leased Chrome profile, opened headless; requests go through it.

The browser is only a cookie jar plus a TLS client Google already trusts: API calls use
`context.request` (Playwright's request client that shares the profile's cookies). Media
downloads go direct (proxy variables ignored for that one call) with the same cookies.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from typing import Callable
from pathlib import Path

from playwright.async_api import BrowserContext, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import Error as PlaywrightError

from . import auth, errors, locales, paths, wire
from .file_integrity import clip_ok, media_ok
from .guard import redact_secrets
from .profile_lease import ProfileLease

QUOTA_READ_TRIES = 3  # one read plus two retries
QUOTA_READ_BACKOFF_S = 2.0


def _backoff(attempt: int) -> float:
    """Seconds to wait before retry number attempt+1 (2 s, then 4 s)."""
    return QUOTA_READ_BACKOFF_S * (attempt + 1)


def _first_line(e: BaseException) -> str:
    """A transport error's own first line ("APIRequestContext.post: read ECONNRESET"), key masked."""
    line = (str(e).strip().splitlines() or [type(e).__name__])[0]
    return redact_secrets(line)[:200]


def _browser_gone(e: BaseException) -> bool:
    """Playwright's TargetClosedError (not exported publicly): the page/context/browser itself is closed."""
    return type(e).__name__ == "TargetClosedError"

VIDS_HOME = "https://docs.google.com/videos/u/0/"
NEW_DOC_URL = "https://docs.google.com/videos/u/0/create?usp=home_videogen&gs_dl=videogen"


def _ui(action: str, **fmt) -> re.Pattern:
    """A control's accessible name in any language the editor may show (gvids/data/locales/*.json)."""
    return locales.match(action, **fmt)


DOC_RE = re.compile(r"/videos/d/([A-Za-z0-9_-]{20,})/")


# Called with the Session after its browser lease is taken and before Chrome starts; raising stops the
# session (the lease is released). Empty in this package; a local extension may check the profile here.
ON_ENTER: list = []


class Session:
    VIDS_HOME = VIDS_HOME

    def __init__(self, profile: str = "default", *, headless: bool = True) -> None:
        self.profile = profile
        self.dir = paths.profile_dir(profile)
        if not self.dir.is_dir():
            raise errors.not_signed_in(profile)
        self.headless = headless
        self.lease = ProfileLease(self.dir)
        self._pw = None
        self.seen_key: str | None = None  # the web client's API key, read off the page's own requests
        self.ctx: BrowserContext | None = None
        self.canvas_of: Callable[[str], str | None] = lambda doc_id: None  # set from the store by cli/ops

    async def __aenter__(self) -> "Session":
        await self.lease.aacquire()
        try:
            for hook in ON_ENTER:
                hook(self)
            self._pw = await async_playwright().start()
            self.ctx = await self._pw.chromium.launch_persistent_context(
                str(self.dir), executable_path=str(paths.chrome_path()), headless=self.headless,
                viewport={"width": 1600, "height": 1000}, accept_downloads=True,
                args=["--disable-features=Translate", "--disable-backgrounding-occluded-windows"],
                service_workers="block",  # a worker-handled request would slip past the fence below
            )
            self.fenced: list[dict] = []
            await self.ctx.route(_GENAI_HOST, self._fence)
        except BaseException:
            await self._teardown()
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._teardown()

    async def _teardown(self) -> None:
        try:
            if self.ctx is not None:
                try:
                    await asyncio.wait_for(self.ctx.close(), 30)
                except Exception:  # noqa: BLE001 - bounded close, never hang the CLI
                    pass
            if self._pw is not None:
                try:
                    await asyncio.wait_for(self._pw.stop(), 10)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self.ctx = None
            self._pw = None
            self.lease.release()

    # -- auth --------------------------------------------------------------
    async def cookies(self, url: str = wire.ORIGIN) -> dict[str, str]:
        assert self.ctx is not None
        return {c["name"]: c["value"] for c in await self.ctx.cookies(url)}

    async def headers(self) -> dict[str, str]:
        ck = await self.cookies()
        if not ck.get("SAPISID"):
            raise errors.not_signed_in(self.profile)
        return auth.headers(ck)

    # -- rpc ---------------------------------------------------------------
    async def genai(self, method: str, body: list, *, timeout_s: float = 60) -> str:
        """POST to appsgenaiserver. Raises refused() on non-200; timeouts are the caller's to classify."""
        assert self.ctx is not None
        url = f"{wire.GENAI}/{method}?key={await auth.client_key(self)}"
        key_fresh = False
        for attempt in (0, 1, 2):
            headers = await self.headers()
            r = await self._admitted(lambda: self.ctx.request.post(
                url, headers=headers, data=json.dumps(body, ensure_ascii=False), timeout=timeout_s * 1000,
                fail_on_status_code=False), gated=method != "quotaSummary")  # reading quota is free
            text = await r.text()
            # 401 = the request was rejected at auth, never processed: safe to heal and resend once.
            if r.status == 401 and attempt == 0:
                await self.heal()
                continue
            # A rejected API key is also refused before any processing: re-read it from the page once.
            if not key_fresh and auth.key_rejected(r.status, text):
                key_fresh = True
                url = f"{wire.GENAI}/{method}?key={await auth.client_key(self, refresh=True)}"
                continue
            break
        if r.status == 401:
            raise errors.not_signed_in(self.profile)
        if r.status in (403, 429):
            e = errors.refused(f"genai/{method}", r.status)
            e.detail["body"] = redact_secrets(re.sub(r"\s+", " ", text))[:300]  # Google's reason, masked then cut
            raise e
        if r.status >= 500:
            raise errors.server_error(f"genai/{method}", r.status)
        if r.status != 200:
            e = errors.bad_request(f"genai/{method}", r.status, request=body, reply=text)
            e.detail["body"] = redact_secrets(re.sub(r"\s+", " ", text))[:300]  # Google's reason, masked then cut
            raise e
        return text

    async def _admitted(self, start, *, spacing: bool = True, gated: bool = True):
        """Start a request inside admission (when the caller set `self.admit`), then await it.

        The request coroutine is handed to the event loop while the admission transaction is still open;
        the commit after that is the request's starting point."""
        if not gated:
            return await start()
        admit = getattr(self, "admit", None)
        if admit is None:  # fail closed: a send that no caller admitted does not leave
            raise errors.GvidsError("send.unadmitted", "a generation request was about to leave without "
                                    "admission; nothing was sent", exit_code=1, charged="no")
        async with admit(spacing=spacing):
            fut = asyncio.ensure_future(start())
            await asyncio.sleep(0)
        return await fut

    async def operation(self, name: str, *, timeout_s: float = 30) -> str:
        """GET one long-running operation's state (what the editor polls after streamGenerate)."""
        assert self.ctx is not None
        url = f"{wire.GENAI_OPS}/{name}?%24alt=protojson&key={await auth.client_key(self)}"
        for attempt in (0, 1):
            headers = await self.headers()
            r = await self._admitted(lambda: self.ctx.request.get(url, headers=headers, timeout=timeout_s * 1000,
                                                                  fail_on_status_code=False), spacing=False)
            text = await r.text()
            if r.status == 401 and attempt == 0:
                await self.heal()
                continue
            break
        if r.status == 401:
            raise errors.not_signed_in(self.profile)
        if r.status in (403, 429):
            raise errors.refused("operations/get", r.status)
        if r.status != 200:
            raise errors.GvidsError("operation.http", f"operation poll answered HTTP {r.status}", exit_code=9,
                                    charged="yes", retryable=True)
        return text

    def expected_account(self) -> str | None:
        """The Google account this profile belongs to, as `auth login` recorded it (local file, never printed)."""
        for name in (".gvids_account",):
            f = self.dir / name
            if f.is_file():
                v = f.read_text().strip()
                if "@" in v and "'" not in v:
                    return v
        return None

    async def heal(self) -> None:
        """Let Chrome refresh the session the way a user's tab would: load Vids home once.

        Google rotates session tokens now and then (and when the same account is signed in elsewhere);
        a page load re-syncs. An account chooser is clicked
        through; a password or 2-step page is the user's to handle (not_signed_in)."""
        pg = await self.page()
        await self.goto(pg, VIDS_HOME, "Vids home")
        t = time.time()
        while time.time() - t < 45:
            u = pg.url
            if u.startswith("https://docs.google.com/videos"):
                await pg.wait_for_timeout(1500)
                self.healed = getattr(self, "healed", 0) + 1
                return
            if "accounts.google.com" in u:
                if any(k in u for k in ("challenge", "pwd", "signin/identifier")):
                    raise errors.not_signed_in(self.profile)
                if "accountchooser" in u:
                    want = self.expected_account()
                    if not want:
                        raise errors.not_signed_in(self.profile)  # never guess which account to pick
                    row = pg.locator(f"[data-identifier='{want}'], [data-email='{want}']")
                    if not await row.count():
                        raise errors.not_signed_in(self.profile)
                    await row.first.click(timeout=10_000)
            await pg.wait_for_timeout(1000)
        raise errors.not_signed_in(self.profile)

    async def quota(self, feature: int, tag: int | None = 1189) -> list[wire.Quota]:
        body = wire.quota_body(feature)
        body[5][0][2] = tag
        # Reading quota spends nothing and every paid send reads it first, so a transport blip (timeout,
        # connection reset) is retried a few times here. Google's own answers (401/403/429…) are GvidsErrors
        # and pass straight through: a refusal must cool the profile, never be retried.
        for attempt in range(QUOTA_READ_TRIES):
            try:
                text = await self.genai("quotaSummary", body, timeout_s=30)
                return wire.parse_quota(text)
            except (PlaywrightTimeoutError, asyncio.TimeoutError) as e:
                failed: BaseException = e
                err = errors.timeout("genai/quotaSummary", charged="no")
            except (PlaywrightError, OSError) as e:
                failed = e
                err = errors.network("genai/quotaSummary", _first_line(e), charged="no")
                if _browser_gone(e):  # retrying a closed browser only burns time; a rerun opens a new one
                    raise err from e
            if attempt + 1 < QUOTA_READ_TRIES:
                print(f"gvids: quota read failed ({err.code}), retry {attempt + 1}/{QUOTA_READ_TRIES - 1}",
                      file=sys.stderr)
                await asyncio.sleep(_backoff(attempt))
        raise err from failed

    # -- media -------------------------------------------------------------
    async def download(self, url: str, dest: Path, *, check: str | None = "mp4") -> Path:
        """Cookie-authenticated download, direct connection (proxy vars dropped for this call only)."""
        ck = await self.cookies(url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        req = urllib.request.Request(url, headers={
            "Cookie": "; ".join(f"{k}={v}" for k, v in ck.items()),
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0 Safari/537.36",
            "Referer": wire.ORIGIN + "/",
        })
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def _get() -> None:
            with opener.open(req, timeout=300) as r, open(part, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
        try:
            await asyncio.to_thread(_get)
        except Exception as e:  # noqa: BLE001 - fall back to the browser's own client
            if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                raise errors.refused("download", 429) from e  # rate limited: no second knock from the browser
            assert self.ctx is not None
            r = await self.ctx.request.get(url, timeout=300_000)
            if r.status == 429:
                raise errors.refused("download", 429) from e
            if r.status != 200:
                raise errors.GvidsError("download.failed", f"download HTTP {r.status} ({type(e).__name__})", exit_code=9,
                                        charged="yes", retryable=True, next_action="gvids jobs fetch <id>") from e
            part.write_bytes(await r.body())
        if check and not media_ok(part, check):
            head = part.read_bytes()[:200]
            part.unlink(missing_ok=True)
            raise errors.bad_media(str(dest), "HTML login page" if b"<html" in head.lower() or b"<!doctype" in head.lower()
                                   else f"truncated or not {check}")
        os.replace(part, dest)
        return dest

    # -- editor UI (only where no request is known) -------------------------
    async def _fence(self, route) -> None:
        """Pages never send to the generation server; only gvids' own ledgered requests do (they go through
        ctx.request, which routes do not see). A page's quota read passes; anything else it tries is kept
        here and aborted, whatever its path looks like."""
        req = route.request
        if (k := auth.key_in_url(req.url)):
            self.seen_key = k
        if req.method == "POST" and req.url.split("?")[0].endswith("/v1/genai/quotaSummary"):
            await route.continue_()
            return
        entry = {"url": req.url, "body": req.post_data, "aborted": False}
        self.fenced.append(entry)
        await route.abort()
        entry["aborted"] = True

    async def _debug_shot(self, pg: Page, what: str) -> None:
        try:  # what the editor looked like, for whoever fixes the selectors
            shot = paths.debug_dir() / f"{what}-{self.profile}-{int(time.time())}.png"
            await pg.screenshot(path=str(shot))
            os.chmod(shot, 0o600)
        except Exception:  # noqa: BLE001
            pass

    async def goto(self, pg: Page, url: str, where: str) -> None:
        """Open a Vids page; Google answering 403/429 is a refusal (the profile cools), not an editor change."""
        resp = await pg.goto(url, wait_until="domcontentloaded", timeout=60_000)
        status = getattr(resp, "status", None)
        if status in (403, 429):
            raise errors.refused(where, status)

    async def page(self) -> Page:
        assert self.ctx is not None
        return self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()

    EDITOR_SETTLE_S = 8  # the dialog.start dialog has come up seconds after the editor drew (seen in testing)

    async def new_doc(self, canvas: str = "landscape") -> str:
        pg = await self.page()
        await self.goto(pg, NEW_DOC_URL, "new Vids doc")
        t = time.time()
        while time.time() - t < 60:
            m = DOC_RE.search(pg.url)
            if m:
                await self.goto(pg, f"https://docs.google.com/videos/d/{m.group(1)}/edit", "Vids editor")
                # Chinese accounts get the dialog.start dialog; English ones land straight in the editor.
                t2 = time.time()
                while time.time() - t2 < 60:
                    if await pg.get_by_role("dialog", name=_ui("dialog.start")).count():
                        await self._start_dialog(pg, canvas)
                        break
                    if await pg.get_by_role("button", name=_ui("editor.ai_clip")).count() and time.time() - t2 > 8:
                        break
                    await pg.wait_for_timeout(500)
                else:  # Chinese accounts look for dialog.start, English ones for editor.ai_clip: name the one still unseen
                    await self._debug_shot(pg, "new-doc")
                    raise errors.ui_drift("new doc showed neither the start dialog nor the editor",
                                          action="editor.ai_clip", got=await _controls(pg))
                if canvas != "landscape":  # the dialog's choice does not stick with start.blank
                    try:
                        await pg.get_by_role("button", name=_ui("editor.ai_clip")).wait_for(timeout=60_000)
                    except PlaywrightTimeoutError as e:
                        await self._debug_shot(pg, "editor")
                        raise errors.ui_drift("the editor's AI clip button did not show in 60 s",
                                              action="editor.ai_clip", got=await _controls(pg)) from e
                    await pg.keyboard.press("Escape")
                    await self._set_canvas(pg, canvas)
                return m.group(1)
            if "accounts.google.com" in pg.url:
                raise errors.not_signed_in(self.profile)
            await pg.wait_for_timeout(500)
        raise errors.ui_drift(f"new doc did not open (url {pg.url[:120]})")


    async def _set_canvas(self, pg: Page, canvas: str) -> None:
        """The toolbar's aspect combobox (next to editor.zoom) holds the canvas size."""
        try:
            box = pg.get_by_role("combobox", name=_ui("editor.video_size"))
            if not await box.count():  # Chinese UI: the aspect combobox is unnamed (not the editor.zoom one)
                box = pg.get_by_role("combobox").filter(has=pg.get_by_role("textbox", name=re.compile(r"^$"))).filter(
                    has_not=pg.get_by_role("textbox", name=_ui("editor.zoom")))
            await box.first.click(timeout=10_000)
            await pg.wait_for_timeout(500)
            await pg.get_by_role("menuitemradio", name=_ui(f"size.{canvas}")).click(timeout=10_000)
            await pg.wait_for_timeout(1500)
        except Exception as e:  # noqa: BLE001
            raise errors.ui_drift(f"canvas aspect menu: {type(e).__name__}: {str(e)[:120]}",
                                  action=f"size.{canvas}", got=await _controls(pg)) from e

    async def _start_dialog(self, pg: Page, canvas: str | None = "landscape", wait_s: float = 0) -> bool:
        """A doc that was never edited opens on the dialog.start dialog: pick the canvas, then start.blank.

        canvas=None leaves the dialog's own choice alone (reopening a doc whose canvas gvids did not record)."""
        dlg = pg.get_by_role("dialog", name=_ui("dialog.start"))
        t = time.time()
        while not await dlg.count():
            if time.time() - t >= wait_s:
                return False
            await pg.wait_for_timeout(500)
        step = f"start.{canvas}" if canvas else "start.blank"
        try:
            if canvas:
                await dlg.get_by_role("button", name=_ui(step)).click(timeout=10_000)
                await pg.wait_for_timeout(500)
            step = "start.blank"
            await dlg.get_by_role("button", name=_ui(step)).click(timeout=10_000)
            step = "dialog.start"  # clicked, but the dialog stayed
            await dlg.wait_for(state="detached", timeout=20_000)
        except Exception as e:  # noqa: BLE001
            await self._debug_shot(pg, "start-dialog")
            raise errors.ui_drift(f"start dialog: {type(e).__name__}: {str(e)[:120]}", action=step,
                                  got=await _controls(pg)) from e
        return True

    async def export_mp4(self, doc_id: str, dest: Path) -> Path:
        """File ▸ Download ▸ MP4 in the editor (server-side render of the whole timeline)."""
        pg = await self._open_editor(doc_id)
        try:
            mp4 = pg.get_by_role("menuitem", name=_ui("menu.mp4"))
            for _ in range(3):
                await pg.get_by_role("menuitem", name=_ui("menu.file")).click(timeout=15_000)
                await pg.wait_for_timeout(800)
                sub = pg.get_by_role("menuitem", name=_ui("menu.download"))
                if await sub.count():
                    await sub.first.hover()
                    await sub.first.click()
                else:
                    await pg.keyboard.press("d")
                await pg.wait_for_timeout(800)
                if await mp4.count() and await mp4.first.is_visible():
                    break
                await pg.keyboard.press("Escape")
                await pg.wait_for_timeout(500)
            async with pg.expect_download(timeout=900_000) as dl:
                await mp4.first.click(timeout=15_000)
        except errors.GvidsError:
            raise
        except Exception as e:  # noqa: BLE001
            raise errors.ui_drift(f"export menu: {type(e).__name__}: {str(e)[:160]}", action="menu.download", got=await _controls(pg)) from e
        d = await dl.value
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        await d.save_as(str(part))
        if not clip_ok(part):
            part.unlink(missing_ok=True)
            raise errors.bad_media(str(dest), "export is not a complete MP4", charged="no")
        os.replace(part, dest)
        return dest

    async def _open_editor(self, doc_id: str) -> Page:
        pg = await self.page()
        await self.goto(pg, f"https://docs.google.com/videos/d/{doc_id}/edit", "Vids editor")
        if "accounts.google.com" in pg.url:
            raise errors.not_signed_in(self.profile)
        # A doc nobody has put anything on yet shows the dialog.start dialog on every open, sometimes seconds after the
        # editor drew. The editor counts as ready only once it has stayed up EDITOR_SETTLE_S with no such dialog;
        # each dialog seen restarts that wait. Whole thing capped at 60 s.
        start, clip = pg.get_by_role("dialog", name=_ui("dialog.start")), pg.get_by_role("button", name=_ui("editor.ai_clip"))
        t, up_since = time.time(), None
        while True:
            if await start.count():
                await self._start_dialog(pg, self.canvas_of(doc_id))
                up_since = None
            elif await clip.count() and await clip.first.is_visible():
                up_since = up_since or time.time()
                if time.time() - up_since >= self.EDITOR_SETTLE_S:
                    break
            else:
                up_since = None
            if time.time() - t > 60:
                await self._debug_shot(pg, "editor-load")
                raise errors.ui_drift("editor did not load in 60 s", action="editor.ai_clip", got=await _controls(pg))
            await pg.wait_for_timeout(500)
        for dlg in await pg.get_by_role("dialog").all():  # first-run promos
            try:
                btn = dlg.get_by_role("button", name=_ui("dialog.close"))
                if await btn.count() and await btn.first.is_visible():
                    await btn.first.click(timeout=3000)
            except Exception:  # noqa: BLE001
                pass
        await pg.keyboard.press("Escape")
        return pg

    async def _insert_menu(self, pg: Page, item: str):
        """Open menu.insert and return its `item` (an action id); the first click on the menu bar is sometimes
        swallowed, so try twice."""
        want = pg.get_by_role("menuitem", name=_ui(item))
        for attempt in (0, 1):
            try:
                await pg.get_by_role("menuitem", name=_ui("menu.insert")).click(timeout=15_000)
            except Exception as e:  # noqa: BLE001
                raise errors.ui_drift(f"the Insert menu did not open: {type(e).__name__}", action="menu.insert",
                                      got=await _controls(pg)) from e
            try:
                await want.first.wait_for(timeout=5_000)
                return want
            except Exception:  # noqa: BLE001
                if attempt:
                    raise errors.ui_drift(f"Insert ▸ {item} did not show", action=item, got=await _controls(pg))
                await pg.keyboard.press("Escape")
                await pg.wait_for_timeout(800)
        return want

    async def insert_files(self, doc_id: str, files: list[Path], *, into_first_scene: bool = False,
                           timeout_s: float = 300) -> list[str]:
        """Upload local media onto the doc's timeline, one new scene per file (Insert ▸ Upload).

        `into_first_scene` puts the first file in the current scene (a fresh doc's empty scene 1)."""
        pg = await self._open_editor(doc_id)
        done: list[dict] = []  # what Drive's upload replies said each finished file became
        reads: list[asyncio.Future] = []

        async def note(resp) -> None:
            try:
                if resp.request.method == "PUT" and _UPLOAD.search(resp.url):
                    done.extend(upload_entries(await resp.json()))
            except Exception:  # noqa: BLE001 - not a JSON reply: not the finishing chunk
                pass
        pg.on("response", lambda r: reads.append(asyncio.ensure_future(note(r))))
        await pg.wait_for_timeout(3000)
        self.uploaded = {}
        placed = []
        for i, f in enumerate(files):
            f = Path(f)
            try:
                if i > 0 or not into_first_scene:
                    await (await self._insert_menu(pg, "insert.new_scene")).first.click(timeout=15_000)
                    await pg.wait_for_timeout(1500)
                up = await self._insert_menu(pg, "insert.upload")
                async with pg.expect_file_chooser(timeout=15_000) as fc:
                    await up.first.click(timeout=15_000)
                await (await fc.value).set_files(str(f))
            except errors.GvidsError:
                await self._debug_shot(pg, "insert-menu")
                raise  # already names the control that moved
            except Exception as e:  # noqa: BLE001
                await self._debug_shot(pg, "insert-menu")
                raise errors.ui_drift(f"insert/upload menu: {type(e).__name__}: {str(e)[:160]}",
                                      action="insert.upload", got=await _controls(pg)) from e
            t = time.time()
            label = pg.get_by_text(f.name, exact=True)
            saved = pg.get_by_role("button", name=_ui("editor.saved"))
            while time.time() - t < timeout_s:
                if await label.count() and await saved.count():
                    break
                await pg.wait_for_timeout(1500)
            else:
                raise errors.GvidsError("insert.timeout", f"{f.name} did not finish uploading in {int(timeout_s)} s",
                                        exit_code=9, retryable=True, next_action="open the doc and check the timeline")
            placed.append(f.name)
            size = f.stat().st_size
            t = time.time()
            while time.time() - t < 30:  # bind by Drive's own reply: same name, same byte count
                hits = [d for d in done if d["name"] == f.name and d["size"] == size]
                if hits:
                    self.uploaded[f.name] = hits[-1]["id"]
                    break
                await pg.wait_for_timeout(1000)
            await pg.wait_for_timeout(1500)
        for r in reads:
            r.cancel()
        return placed

    async def capture_ref_body(self, doc_id: str, images: list[Path], marker: str, *, timeout_s: float = 180) -> list:
        """Let the editor build an Omni reference-image request, and stop it before it leaves.

        The editor uploads each image (agreeing to the Workspace image-content terms when they pop up),
        puts the chips in the prompt, and on panel.generate builds the 376 body with its encrypted image refs.
        The request is aborted in the browser, so nothing is sent or charged; the caller patches the
        prompt (typed here as `marker`), seconds and aspect, and sends it through the ledger."""
        pg = await self._open_editor(doc_id)
        seen = len(self.fenced)
        hit: dict | None = None
        try:
            panel = pg.get_by_role("button", name=_ui("editor.ai_clip"))
            if await panel.first.get_attribute("aria-pressed") != "true":
                await panel.first.click(timeout=15_000)
            add = pg.get_by_role("button", name=_ui("panel.ingredients"))
            await _open_prompt_card(pg, add)
            for i, img in enumerate(images, 1):
                await self._add_ref_image(pg, Path(img))
                try:
                    await pg.get_by_role("button", name=_ui("panel.remove_image", i=i)).wait_for(timeout=timeout_s * 1000)
                except Exception as e:  # noqa: BLE001
                    raise errors.ui_drift(f"reference image {i} did not attach: {type(e).__name__}",
                                          action="panel.remove_image", got=await _controls(pg)) from e
            box = pg.get_by_role("textbox", name=_ui("panel.prompt"))
            await box.first.click(timeout=15_000)
            await pg.keyboard.press("End")
            await pg.keyboard.type(" " + marker, delay=20)
            await pg.wait_for_timeout(800)
            await pg.get_by_role("button", name=_ui("panel.generate")).click(timeout=15_000)
            t = time.time()
            while time.time() - t < 30:
                hit = next((f for f in self.fenced[seen:] if "/genai/" in f["url"]), None)
                if hit and hit["aborted"]:
                    break
                await pg.wait_for_timeout(500)
        except BaseException as e:
            try:  # keep what the editor looked like, for whoever fixes the selectors
                shot = paths.debug_dir() / f"ref-panel-{int(time.time())}.png"
                await pg.screenshot(path=str(shot))
                os.chmod(shot, 0o600)
            except Exception:  # noqa: BLE001
                pass
            if isinstance(e, Exception) and not isinstance(e, errors.GvidsError):
                raise errors.ui_drift(f"reference-image panel: {type(e).__name__}: {str(e)[:160]}",
                                      action="panel.ingredients", got=await _controls(pg)) from e
            raise
        finally:  # the fence stays; this page goes, so nothing it queued can be retried later
            try:
                await self.ctx.new_page()
                await pg.close()
            except Exception:  # noqa: BLE001
                pass
        if hit and not hit["aborted"]:
            raise errors.GvidsError("capture.unconfirmed", "the editor's own generate request was not confirmed "
                                    "stopped; it may have been sent and charged", exit_code=61, charged="unknown",
                                    next_action="read `gvids quota` and the Vids doc before anything else")
        try:
            body = json.loads(hit["body"] or "null") if hit else None
        except ValueError:
            body = None
        if not isinstance(body, list):
            raise errors.wire_shape("the editor built no generate request", got=body)
        return body

    async def _add_ref_image(self, pg: Page, img: Path) -> None:
        """panel.ingredients ▸ panel.upload one image; the first time a profile does this Google asks to agree to
        its image terms."""
        await pg.get_by_role("button", name=_ui("panel.ingredients")).click(timeout=15_000)
        await pg.wait_for_timeout(1200)
        up = pg.get_by_role("button", name=_ui("panel.upload"))
        try:
            async with pg.expect_file_chooser(timeout=8_000) as fc:
                await up.first.click(timeout=15_000)
            await (await fc.value).set_files(str(img))
            return
        except Exception:  # noqa: BLE001 - the terms dialog came up instead of the file chooser
            pass
        dlg = pg.get_by_role("dialog").filter(has=pg.get_by_role("button", name=_ui("dialog.agree")))
        if not await dlg.count():
            raise errors.ui_drift("panel.upload opened neither a file chooser nor the terms dialog",
                                  action="panel.upload", got=await _controls(pg))
        title = (await dlg.first.get_attribute("aria-label")) or (await dlg.first.inner_text())[:120]
        if not _ui("dialog.image_terms").search(title):  # only Google's image-content terms are agreed to here
            raise errors.ui_drift(f"an unexpected dialog asked to agree: {title[:80]!r}", action="dialog.image_terms",
                                  got=await _controls(pg))
        agree = dlg.first.get_by_role("button", name=_ui("dialog.agree"))
        try:
            async with pg.expect_file_chooser(timeout=8_000) as fc:
                await agree.first.click(timeout=5_000)
            await (await fc.value).set_files(str(img))
            return
        except Exception:  # noqa: BLE001 - agreed, but the chooser did not follow: open it again
            pass
        await pg.wait_for_timeout(1500)
        if not await up.count():
            await pg.get_by_role("button", name=_ui("panel.ingredients")).click(timeout=15_000)
            await pg.wait_for_timeout(1200)
        async with pg.expect_file_chooser(timeout=15_000) as fc:
            await up.first.click(timeout=15_000)
        await (await fc.value).set_files(str(img))

    async def drive_ids_in_doc(self, doc_id: str) -> list[str]:
        """Every Drive media id the editor streams when the doc opens (fallback to find an upload)."""
        seen: list[str] = []
        pg = await self._open_editor(doc_id)
        pg.on("request", lambda r: _note_drive_id(r.url, seen))
        await pg.reload()
        await pg.wait_for_timeout(12_000)
        return seen


async def _open_prompt_card(pg: Page, add, wait_s: float = 30) -> None:
    """The AI-clip panel often opens with its prompt card collapsed, and sometimes draws it late (seen live: an 8 s
    wait then one Expand look missed it). Poll: as soon as panel.ingredients shows, done; while only
    panel.expand shows, click it (again after 3 s if the click was swallowed)."""
    more = pg.get_by_role("button", name=_ui("panel.expand"))
    t, clicked = time.time(), 0.0
    while time.time() - t < wait_s:
        if await add.count() and await add.first.is_visible():
            return
        if await more.count() and time.time() - clicked > 3:
            try:
                await more.first.click(timeout=3_000)
                clicked = time.time()
            except Exception:  # noqa: BLE001 - redrawn under the click: look again
                pass
        await pg.wait_for_timeout(500)
    await add.first.wait_for(timeout=1_000)  # raises the locator's own timeout for the caller's drift report


async def _controls(pg: Page) -> dict:
    """What the page offers instead (names only go as far as drift.record, which keeps just their count)."""
    out = {}
    for role in ("button", "dialog", "menuitem"):
        try:  # a hung page must not hold the drift report up: evaluate_all itself has no timeout
            out[role] = [n for n in await asyncio.wait_for(pg.get_by_role(role).evaluate_all(
                "els => els.map(e => e.getAttribute('aria-label') || e.innerText || '')"), 5) if n][:200]
        except Exception:  # noqa: BLE001
            out[role] = None
    return out


_UPLOAD = re.compile(r"^https://docs\.google\.com/upload/videos/resumable")


def upload_entries(reply) -> list[dict]:
    """Files a finished Drive upload reply names: {id, name, size, service} (Drive file id = the clip's media id)."""
    out = []

    def walk(o) -> None:
        if isinstance(o, dict):
            c = o.get("customerSpecificInfo")
            if isinstance(c, dict) and c.get("id") and c.get("name"):
                try:
                    size = int(c.get("sizeBytes"))
                except (TypeError, ValueError):
                    size = -1
                out.append({"id": c["id"], "name": c["name"], "size": size, "service": c.get("serviceId")})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(reply)
    return out


_GENAI_HOST = re.compile(r"^https://appsgenaiserver-pa\.clients6\.google\.com/")
_DRIVE_MEDIA = re.compile(r"/drive/media/([A-Za-z0-9_-]{25,})/playback")


def _note_drive_id(url: str, seen: list[str]) -> None:
    m = _DRIVE_MEDIA.search(url)
    if m and m.group(1) not in seen:
        seen.append(m.group(1))
