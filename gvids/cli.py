"""gvids: Google Vids from the terminal or a coding agent.

With --json every command prints exactly one JSON object on stdout (progress goes to stderr). Every result
carries `schema_version: 1` and `ok`; a failure also carries `error`, `exit_code`, `charged` (no|yes|unknown)
and `next_action`. Anything that spends quota prints its budget first and needs a yes: interactively, or
`--yes`. In --json mode there is no prompt, so a spend without --yes is refused (exit 2) before anything
is sent.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import click

from . import __version__, admission, errors, guard, ops, paths, wire
from .session import Session
from .store import Store

SCHEMA_VERSION = 1
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PROFILE_HELP = "which signed-in Google account (gvids auth login NAME); default: default"


# ---------------------------------------------------------------- output
def _clean(x):
    """No e-mail address, cookie value or signed link ever leaves in --json output."""
    if isinstance(x, str):
        return guard.redact_secrets(x)
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return x


def emit(result: dict, *, json_mode: bool) -> None:
    out = {"schema_version": SCHEMA_VERSION, **_clean(result)}
    out.setdefault("ok", True)
    if json_mode:
        click.echo(json.dumps(out, ensure_ascii=False))
        return
    for k, v in out.items():
        if k == "schema_version":
            continue
        click.echo(f"{k}: {v if not isinstance(v, (list, dict)) else json.dumps(v, ensure_ascii=False)}")


def _note_drift(e: errors.GvidsError) -> str | None:
    """Vids changed under us: keep the shapes (never the values) and return the repair brief."""
    d = getattr(e, "drift", None)
    if d is None or e.code not in ("ui.selector_drift", "wire.rejected", "wire.shape_changed"):
        return None
    try:
        from . import drift
        f = drift.record(d.get("where") or e.code, d.get("expected"), d.get("got"), kind=d.get("kind", "wire"),
                         action=d.get("action"), pair=d.get("pair", "expected/got"))
        e.detail["drift_file"] = str(f)
        return drift.brief(f)
    except Exception:  # noqa: BLE001 - the drift note is a courtesy; the error itself must still come out
        return None


def fail(e: errors.GvidsError, json_mode: bool):
    brief = _note_drift(e)
    out = json.dumps({"schema_version": SCHEMA_VERSION, **_clean(e.to_dict())}, ensure_ascii=False)
    click.echo(out, err=not json_mode)
    if brief and not json_mode:
        click.echo("\n" + brief, err=True)
    sys.exit(e.exit_code)


def confirm_spend(cost: dict[str, int], *, yes: bool, json_mode: bool) -> None:
    """The one gate in front of every charge. Prints the budget; --yes or an interactive yes lets it through."""
    cost = {k: v for k, v in cost.items() if v}
    if not cost or yes:
        return
    if json_mode or not sys.stdin.isatty():
        raise errors.spend_not_confirmed(cost)
    click.echo("This will spend: " + ", ".join(f"{v} {k}" for k, v in cost.items()), err=True)
    if not click.confirm("Go ahead?", default=False, err=True):
        raise errors.spend_not_confirmed(cost)


def _dump_tasks(why: str) -> Path | None:
    """Write every asyncio task's stack to $GVIDS_HOME/debug, so a hang says where it is."""
    try:
        f = paths.debug_dir() / f"stall-{os.getpid()}-{int(time.time())}.txt"
        with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(f"{why}\nargv: {' '.join(sys.argv[1:3])}\n\n")
            for task in asyncio.all_tasks():
                task.print_stack(file=fh)
                fh.write("\n")
        return f
    except Exception:  # noqa: BLE001
        return None


async def _watched(coro_fn, limit_s: float | None):
    """Run the command; every GVIDS_DUMP_S without an answer, dump the stacks; past limit_s, cancel it."""
    dump_s = float(os.environ.get("GVIDS_DUMP_S", "900"))
    task = asyncio.ensure_future(coro_fn())
    t0 = time.time()
    while True:
        left = None if limit_s is None else max(0.0, limit_s - (time.time() - t0))
        done, _ = await asyncio.wait({task}, timeout=dump_s if left is None else min(dump_s, left))
        if task in done:
            return task.result()
        waited = round(time.time() - t0)
        f = _dump_tasks(f"no answer after {waited} s")
        if limit_s is not None and time.time() - t0 >= limit_s:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise errors.GvidsError("stalled", f"no answer in {waited} s; stacks in {f}", exit_code=61,
                                    charged="unknown",
                                    next_action="`gvids jobs list` for anything left unsettled; read the stack dump")


def run(coro_fn, json_mode: bool, limit_s: float | None = 6000):
    """Run one command: one JSON object on stdout with --json, a non-zero exit on failure.

    limit_s caps one command (GVIDS_STALL_S overrides it): an hour of hourly-cap wait plus the slowest
    generation fits under it. batch and film make pass None."""
    if limit_s is not None:
        limit_s = float(os.environ.get("GVIDS_STALL_S", limit_s))
    try:
        res = asyncio.run(_watched(coro_fn, limit_s))
    except errors.GvidsError as e:
        fail(e, json_mode)
    except KeyboardInterrupt:
        fail(errors.GvidsError("interrupted", "stopped by Ctrl-C", exit_code=130, charged="unknown",
                               next_action="`gvids jobs list` shows any attempt left unsettled; rerunning the same "
                                           "command will not resend an unsettled input"), json_mode)
    except Exception as e:  # noqa: BLE001 - never a bare traceback for callers that parse stdout
        fail(errors.internal(e), json_mode)
    emit(res, json_mode=json_mode)
    return res


def _sync(fn):
    async def go():
        return fn()
    return go


@click.group()
@click.version_option(__version__)
@click.option("--json", "json_mode", is_flag=True, help="one JSON object on stdout; spends need --yes")
@click.pass_context
def main(ctx: click.Context, json_mode: bool) -> None:
    """Make short explainer films with Google Vids (needs Google AI Pro or Ultra)."""
    ctx.obj = {"json": json_mode}


# ---------------------------------------------------------------- one profile, politely
async def with_profile(st: Store, profile: str, fn, *, headed: bool = False, **kw) -> dict:
    """Run one ops call on PROFILE: cooling gate, lease, launch spacing and hourly cap, then the call."""
    admission.gate(st, profile)  # cheap: do not even open a cooling profile
    try:
        async with Session(profile, headless=not headed) as s:
            try:
                await admission.wait_launch(st, profile)
                res = await fn(s, st, **kw)
            finally:
                admission.mark_done(st, profile)  # before the lease goes: the next one waits its spacing from here
    except errors.GvidsError as e:
        if e.code == "remote.refused" and "cooling" not in e.detail:
            e.detail["cooling"] = admission.record_refusal(st, profile, e.message)
        raise
    res.setdefault("profile", profile)
    return res


# ---------------------------------------------------------------- account
@main.group()
def auth() -> None:
    """Sign a profile in to Google (you sign in; gvids only opens the window)."""


def _signed_in(d: Path) -> bool:
    """Read-only look at the profile's cookie store: is there a Google session cookie yet?"""
    import sqlite3
    for db in (d / "Default" / "Network" / "Cookies", d / "Default" / "Cookies"):
        if not db.is_file():
            continue
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
            r = c.execute("SELECT 1 FROM cookies WHERE name=? AND host_key LIKE '%google.com'",
                          ("SAP" + "ISID",)).fetchone()
            c.close()
            if r:
                return True
        except sqlite3.Error:
            pass
    return False


def _remember_account(d: Path) -> None:
    """Keep the signed-in address in the profile folder (local only, never printed) so a session refresh can
    pick it on Google's account chooser."""
    try:
        acc = json.loads((d / "Default" / "Preferences").read_text()).get("account_info") or []
    except (OSError, ValueError):
        return
    if len(acc) == 1 and acc[0].get("email"):
        f = d / ".gvids_account"
        with os.fdopen(os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(acc[0]["email"].lower())


LOGIN_ARGS = ["--no-first-run", "--no-default-browser-check", "--window-size=1500,1000", "--window-position=0,0",
              "--password-store=basic", "--use-mock-keychain", "--disable-features=CloudSyncedFolderChecker"]
LOGIN_URL = "https://accounts.google.com/ServiceLogin?continue=https://docs.google.com/videos/u/0/"
CLOSE_AFTER_S = 60
SIGNED_IN_NOTE = ("Signed in. The Chrome window closes by itself in {s} s and gvids carries on. If Vids shows its "
                  "terms or a welcome box, click Agree before then; to go on now, close the window or press Enter "
                  "here.\n已登录。Chrome 窗口 {s} 秒后自动关闭，gvids 接着往下走。如果看到 Vids 条款或欢迎框，请在"
                  "这之前点同意；想马上继续，关掉窗口或在这里按回车。")
# The same step, said where the person is looking: they are in the browser, not the terminal.
SIGNED_IN_BANNER = ("Signed in. This window closes in {s} s; click Agree on any Vids terms first. "
                    "已登录，窗口 {s} 秒后自动关闭；有 Vids 条款先点同意。")


def _desktop_notify():
    """A one-line desktop notification on macOS; None elsewhere. The message goes in as an argument, never as
    script text, and a failure to show it is ignored."""
    if sys.platform != "darwin":
        return None

    def notify(msg: str) -> None:
        try:
            subprocess.run(["osascript", "-e", "on run argv", "-e",
                            'display notification (item 1 of argv) with title "gvids" sound name "Glass"',
                            "-e", "end run", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    return notify


async def login_window(proc, d: Path, timeout: float, *, signed_in=None, enter_pressed=None, notify=None,
                       poll_s: float = 2.0, close_after: float = CLOSE_AFTER_S) -> bool:
    """Wait for the person to sign in. Once they are, say so in the terminal and, through notify, on the
    desktop, then close the window by itself after close_after seconds (time to click Agree on Vids terms),
    or sooner if they close it or press Enter. Before sign-in only the timeout closes it."""
    signed_in = signed_in or _signed_in
    t0, at = time.monotonic(), None
    while time.monotonic() - t0 < timeout and proc.poll() is None:
        if at is None and signed_in(d):
            at = time.monotonic()
            s = max(0, round(close_after))
            click.echo(SIGNED_IN_NOTE.format(s=s), err=True)
            if notify is not None:
                notify(SIGNED_IN_BANNER.format(s=s))
        if at is not None and (time.monotonic() - at >= close_after
                               or (enter_pressed is not None and enter_pressed())):
            break
        await asyncio.sleep(poll_s if at is None else min(poll_s, max(0.0, close_after - (time.monotonic() - at))))
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
    return signed_in(d)


def _enter_reader():
    """A non-blocking 'was Enter pressed' check for a terminal; None when stdin is not a terminal."""
    if not sys.stdin.isatty():
        return None
    import select

    def pressed() -> bool:
        r, _, _ = select.select([sys.stdin], [], [], 0)
        if r:
            sys.stdin.readline()
            return True
        return False
    return pressed


def _available(buckets: dict[str, int]) -> list[str]:
    return [f.kind for f in wire.all_features()
            if f.bucket_key is None or buckets.get(f.bucket_key, 0) > 0]


@auth.command("login")
@click.argument("profile", default="default")
@click.option("--timeout", default=900, show_default=True, help="seconds to wait for you to sign in")
@click.option("--close-after", default=CLOSE_AFTER_S, show_default=True, type=click.IntRange(0, 900),
              help="once signed in, seconds before the window closes by itself (time to accept Vids terms)")
@click.pass_obj
def auth_login(obj, profile, timeout, close_after) -> None:
    """Open a plain Chrome window on PROFILE for you to sign in to Google, then check Vids answers."""
    from .profile_lease import ProfileLease

    async def go():
        chrome = paths.chrome_path()
        d = paths.private_dir(paths.profile_dir(profile))
        lease = ProfileLease(d)
        await lease.aacquire()
        try:
            click.echo(f"Sign in to Google in the Chrome window that opens (profile {profile}).", err=True)
            # A plain Chrome (no automation flags), so Google allows the sign-in. --use-mock-keychain matches
            # what Playwright uses later, so the cookies stay readable.
            proc = subprocess.Popen([str(chrome), f"--user-data-dir={d}", *LOGIN_ARGS, LOGIN_URL],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            ok = await login_window(proc, d, timeout, enter_pressed=_enter_reader(), notify=_desktop_notify(),
                                    close_after=close_after)
        finally:
            lease.release()
        if not ok:
            raise errors.not_signed_in(profile)
        _remember_account(d)
        try:
            async with Session(profile) as s:  # confirm headless, with the same requests gvids uses
                q = await ops.quota(s, Store())
        except errors.GvidsError as e:
            if e.code == "remote.refused":
                admission.record_refusal(Store(), profile, e.message)
            if e.code in ("remote.refused", "wire.rejected", "auth.signed_out"):
                e.next_action = ("run `gvids auth login` again and, in the window, accept any Vids terms; "
                                 "Vids needs Google AI Pro or Ultra")
            raise
        buckets = {x.name: x.remaining for x in q}
        return {"ok": True, "profile": profile, "signed_in": True, "buckets": buckets,
                "features": _available(buckets)}
    run(go, obj["json"], limit_s=timeout + close_after + 600)


@main.command()
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--headed", is_flag=True)
@click.pass_obj
def quota(obj, profile, headed) -> None:
    """Every Vids quota bucket and when it resets (spends nothing)."""
    async def go():
        st = Store()
        try:
            async with Session(profile, headless=not headed) as s:
                q = await ops.quota(s, st)
        except errors.GvidsError as e:
            if e.code == "remote.refused":
                e.detail["cooling"] = admission.record_refusal(st, profile, e.message)
            raise
        now = time.time()
        rows = [{"bucket": x.name, "remaining": x.remaining, "limit": x.limit, "unlimited": x.unlimited,
                 "resets_at": x.resets_at,
                 "resets_in_days": round((x.resets_at - now) / 86400, 1) if x.resets_at else None} for x in q]
        return {"ok": True, "profile": profile, "quota": rows}
    if obj["json"]:
        run(go, True)
        return
    res = _quiet_run(go)
    click.echo(f"profile {profile}")
    for r in res["quota"]:
        days = f"resets in {r['resets_in_days']} d" if r["resets_in_days"] is not None else ""
        click.echo(f"  {r['bucket']:<15} {r['remaining']:>6} / {r['limit']:<6} {days}")


def _quiet_run(go):
    try:
        return asyncio.run(_watched(go, float(os.environ.get("GVIDS_STALL_S", 6000))))
    except errors.GvidsError as e:
        fail(e, False)
    except Exception as e:  # noqa: BLE001
        fail(errors.internal(e), False)


@main.command()
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--clear", is_flag=True, help="lift the cooldown by hand (after you have looked at why)")
@click.option("--yes", is_flag=True, help="confirm --clear without a prompt")
@click.pass_obj
def cooling(obj, profile, clear, yes) -> None:
    """Show whether PROFILE is cooling down after a refusal; --clear lifts it."""
    def go():
        st = Store()
        if clear:
            if not yes:
                if obj["json"] or not sys.stdin.isatty():
                    raise errors.usage("--clear needs --yes without a terminal",
                                       next_action="look at why Google refused first; then "
                                                   "`gvids cooling --clear --yes`")
                if not click.confirm("Lift the cooldown now? Google refused this account recently.", default=False,
                                     err=True):
                    raise errors.usage("not cleared", next_action="`gvids cooling` shows when it lifts by itself")
            return {"ok": True, "profile": profile, "cleared": admission.clear_cooling(st, profile)}
        s = admission.cooling_status(st, profile)
        if s["until"]:
            s["until_local"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(s["until"]))
        return {"ok": True, **s}
    run(_sync(go), obj["json"])


# ---------------------------------------------------------------- generation
@main.command()
@click.argument("text", required=False)
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("-v", "--voice", default=wire.VOICE_DEFAULT, show_default=True, help="Gemini TTS voice name")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--from-file", "from_file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="one line per sentence; sent as ONE request (one submit), then split at the pauses")
@click.option("--split", "split_dir", type=click.Path(file_okay=False, path_type=Path),
              help="with --from-file: write one WAV per line into this folder")
@click.option("--force", is_flag=True)
@click.option("--headed", is_flag=True)
@click.pass_obj
def narrate(obj, text, profile, voice, out, from_file, split_dir, force, headed) -> None:
    """Narration (Gemini TTS) to a WAV. Chinese and English work; Pro/Ultra do not meter it."""
    if bool(text) == bool(from_file):
        fail(errors.usage("give TEXT or --from-file (not both)"), obj["json"])
    if split_dir and not from_file:
        fail(errors.usage("--split goes with --from-file"), obj["json"])
    async def go():
        nonlocal text
        lines = None
        if from_file:
            try:
                lines = [l.strip() for l in from_file.read_text().splitlines() if l.strip()]
            except (OSError, UnicodeDecodeError) as e:
                raise errors.usage(f"cannot read {from_file.name}: {e}", next_action="give a UTF-8 text file") from e
            if not lines:
                raise errors.usage(f"{from_file.name} has no lines", next_action="one sentence per line")
            from .film.plan import joined_text
            text = joined_text(lines)
        st = Store()
        r = await with_profile(st, profile, ops.narration, headed=headed, text=text, voice=voice, out=out,
                               force=force)
        if split_dir:
            from .film.narration_split import split
            parts, warnings = split(Path(r["file"]), len(lines), lines, split_dir)
            r.update(parts=[str(p) for p in parts], warnings=warnings)
        return r
    run(go, obj["json"])


@main.command()
@click.argument("text")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("-a", "--avatar", "who", default="jingle", show_default=True,
              help="preset actor (`gvids avatars`); cartoon ones avoid realistic faces")
@click.option("-v", "--voice", help="Gemini TTS voice; defaults to the actor's own when known")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True, help="agree to the spend (1 avatar video)")
@click.option("--force", is_flag=True)
@click.option("--headed", is_flag=True)
@click.pass_obj
def avatar(obj, text, profile, who, voice, out, yes, force, headed) -> None:
    """Talking avatar video: TEXT (Chinese works) spoken by a preset actor, lip-synced."""
    async def go():
        confirm_spend({"avatar_videos": 1}, yes=yes, json_mode=obj["json"])
        return await with_profile(Store(), profile, ops.avatar, headed=headed, text=text, avatar=who, voice=voice,
                                  out=out, force=force)
    run(go, obj["json"])


@main.command()
@click.pass_obj
def avatars(obj) -> None:
    """The preset avatar catalog (actor ids from the Vids avatar dialog)."""
    run(_sync(lambda: {"ok": True, "avatars": wire.AVATARS_124, "known_voices": wire.AVATAR_VOICE}), obj["json"])


@main.command()
@click.argument("prompt")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--song", "full_song", is_flag=True, help="a full song (songs quota) instead of a 30 s clip")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True, help="agree to the spend (1 clip or song)")
@click.option("--force", is_flag=True)
@click.option("--headed", is_flag=True)
@click.pass_obj
def music(obj, prompt, profile, full_song, out, yes, force, headed) -> None:
    """Music (Lyria) to a WAV. Default is a 30 s clip; say "instrumental, no vocals" for a bed."""
    async def go():
        confirm_spend({"music_songs" if full_song else "music_clips": 1}, yes=yes, json_mode=obj["json"])
        return await with_profile(Store(), profile, ops.music, headed=headed, prompt=prompt, full_song=full_song,
                                  out=out, force=force)
    run(go, obj["json"])


@main.command()
@click.argument("prompt")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--aspect", type=click.Choice(list(wire.IMAGE_ASPECT)), help="omit to let Vids choose")
@click.option("--style", type=click.Choice(list(wire.IMAGE_STYLE)), help="Vids preset style")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True, help="agree to the spend (1 image)")
@click.option("--force", is_flag=True)
@click.option("--headed", is_flag=True)
@click.pass_obj
def image(obj, prompt, profile, aspect, style, out, yes, force, headed) -> None:
    """Text to image (full-size PNG; Vids marks it with its sparkle bottom right)."""
    async def go():
        confirm_spend({"images": 1}, yes=yes, json_mode=obj["json"])
        return await with_profile(Store(), profile, ops.image, headed=headed, prompt=prompt, aspect=aspect,
                                  style=style, out=out, force=force)
    run(go, obj["json"])


@main.group()
def omni() -> None:
    """Omni (Gemini Omni Flash) video clips: t2v, extend, edit."""


@omni.command("t2v")
@click.argument("prompt")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("-s", "--seconds", type=click.IntRange(3, 15), default=8, show_default=True)
@click.option("--portrait", "orientation", flag_value="portrait")
@click.option("--landscape", "orientation", flag_value="landscape", default=True)
@click.option("--1080p", "resolution", flag_value="1080p")
@click.option("--720p", "resolution", flag_value="720p", default=True)
@click.option("-i", "--image", "images", multiple=True, type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="reference image (repeat for up to 3; the prompt can call them 图片 1 / image 1 …)")
@click.option("--take", type=click.IntRange(1, 20), default=1, show_default=True,
              help="candidate number: --take 2 makes a second, separate clip of the same prompt")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--yes", is_flag=True, help="agree to the spend (SECONDS of video)")
@click.option("--force", is_flag=True, help="generate again even if this exact input already succeeded")
@click.option("--headed", is_flag=True)
@click.pass_obj
def omni_t2v(obj, prompt, profile, seconds, orientation, resolution, images, take, out, yes, force, headed) -> None:
    """Text (plus optional reference images) to video. Charges SECONDS of video quota."""
    async def go():
        confirm_spend({"video_seconds": seconds}, yes=yes, json_mode=obj["json"])
        st = Store()
        if images:
            return await with_profile(st, profile, ops.omni_i2v, headed=headed, images=list(images), prompt=prompt,
                                      seconds=seconds, orientation=orientation, resolution=resolution, take=take,
                                      out=out, force=force)
        return await with_profile(st, profile, ops.omni_t2v, headed=headed, prompt=prompt, seconds=seconds,
                                  orientation=orientation, resolution=resolution, take=take, out=out, force=force)
    run(go, obj["json"])


def _clip_command(mode: str):
    @click.argument("clip", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.argument("prompt")
    @click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
    @click.option("-s", "--seconds", type=click.IntRange(3, 15),
                  help="extend: seconds to add (default 8); edit always keeps the source length")
    @click.option("--portrait", "orientation", flag_value="portrait")
    @click.option("--landscape", "orientation", flag_value="landscape")
    @click.option("--1080p", "resolution", flag_value="1080p")
    @click.option("--720p", "resolution", flag_value="720p", default=True)
    @click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
    @click.option("--yes", is_flag=True, help="agree to the spend")
    @click.option("--force", is_flag=True)
    @click.option("--headed", is_flag=True)
    @click.pass_obj
    def cmd(obj, clip, prompt, profile, seconds, orientation, resolution, out, yes, force, headed) -> None:
        async def go():
            need = seconds or (8 if mode == "extend" else max(3, min(15, round(ops._probe(clip)[0]))))
            confirm_spend({"video_seconds": need}, yes=yes, json_mode=obj["json"])
            return await with_profile(Store(), profile, ops.omni_clip, headed=headed, clip=clip, prompt=prompt,
                                      mode=mode, seconds=seconds, orientation=orientation, resolution=resolution,
                                      out=out, force=force)
        run(go, obj["json"])
    cmd.__doc__ = ("Omni modify a local clip by prompt (keeps its length; uploads it once)." if mode == "edit"
                   else "Omni extend a local clip by SECONDS. The output is the source plus the new part; "
                        "only the new seconds are charged. Sources over 15 MB go up as a proxy.")
    return cmd


omni.command("edit")(_clip_command("edit"))
omni.command("extend")(_clip_command("extend"))


# ---------------------------------------------------------------- batch
BATCH_KINDS = ("omni", "narration", "music", "image", "avatar")


BATCH_TEXT = {"omni": "prompt", "narration": "text", "music": "prompt", "image": "prompt", "avatar": "text"}


def _whole(v, where: str, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise errors.usage(f"{where}: must be a whole number {lo}..{hi}")
    return v


def check_batch_item(it, where: str) -> None:
    """Every line is checked before anything is priced or sent: a bad line must not shrink the budget."""
    if not isinstance(it, dict):
        raise errors.usage(f"{where}: each line must be a JSON object")
    kind = it.get("kind", "omni")
    if kind not in BATCH_KINDS:
        raise errors.usage(f"{where}: unknown kind {kind!r} ({' | '.join(BATCH_KINDS)})")
    key = BATCH_TEXT[kind]
    if not isinstance(it.get(key), str) or not it[key].strip():
        raise errors.usage(f"{where}: {kind} needs a non-empty {key!r}")
    if kind == "omni":
        _whole(it.get("seconds", 8), f"{where}.seconds", 3, 15)
        _whole(it.get("take", 1), f"{where}.take", 1, 1000)
        o, r = it.get("orientation", "landscape"), it.get("resolution", "720p")
        if not (isinstance(o, str) and isinstance(r, str)) or (o, r) not in wire.ASPECT:
            raise errors.usage(f"{where}: orientation landscape|portrait and resolution 720p|1080p, got {o!r} {r!r}")
    for field, known in (("aspect", wire.IMAGE_ASPECT), ("style", wire.IMAGE_STYLE)):
        v = it.get(field)
        if kind == "image" and v is not None and not (isinstance(v, str) and v in known):
            raise errors.usage(f"{where}.{field}: one of {' | '.join(known)}")
    if kind == "music" and not isinstance(it.get("song", False), bool):
        raise errors.usage(f"{where}.song: true or false")
    if kind == "avatar" and not (isinstance(it.get("avatar", "jingle"), str) and it.get("avatar", "jingle") in wire.AVATARS_124):
        raise errors.usage(f"{where}.avatar: one of {', '.join(wire.AVATARS_124)}")
    for field in ("voice",):
        if it.get(field) is not None and not (isinstance(it[field], str) and it[field].strip()):
            raise errors.usage(f"{where}.{field}: a voice name")


def batch_budget(items: list[dict]) -> dict[str, int]:
    b: dict[str, int] = {}

    def add(k, n):
        b[k] = b.get(k, 0) + n
    for i, it in enumerate(items):
        check_batch_item(it, f"line {i + 1}")
        kind = it.get("kind", "omni")
        if kind == "omni":
            add("video_seconds", it.get("seconds", 8))
        elif kind == "image":
            add("images", 1)
        elif kind == "music":
            add("music_songs" if it.get("song") else "music_clips", 1)
        elif kind == "avatar":
            add("avatar_videos", 1)
        elif kind != "narration":
            raise errors.usage(f"unknown kind {kind!r} ({' | '.join(BATCH_KINDS)})")
    return {k: v for k, v in b.items() if v}


@main.command()
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--out-dir", type=click.Path(file_okay=False, path_type=Path))
@click.option("--dry-run", is_flag=True, help="print the whole batch's budget and stop; nothing is sent")
@click.option("--yes", is_flag=True, help="agree to the batch's budget")
@click.pass_obj
def batch(obj, manifest, profile, out_dir, dry_run, yes) -> None:
    """Run a JSONL manifest; each line {"id", "kind": omni|narration|music|image|avatar, ...}.

    omni: prompt, seconds, orientation, resolution · narration: text, voice · music: prompt, song ·
    image: prompt, aspect, style · avatar: text, avatar, voice. kind defaults to omni.

    Re-running resumes: finished items are reused, not regenerated. The batch stops at the first unknown
    outcome or unsettled earlier submit (exit 61), and at a refusal or cooldown (10, after which the
    manifest is held for 30 min)."""
    import fcntl  # POSIX only; imported here so the rest of the CLI loads anywhere

    async def go():
        st = Store()
        bid = manifest.stem
        try:
            items = [json.loads(l) for l in manifest.read_text().splitlines() if l.strip()]
        except ValueError as e:
            raise errors.usage(f"{manifest.name} is not JSONL: {e}") from e
        for i, it in enumerate(items):
            check_batch_item(it, f"line {i + 1}")
        ids = [str(it.get("id", i)) for i, it in enumerate(items)]
        bad = [i for i in ids if not ID_RE.fullmatch(i)]
        if bad:
            raise errors.usage(f"ids must match {ID_RE.pattern}: {bad[:5]}")
        if len(set(ids)) != len(ids):
            raise errors.usage("duplicate ids in the manifest")
        budget = batch_budget(items)
        if dry_run:
            return {"ok": True, "dry_run": True, "total": len(items), "budget": budget}
        confirm_spend(budget, yes=yes, json_mode=obj["json"])
        dest_dir = out_dir or manifest.parent
        dest_dir.mkdir(parents=True, exist_ok=True)
        mkey = hashlib.sha1(str(manifest.resolve()).encode()).hexdigest()[:16]

        def held():
            if (h := st.hold(f"batch:{mkey}")):
                return errors.GvidsError("batch.held", f"{manifest.name} stopped on refusals; reopens at "
                                         f"{time.strftime('%H:%M', time.localtime(h['until']))}", exit_code=10,
                                         next_action="wait it out; a reopened batch would restart the refusal count")
            return None
        if (e := held()):
            raise e
        lock_fd = os.open(paths.locks_dir() / f"batch-{mkey}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock_fd)
            raise errors.GvidsError("batch.locked", f"another gvids is running {manifest.name}", exit_code=11,
                                    retryable=True)
        if (e := held()):  # again under the lock: a run that just ended may have set it
            os.close(lock_fd)
            raise e
        res, stop = [], None
        try:
            for it, tid in zip(items, ids):
                kind = it.get("kind", "omni")
                ext = {"narration": "wav", "music": "wav", "image": "png"}.get(kind, "mp4")
                common = dict(out=dest_dir / f"{tid}.{ext}", batch=bid, task=tid)
                try:
                    if kind == "omni":
                        r = await with_profile(st, profile, ops.omni_t2v, prompt=it["prompt"],
                                               seconds=int(it.get("seconds", 8)),
                                               orientation=it.get("orientation", "landscape"),
                                               resolution=it.get("resolution", "720p"), take=int(it.get("take", 1)),
                                               **common)
                    elif kind == "narration":
                        r = await with_profile(st, profile, ops.narration, text=it["text"],
                                               voice=it.get("voice", wire.VOICE_DEFAULT), **common)
                    elif kind == "music":
                        r = await with_profile(st, profile, ops.music, prompt=it["prompt"],
                                               full_song=bool(it.get("song")), **common)
                    elif kind == "avatar":
                        r = await with_profile(st, profile, ops.avatar, text=it["text"],
                                               avatar=it.get("avatar", "jingle"), voice=it.get("voice"), **common)
                    else:
                        r = await with_profile(st, profile, ops.image, prompt=it["prompt"], aspect=it.get("aspect"),
                                               style=it.get("style"), **common)
                    res.append({"id": tid, **r})
                except KeyError as e:
                    res.append({"id": tid, **errors.usage(f"item {tid} lacks {e}").to_dict()})
                except errors.GvidsError as e:
                    res.append({"id": tid, **e.to_dict()})
                    if e.exit_code == 61:
                        stop = e
                        break
                    if e.code == "machine.held":  # the whole machine waits; the manifest is not to blame
                        stop = e
                        break
                    if e.code in ("remote.refused", "profile.cooling"):
                        stop = e
                        st.set_hold(f"batch:{mkey}", admission.BATCH_HOLD_S, f"stopped on {e.code}")
                        break
        finally:
            os.close(lock_fd)
        ok = sum(1 for r in res if r.get("ok"))
        out = {"ok": ok == len(items), "done": ok, "total": len(items), "budget": budget, "items": res}
        if stop:
            out.update(stopped=stop.code, exit_code=stop.exit_code)
        return out
    res = run(go, obj["json"], limit_s=None)
    if res and not res["ok"] and not res.get("dry_run"):
        sys.exit(res.get("exit_code") or 1)


# ---------------------------------------------------------------- local compositing
@main.command()
@click.argument("timeline_file", metavar="TIMELINE.json", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-o", "--out", required=True, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--dry-run", is_flag=True, help="print the ffmpeg command and the film's length; render nothing")
@click.pass_obj
def compose(obj, timeline_file, out, dry_run) -> None:
    """Render a timeline (clips, words, narration, music, host) to MP4 with ffmpeg. No quota, no Google."""
    from .compose import render, timeline

    async def go():
        return render.render(timeline.load(timeline_file), out, dry_run=dry_run)
    run(go, obj["json"], limit_s=None)


# ---------------------------------------------------------------- a whole film from one yaml
FILM_ARG = click.argument("film_file", metavar="FILM.yaml",
                          type=click.Path(exists=True, dir_okay=False, path_type=Path))


@main.group()
def film() -> None:
    """A whole film from one FILM.yaml: plan, make, sheet, compose (see examples/oil-rig)."""


def _film(film_file: Path):
    from .film import lock, spec
    s = spec.load(film_file)
    return s, lock.load(s.lock_path)


@film.command("plan")
@FILM_ARG
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.pass_obj
def film_plan(obj, film_file, profile) -> None:
    """What the film still needs, what it will spend and roughly how long it takes. Sends nothing."""
    def go():
        from .film.plan import plan
        s, lk = _film(film_file)
        out = {"ok": True, **plan(s, lk, Store()).to_dict()}
        signed = _signed_in(paths.profile_dir(profile))  # read-only look at the cookie store; opens no browser
        out["profile"] = {"name": profile, "signed_in": signed}
        if not signed and out.get("steps") and any(st.get("status") != "done" for st in out["steps"]):
            out["warnings"] = [*out.get("warnings", []), f"profile {profile} is not signed in: run "
                               f"`gvids auth login {profile}` before `film make`"]
        return out
    run(_sync(go), obj["json"])


@film.command("make")
@FILM_ARG
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--yes", is_flag=True, help="agree to the plan's budget (required with --json)")
@click.option("--headed", is_flag=True, help="show the browser")
@click.pass_obj
def film_make(obj, film_file, profile, yes, headed) -> None:
    """Make every step the plan lists, in order, in one browser session; safe to rerun after a stop."""
    async def go():
        from .film import make
        from .film.plan import plan
        from .film.plan import spend as film_spend
        s, lk = _film(film_file)
        st = Store()
        p = plan(s, lk, st)
        confirm_spend(film_spend(p), yes=yes, json_mode=obj["json"])
        flow_ran = await make.flow_phase(s, lk, st, log=lambda m: click.echo(m, err=True))
        fx_ran, fx_warn = make.sfx_phase(s, lk, st, log=lambda m: click.echo(m, err=True))
        flow_ran += fx_ran

        def told(res: dict) -> dict:  # a missing sound effect is said, never an error
            return {**res, "warnings": [*res.get("warnings", []), *fx_warn]} if fx_warn else res
        if flow_ran:  # the lock moved on: price what is left against it
            p = plan(s, lk, st)
        if not any(x.status != "done" for x in p.steps):
            return told({"ok": True, "ran": flow_ran, "budget": {}, "lock": str(s.lock_path), "out_dir": str(s.out_dir),
                         "next": "gvids film sheet " + film_file.name, "profile": profile})
        if not any(x.status in ("pending", "stale") and x.kind not in ("split", "user_image", "sfx")
                   for x in p.steps):
            # only local work left (reusing finished files, cutting narration): no browser, no send
            res = await make.make(s, lk, None, st, yes=True, log=lambda m: click.echo(m, err=True))
            return told({**res, "ran": flow_ran + res.get("ran", []), "profile": profile})
        admission.gate(st, profile)
        try:
            async with Session(profile, headless=not headed) as sess:
                sess.admit = lambda spacing=True: admission.admitted(st, profile, spacing=spacing)
                sess.canvas_of = st.canvas_of
                res = await make.make(s, lk, sess, st, yes=True, log=lambda m: click.echo(m, err=True))
        except errors.GvidsError as e:  # a refusal outside ops (opening the film's doc) cools the profile too
            ops._cool(st, profile, e)
            raise
        res["profile"] = profile
        res["ran"] = flow_ran + res.get("ran", [])
        return told(res)
    run(go, obj["json"], limit_s=None)


@film.command("sheet")
@FILM_ARG
@click.pass_obj
def film_sheet(obj, film_file) -> None:
    """Contact sheets to look at before compose: a frame a second, the seams, narration timings."""
    def go():
        from .film.sheet import sheet
        s, lk = _film(film_file)
        return sheet(s, lk, s.out_dir / "sheet")
    run(_sync(go), obj["json"])


@film.command("compose")
@FILM_ARG
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path),
              help="default: <film>.out/<film>.mp4")
@click.option("--dry-run", is_flag=True, help="write the timeline and print the ffmpeg command; render nothing")
@click.pass_obj
def film_compose(obj, film_file, out, dry_run) -> None:
    """Write <film>.timeline.json from the yaml and its lock, then render it. No quota, no Google."""
    def go():
        from .compose import render
        from .film import to_timeline
        s, lk = _film(film_file)
        tl = to_timeline.build(s, lk)
        tl_file = to_timeline.write(s, tl)
        res = render.render(tl, out or s.out_dir / f"{s.path.stem}.mp4", dry_run=dry_run)
        res["timeline"] = str(tl_file)
        if missing := to_timeline.fx_missing(s, lk):  # said, not an error: the film is made without them
            res["warnings"] = [*res.get("warnings", []), "left out (run `gvids film make` to fetch): "
                               + ", ".join(missing)]
        return res
    run(_sync(go), obj["json"], limit_s=None)


# ---------------------------------------------------------------- sound effects
@main.group("sfx")
def sfx_group() -> None:
    """Sound effects from Openverse (CC0 and CC BY), for film.yaml's `sfx:` entries."""


@sfx_group.command("search")
@click.argument("query")
@click.option("--seconds", type=float, default=2.0, show_default=True, help="how long the effect should last")
@click.pass_obj
def sfx_search(obj, query, seconds) -> None:
    """What `sfx:` would pick for QUERY. Uses one of Openverse's 10 searches a day; a query searched before is
    read from the cache for free. Downloads nothing."""
    def go():
        from . import sfx
        s = sfx.search(query)
        pick = sfx.pick(s["results"], seconds)
        top = [{k: r.get(k) for k in ("id", "title", "duration", "license", "attribution")} for r in s["results"][:10]]
        return {"ok": True, "query": s["query"], "cached": s["cached"], "searches_left": s["searches_left"],
                "pick": None if pick is None else {k: pick.get(k) for k in ("id", "title", "duration", "license",
                                                                            "attribution", "url")},
                "results": top}
    run(_sync(go), obj["json"])


# ---------------------------------------------------------------- when Vids changes
@main.group("drift")
def drift_group() -> None:
    """What changed when Vids stopped matching gvids (shapes only), and how to fix it."""


@drift_group.command("brief")
@click.argument("drift_file", required=False, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_obj
def drift_brief(obj, drift_file) -> None:
    """The repair brief for DRIFT_FILE (default: the latest one): the file to fix and the test to add."""
    def go():
        from . import drift
        f = drift_file or drift.latest()
        if not f:
            raise errors.usage("no drift recorded", next_action="nothing to repair; drift files appear when Vids "
                                                                "changes under a command")
        return {"ok": True, "file": str(f), "brief": drift.brief(f)}
    run(_sync(go), obj["json"])


# ---------------------------------------------------------------- ledger
@main.group()
def jobs() -> None:
    """The local ledger of every submit."""


@jobs.command("list")
@click.option("-n", "limit", default=20, show_default=True)
@click.option("-p", "--profile")
@click.option("--batch")
@click.pass_obj
def jobs_list(obj, limit, profile, batch) -> None:
    def go():
        rows = Store().attempts(limit, profile, batch)
        for r in rows:
            r.pop("url", None)
            r["params"] = json.loads(r["params"])
        return {"ok": True, "jobs": rows}
    run(_sync(go), obj["json"])


@jobs.command("show")
@click.argument("attempt")
@click.pass_obj
def jobs_show(obj, attempt) -> None:
    def go():
        a = Store().attempt(attempt)
        if not a:
            raise errors.usage(f"no attempt {attempt}", next_action="`gvids jobs list` shows the attempt ids")
        a["params"] = json.loads(a["params"])
        a["url"] = bool(a.get("url"))
        return {"ok": True, "job": a}
    run(_sync(go), obj["json"])


@jobs.command("fetch")
@click.argument("attempt")
@click.option("-o", "--out", type=click.Path(dir_okay=False, path_type=Path))
@click.pass_obj
def jobs_fetch(obj, attempt, out) -> None:
    """Download a result again, or poll a kept operation (no new charge, nothing is resent)."""
    async def go():
        st = Store()
        a = st.attempt(attempt)
        if not a:
            raise errors.usage(f"no attempt {attempt}", next_action="`gvids jobs list` shows the attempt ids")
        if a["kind"] == "flow_image":  # made in Flow, not Vids: there is nothing to poll here
            raise errors.usage(f"{a['id']} is a Flow image; Vids has nothing to fetch for it",
                               next_action=f"look in Flow, then `gvids jobs resolve {a['id']}`")
        if (h := st.hold(admission.MACHINE_HOLD)):  # before a browser opens: a sign-in error would hide it
            e = errors.machine_held(h.get("why"))
            e.detail["attempt"] = a["id"]
            e.charged = ops._charged_word(a.get("charged"), metered=a.get("kind") != "narration")
            raise e
        async with Session(a["profile"]) as s:
            return await ops.fetch(s, st, a["id"], out)
    run(go, obj["json"])


@jobs.command("resolve")
@click.argument("attempt")
@click.option("--void", "how", flag_value="void",
              help="settle an unknown / stuck attempt as 'no usable result' so its input can be sent again")
@click.option("--ok-file", "ok_file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="a Flow image only: the file it did make (found in its output folder or downloaded from Flow)")
@click.option("--charged", type=click.IntRange(0), help="what `gvids quota` showed it cost, if you checked")
@click.option("--abandon-paid", is_flag=True,
              help="void a charged attempt that still holds a Google operation (its result is given up)")
@click.pass_obj
def jobs_resolve(obj, attempt, how, ok_file, charged, abandon_paid) -> None:
    """Settle an attempt left reserved / unknown / downloading / fetch_pending, by hand."""
    def go():
        st = Store()
        a = st.attempt(attempt)
        if not a:
            raise errors.usage(f"no attempt {attempt}", next_action="`gvids jobs list` shows the attempt ids")
        if a["status"] not in ("reserved", "unknown", "downloading", "fetch_pending"):
            raise errors.usage(f"attempt {a['id']} is {a['status']}, nothing to settle",
                               next_action="only reserved / unknown / downloading / fetch_pending attempts need it")
        if (how == "void") == bool(ok_file):
            raise errors.usage("say how it ended: --void, or --ok-file IMAGE (Flow images)")
        if ok_file:
            if a["kind"] != "flow_image":
                raise errors.usage("--ok-file settles Flow images only; a Vids result is fetched with `gvids jobs fetch`")
            from .bridge import gflow
            f = ok_file.resolve()
            if not gflow.settle_ok(st, a["id"], [{"file": str(f), "sha256": ops.sha256(f), "size": f.stat().st_size}],
                                   charged=charged or 0, extra={"resolved_by_hand": True},
                                   was=("reserved", "unknown")):
                raise errors.usage(f"attempt {a['id']} was settled meanwhile; nothing changed")
            return {"ok": True, "attempt": a["id"], "was": a["status"], "now": "ok", "file": str(f)}
        if a["kind"] == "flow_image" and a["status"] == "reserved" and time.time() - a["created_at"] < 1800:
            raise errors.usage(f"{a['id']} may still be running (reserved {int(time.time() - a['created_at'])} s ago)",
                               next_action="wait for it to end, or settle it after half an hour")
        def paid_check(row: dict) -> None:  # on the row as read under the lease
            paid = max(row.get("charged") or 0, charged or 0)
            unknown = row.get("charged") is None and not charged  # the handle landed before the charge did
            if str(row.get("url") or "").startswith("op:") and (paid > 0 or unknown) and not abandon_paid:
                raise errors.usage(f"{row['id']} is paid ({paid if paid else 'charge not known'}) and Google may "
                                   f"still finish it",
                                   next_action=f"`gvids jobs fetch {row['id']}` first; to give the paid result up and "
                                               f"allow sending the input again (paying again): "
                                               f"`gvids jobs resolve {row['id']} --void --abandon-paid`")
        lease = None
        if a["kind"] != "flow_image":
            # a Vids attempt is only voided while nothing holds its profile: a running `jobs fetch` or make
            # could be about to write the paid result, and voiding under it loses the handle. Always taken,
            # even when the profile folder is missing for a moment (a `profiles import --refresh` swaps it).
            from .profile_lease import ProfileLease
            lease = ProfileLease(paths.profile_dir(a["profile"]))
            if not lease.try_acquire():
                e = errors.profile_locked(a["profile"], f"a fetch or make may be settling {a['id']}")
                e.next_action = f"try again once it ends; `gvids jobs show {a['id']}` first"
                raise e
            a = st.attempt(a["id"]) or a  # read again under the lease: what a fetch settled before it stands
            try:
                if a["status"] not in ("reserved", "unknown", "downloading", "fetch_pending"):
                    raise errors.usage(f"attempt {a['id']} is {a['status']} now, nothing to settle")
                paid_check(a)
            except errors.GvidsError:
                lease.release()
                raise
        try:
            with st.tx() as c:  # only from the state read above: a result that landed meanwhile stands
                n = c.execute("UPDATE attempts SET status='void', finished_at=?, url=NULL, charged=?, error=? "
                              "WHERE id=? AND status=?",
                              (time.time(), a["charged"] if charged is None else charged,
                               f"resolved by hand from {a['status']}", a["id"], a["status"])).rowcount
        finally:
            if lease:
                lease.release()
        if n != 1:
            raise errors.usage(f"attempt {a['id']} changed while settling it; nothing changed",
                               next_action=f"`gvids jobs show {a['id']}`")
        return {"ok": True, "attempt": a["id"], "was": a["status"], "now": "void"}
    run(_sync(go), obj["json"])


# ---------------------------------------------------------------- doctor
def _tool_version(tool: str) -> tuple[str | None, int | None]:
    exe = shutil.which(tool)
    if not exe:
        return None, None
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return exe, None
    m = re.search(r"version (?:n)?(\d+)", out)
    return exe, int(m.group(1)) if m else None


def doctor_checks() -> list[dict]:
    from .compose.fonts import find_font
    checks = []

    def add(name, ok, fix="", **kw):
        checks.append({"name": name, "ok": bool(ok), "fix": "" if ok else fix, **kw})
    add("python", sys.version_info >= (3, 11), "install Python 3.11 or newer (uv python install 3.13)",
        version=platform.python_version())
    add("macos", sys.platform == "darwin", "gvids v0.1 runs on macOS only")
    try:
        paths.chrome_path()
        add("chrome", True)
    except errors.GvidsError as e:
        add("chrome", False, e.next_action)
    for tool in ("ffmpeg", "ffprobe"):
        exe, major = _tool_version(tool)
        add(tool, exe and major and major >= 6, "brew install ffmpeg  (version 6 or newer)", major=major)
    try:
        find_font()
        add("cjk_font", True)
    except errors.GvidsError as e:
        add("cjk_font", False, e.next_action)
    try:
        h = paths.private_dir(paths.home())
        probe = h / f".write-test-{os.getpid()}"
        probe.write_text("x")
        probe.unlink()
        add("data_dir", True)
    except OSError:
        add("data_dir", False, "make the data folder writable, or point GVIDS_HOME somewhere that is")
    signed = [p for p in paths.list_profiles() if _signed_in(paths.profile_dir(p))]
    add("profile", bool(signed), "gvids auth login", profiles=len(signed))
    from .bridge import gflow
    g = gflow.detect()  # optional: only Flow key frames need it
    checks.append({"name": "gflow", "ok": g["ok"], "optional": True, "fix": g["fix"],
                   **({"version": g["version"]} if g.get("version") else {})})
    return checks


def doctor_bundle(dest: Path, checks: list[dict]) -> Path:
    """A zip to attach to an issue: versions, platform, checks, the last 20 jobs' kind/status/charge/error code.
    No paths, prompts, addresses, ids or links: only values from fixed vocabularies go in."""
    st = Store()

    def code(err: str | None) -> str | None:
        if not err:
            return None
        m = re.search(r"[A-Za-z][A-Za-z_]*(?:\.[A-Za-z_]+)+|[A-Z][A-Za-z]+(?:Error|Exception)", err)
        return m.group(0) if m else "other"
    jobs_ = [{"kind": a["kind"], "status": a["status"], "charged": a["charged"], "error": code(a["error"])}
             for a in st.attempts(20)]
    info = {"gvids": __version__, "python": platform.python_version(), "platform": platform.platform(terse=True),
            "machine": platform.machine(), "checks": [{k: c[k] for k in ("name", "ok")} for c in checks],
            "jobs": jobs_, "made_at": int(time.time())}
    text = json.dumps(info, ensure_ascii=False, indent=1)
    if guard.scan_text(text, "bundle", set()):  # never expected; refuse rather than ship something private
        raise errors.GvidsError("bundle.unsafe", "the bundle would carry something private; not written",
                                exit_code=1, next_action="open an issue without the bundle and say so")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("gvids-doctor.json", text + "\n")
    return dest


@main.command()
@click.option("--offline", is_flag=True, help="local checks only (no Google)")
@click.option("--bundle", type=click.Path(dir_okay=False, path_type=Path), help="also write a redacted zip for an issue")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.pass_obj
def doctor(obj, offline, bundle, profile) -> None:
    """Check Python, Chrome, ffmpeg, a Chinese font and the data folder; each problem comes with its fix."""
    async def go():
        checks = doctor_checks()
        if not offline:
            st = Store()
            try:
                async with Session(profile) as s:
                    await ops.quota(s, st)
                checks.append({"name": "vids", "ok": True, "fix": ""})
            except errors.GvidsError as e:
                if e.code == "remote.refused":
                    admission.record_refusal(st, profile, e.message)
                checks.append({"name": "vids", "ok": False, "fix": e.to_dict()["next_action"], "error": e.code})
            except Exception as e:  # noqa: BLE001
                checks.append({"name": "vids", "ok": False, "fix": "gvids auth login", "error": type(e).__name__})
        res = {"ok": all(c["ok"] or c.get("optional") for c in checks), "version": __version__, "checks": checks}
        if bundle:
            res["bundle"] = str(doctor_bundle(bundle, checks))
        return res
    res = run(go, obj["json"])
    if res and not res["ok"]:
        sys.exit(1)


# ---------------------------------------------------------------- experimental: the editor
@main.group("doc")
def doc() -> None:
    """[experimental] The scratch Vids document generations attach to."""


@doc.command("show")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.pass_obj
def doc_show(obj, profile) -> None:
    """[experimental] Which Vids doc this profile works in."""
    def go():
        d = Store().doc_for(profile)
        return {"ok": True, "profile": profile, "doc_id": d,
                "url": f"https://docs.google.com/videos/d/{d}/edit" if d else None}
    run(_sync(go), obj["json"])


@doc.command("set")
@click.argument("doc_id")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.pass_obj
def doc_set(obj, doc_id, profile) -> None:
    """[experimental] Make DOC_ID the profile's scratch doc."""
    def go():
        Store().set_doc(profile, doc_id)
        return {"ok": True, "profile": profile, "doc_id": doc_id}
    run(_sync(go), obj["json"])


@doc.command("new")
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--canvas", type=click.Choice(["landscape", "portrait", "square"]), default="landscape",
              show_default=True)
@click.pass_obj
def doc_new(obj, profile, canvas) -> None:
    """[experimental] Create a fresh Vids doc (in your Drive) and make it the scratch doc."""
    async def go():
        st = Store()
        async with Session(profile) as s:
            d = await s.new_doc(canvas)
        st.set_doc(profile, d)
        st.set_canvas(d, canvas)
        return {"ok": True, "profile": profile, "doc_id": d, "canvas": canvas}
    run(go, obj["json"])


@main.command()
@click.argument("files", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--doc", "doc_id", help="defaults to the profile's scratch doc")
@click.option("--into-first-scene", is_flag=True, help="first file goes into the current scene")
@click.pass_obj
def insert(obj, files, profile, doc_id, into_first_scene) -> None:
    """[experimental] Upload local clips / images / audio onto a Vids doc, one new scene each (no quota)."""
    async def go():
        st = Store()
        d = doc_id or st.doc_for(profile)
        if not d:
            raise errors.usage("no doc: pass --doc or run `gvids doc new`")
        async with Session(profile) as s:
            s.canvas_of = st.canvas_of
            placed = await s.insert_files(d, list(files), into_first_scene=into_first_scene)
        return {"ok": True, "profile": profile, "doc_id": d, "placed": placed}
    run(go, obj["json"])


@main.command()
@click.option("-p", "--profile", default="default", show_default=True, help=PROFILE_HELP)
@click.option("--doc", "doc_id", help="defaults to the profile's scratch doc")
@click.option("-o", "--out", required=True, type=click.Path(dir_okay=False, path_type=Path))
@click.pass_obj
def export(obj, profile, doc_id, out) -> None:
    """[experimental] Render a whole Vids doc to MP4 (File ▸ Download ▸ MP4)."""
    async def go():
        st = Store()
        d = doc_id or st.doc_for(profile)
        if not d:
            raise errors.usage("no doc: pass --doc or run `gvids doc new`")
        async with Session(profile) as s:
            s.canvas_of = st.canvas_of
            f = await s.export_mp4(d, out)
        card = ops.placeholder_seconds(f)
        if card:
            click.echo(f"gvids: the export shows Vids' grey warning card at {card[0]}–{card[-1]} s: a clip in the "
                       "doc is broken; insert it again", err=True)
        return {"ok": True, "profile": profile, "doc_id": d, "file": str(f), "size": f.stat().st_size,
                "broken_card_s": card}
    run(go, obj["json"])


def _extensions() -> None:
    """A maintainer's own checkout may carry extra commands in gvids/local/; the published package does
    not, and then nothing changes."""
    import importlib
    name = f"{__package__}.local"
    try:
        mod = importlib.import_module(name)
    except ModuleNotFoundError as e:
        if e.name != name:
            raise
        return
    mod.register(main)


_extensions()

if __name__ == "__main__":
    main()
