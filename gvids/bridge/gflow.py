"""Key frames from Google Flow through the gflow CLI (`uv tool install gflow-cli`).

gflow is driven only as a subprocess: its arguments in, its JSON out. gvids never imports gflow and never
reads its files. Only the free image model is used here (nano3, 0 credits), text-to-image or image-to-image
from one or two local reference files.

Every call is a row in the gvids ledger (kind `flow_image`), so the same input is never sent twice while an
earlier one is unsettled, and a finished image is reused instead of made again. What gflow's result means:

  ok                     status ok, files on disk                      -> row ok, the files
  partial (gflow 80)     some images on disk                           -> row ok, those files, a warning
  failed                 status fail, error.charged no/yes             -> row failed, a `flow.*` error
  stopped                no JSON, gflow wrapper refused before sending -> row failed, `flow.stopped`
  unknown                timeout, killed, no or broken JSON, charged
                         maybe, or files missing after an ok           -> row unknown (the input stays locked
                                                                          until `gvids jobs resolve`), exit 61
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from .. import errors, paths
from ..store import Store

MIN_VERSION = (0, 119, 0)
MODEL = "nano3"
MAX_REFS = 2
REF_LONG_SIDE = 1600  # large PNG references time out on upload; a ~300 KB JPEG goes through
FLOW_PROFILE = "@flow"  # the ledger's profile column for Flow rows: never a Vids profile name
KIND = "flow_image"
# gflow exits that mean "send nothing more to Flow now": 10 Google refused, 41 the same input failed twice,
# 43 a wrapper's breaker, 47 the model's daily quota is used up
STOP_EXITS = frozenset({10, 41, 43, 47})

# Hooks for a wrapper around gflow (left empty here): ARGV(gflow_args, profile) -> argv, and
# PROFILE_OF(stderr) -> the account name the wrapper chose, or None.
ARGV = None
PROFILE_OF = None
# Lines a wrapper prints on stdout that are not results (a regex), so that "printed nothing" can still be told
NOISE = None


def command() -> list[str]:
    """The gflow command: GVIDS_GFLOW_CMD (split like a shell would), else `gflow` on PATH."""
    raw = os.environ.get("GVIDS_GFLOW_CMD", "").strip()
    return shlex.split(raw) if raw else ["gflow"]


def argv(gflow_args: list[str], profile: str | None) -> list[str]:
    if ARGV is not None and not os.environ.get("GVIDS_GFLOW_CMD", "").strip():  # an explicit command wins
        return ARGV(gflow_args, profile)
    return [*command(), *gflow_args, *(["--profile", profile] if profile else [])]


def _version(text: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(int(x) for x in m.groups()) if m else None


def detect() -> dict:
    """Is gflow installed, and new enough? Never opens a browser or sends anything."""
    cmd = command()
    exe = shutil.which(cmd[0])
    if not exe:
        return {"ok": False, "found": False, "fix": "uv tool install gflow-cli  (optional: Flow key frames)"}
    try:
        out = subprocess.run([exe, *cmd[1:], "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    ver = _version(out)
    ok = bool(ver and ver >= MIN_VERSION)
    return {"ok": ok, "found": True, "version": ".".join(map(str, ver)) if ver else None,
            "fix": "" if ok else f"uv tool upgrade gflow-cli  (gvids needs {'.'.join(map(str, MIN_VERSION))}+)"}


def parse(stdout: str) -> dict | None:
    """gflow's result: the first JSON object with a `status`, whatever else a wrapper printed around it."""
    for line in stdout.splitlines():
        s = line.strip()
        if s.startswith("{"):
            try:
                d = json.loads(s)
            except ValueError:
                continue
            if isinstance(d, dict) and "status" in d:
                return d
    i = stdout.find("{")
    while i != -1:  # a pretty-printed object spans lines
        try:
            d, _ = json.JSONDecoder().raw_decode(stdout[i:])
        except ValueError:
            i = stdout.find("{", i + 1)
            continue
        if isinstance(d, dict) and "status" in d:
            return d
        i = stdout.find("{", i + 1)
    return None


def _redact(text: str) -> str:
    text = re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", text)
    text = re.sub(r"https?://\S+", "<url>", text, flags=re.IGNORECASE)
    return text.replace(str(Path.home()), "~")


def _log(aid: str, stderr: str) -> None:
    """stderr goes only to a private log, redacted (gflow names accounts and signed URLs there)."""
    try:
        (paths.debug_dir() / f"flow-{aid}.log").write_text(_redact(stderr))
    except OSError:
        pass


def _sha(p: Path) -> str:
    from ..ops import sha256
    return sha256(p)


def prepare_refs(refs: list[Path], work: Path) -> list[Path]:
    """Each reference as an RGB JPEG, long side <= REF_LONG_SIDE, named by its content."""
    from PIL import Image
    if len(refs) > MAX_REFS:
        raise errors.usage(f"{len(refs)} reference images; Flow takes at most {MAX_REFS} here",
                           next_action="pick the one or two that matter")
    out = []
    d = work / ".refs"
    d.mkdir(parents=True, exist_ok=True)
    for r in refs:
        if not r.is_file():
            raise errors.usage(f"reference image {r} not found")
        dst = d / f"{_sha(r)[:16]}.jpg"
        if not dst.is_file():
            with Image.open(r) as im:
                im = im.convert("RGB")
                im.thumbnail((REF_LONG_SIDE, REF_LONG_SIDE))
                tmp = dst.with_suffix(f".{os.getpid()}.tmp")
                im.save(tmp, "JPEG", quality=88)
                os.replace(tmp, dst)
        out.append(dst)
    return out


def input_key(prompt: str, refs: list[Path], aspect: str) -> str:
    """The same picture asked for, whichever account makes it: a pending one on any account locks it."""
    from ..ops import input_key as key
    return key(KIND, {"prompt": prompt, "refs": [_sha(r) for r in refs], "aspect": aspect, "model": MODEL})


def _err(code: str, msg: str, exit_code: int, *, charged: str, aid: str, next_action: str,
         detail: dict | None = None) -> errors.GvidsError:
    return errors.GvidsError(code, msg, exit_code=exit_code, charged=charged, next_action=next_action,
                             detail={"attempt": aid, **(detail or {})})


def _landed(out: Path, res: dict) -> list[dict]:
    """The images gflow says it saved that are really on disk, with their hashes."""
    got = []
    for im in res.get("images") or []:
        if not isinstance(im, dict) or not isinstance(im.get("local_path"), str):
            continue
        f = (out / im["local_path"]).resolve()
        if f.is_file() and f.stat().st_size > 0:
            dims = im.get("dimensions") if isinstance(im.get("dimensions"), dict) else {}
            got.append({"file": str(f), "sha256": _sha(f), "size": f.stat().st_size, "width": dims.get("width"),
                        "height": dims.get("height"), "media_name": im.get("media_name")})
    return got


def settle_ok(st: Store, aid: str, files: list[dict], *, charged: int = 0, extra: dict | None = None,
              was: tuple[str, ...] = ("reserved",)) -> bool:
    """Mark a Flow row ok with its saved files (the first is the row's file; all are kept in params), only
    from one of the states in WAS: a row settled meanwhile keeps that settlement."""
    a = st.attempt(aid)
    params = {**json.loads(a["params"]), **(extra or {}), "files": files}
    first = files[0]
    with st.tx() as c:
        n = c.execute("UPDATE attempts SET status='ok', finished_at=?, charged=?, file=?, sha256=?, size=?, "
                      f"width=?, height=?, params=? WHERE id=? AND status IN ({','.join('?' * len(was))})",
                      (time.time(), charged, first["file"], first["sha256"], first["size"], first.get("width"),
                       first.get("height"), json.dumps(params, ensure_ascii=False), aid, *was)).rowcount
    return n == 1


def _result(a: dict, reused: bool) -> dict:
    params = json.loads(a["params"])
    files = [f["file"] for f in params.get("files") or []] or [a["file"]]
    return {"file": a["file"], "files": files, "attempt": a["id"], "reused": reused,
            "profile": params.get("profile_used"), "project_id": params.get("project_id"),
            "width": a.get("width"), "height": a.get("height")}


def _whole(a: dict) -> bool:
    files = json.loads(a["params"]).get("files") or [{"file": a.get("file"), "sha256": a.get("sha256")}]
    return all(f.get("file") and Path(f["file"]).is_file() and _sha(Path(f["file"])) == f.get("sha256")
               for f in files)


def _finish(st: Store, aid: str, status: str, **fields) -> bool:
    """Settle a row this call reserved, only if it is still `reserved`: a hand settlement made meanwhile wins."""
    cols = ["status=?", "finished_at=?"] + [f"{k}=?" for k in fields]
    with st.tx() as c:
        n = c.execute(f"UPDATE attempts SET {', '.join(cols)} WHERE id=? AND status='reserved'",
                      (status, time.time(), *fields.values(), aid)).rowcount
    return n == 1


def reusable(st: Store, key: str, *, first_only: bool = False) -> dict | None:
    """The finished row for this input, only if every file it made is still on disk, whole (what `image` reuses).
    FIRST_ONLY: only its first image has to be whole (a film's key image uses no other)."""
    prev = st.done_for_key(key)
    if not prev:
        return None
    if first_only:
        f = prev.get("file")
        return prev if f and Path(f).is_file() and _sha(Path(f)) == prev.get("sha256") else None
    return prev if _whole(prev) else None


_LIVE: set[subprocess.Popen] = set()
_LIVE_LOCK = threading.Lock()


def interrupt() -> None:
    """End every gflow this process started and is still waiting on (from another thread: the caller was
    cancelled). The waiting call then sees the process ended by a signal and records the outcome as unknown."""
    with _LIVE_LOCK:
        live = list(_LIVE)
    for p in live:
        _kill_group(p.pid)


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 10
    while _group_alive(pgid) and time.time() < deadline:
        time.sleep(0.2)
    if _group_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


def image(prompt: str, *, out: Path, refs: list[Path] | None = None, aspect: str = "9:16",
          profile: str | None = None, timeout: float = 900, store: Store | None = None) -> dict:
    """One Flow image (nano3) into OUT, a folder. REFS (0-2 local files) make it image-to-image.
    Returns {file, files, attempt, reused, profile, project_id, width, height}."""
    st = store or Store()
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    refs = [Path(r) for r in (refs or [])]
    if len(refs) > MAX_REFS:
        raise errors.usage(f"{len(refs)} reference images; Flow takes at most {MAX_REFS} here",
                           next_action="pick the one or two that matter")
    for r in refs:
        if not r.is_file():
            raise errors.usage(f"reference image {r} not found")
    key = input_key(prompt, refs, aspect)
    if prev := reusable(st, key):
        return _result(prev, True)
    small = prepare_refs(refs, out)
    args = ["image", "i2i" if small else "t2i", prompt, "--model", MODEL, "--aspect", aspect, "--out", str(out),
            "--json"]
    for r in small:
        args += ["--ref", str(r)]
    params = {"prompt": prompt, "aspect": aspect, "model": MODEL, "refs": [r.name for r in refs], "profile": profile,
              "out": str(out)}
    # a Vids machine stop does not hold Flow back (another product; the gflow side keeps its own breaker),
    # but the same input already in flight or unsettled does, on any account: reserve raises `input.pending`
    try:
        aid = st.reserve(profile=FLOW_PROFILE, kind=KIND, feature=None, input_key=key, params=params, doc_id=None,
                         quota_before=None, hold=True)
    except errors.GvidsError as e:
        if e.code == "input.pending":  # a Flow row: nothing to fetch from Vids, settle it by looking
            e.next_action = _resolve_hint(e.detail.get("attempt", "?"), out)
        raise
    try:
        return _run(st, aid, args, out, profile, timeout)
    except errors.GvidsError:
        raise
    except Exception as e:  # anything unforeseen after the reserve: the outcome is not known, keep the lock
        _finish(st, aid, "unknown", error=f"flow.unknown: {type(e).__name__}: {e}"[:500])
        raise _err("flow.unknown", f"the bridge failed while reading gflow's result ({type(e).__name__})", 61,
                   charged="unknown", aid=aid, next_action=_resolve_hint(aid, out)) from e


def _resolve_hint(aid: str, out: Path) -> str:
    return (f"look in {out} and in Flow: `gvids jobs resolve {aid} --ok-file IMAGE` if it was made, "
            f"`gvids jobs resolve {aid} --void` if not")


def _run(st: Store, aid: str, args: list[str], out: Path, profile: str | None, timeout: float) -> dict:
    t0 = time.time()
    try:
        p = subprocess.Popen(argv(args, profile), cwd=out, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
    except OSError as e:  # nothing started, nothing sent
        _finish(st, aid, "failed", charged=0, error=f"flow.not_installed: {e}")
        raise _err("flow.not_installed", f"cannot run gflow: {e}", 64, charged="no", aid=aid,
                   next_action="uv tool install gflow-cli, or set GVIDS_GFLOW_CMD") from None
    timed_out = False
    with _LIVE_LOCK:
        _LIVE.add(p)
    try:
        stdout, stderr = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout, stderr = _stop(p)
    except BaseException:  # Ctrl-C and the like: gflow runs in its own session and would not see it
        _stop(p)
        _finish(st, aid, "unknown", error="flow.unknown: interrupted")
        raise
    finally:
        with _LIVE_LOCK:
            _LIVE.discard(p)
    _log(aid, stderr or "")
    used = profile or (PROFILE_OF(stderr or "") if PROFILE_OF else None)
    res = parse(stdout or "")
    rc = p.returncode
    secs = round(time.time() - t0, 1)

    def unknown(why: str):
        _finish(st, aid, "unknown", error=f"flow.unknown: {why}")
        return _err("flow.unknown", f"gflow's outcome is not known ({why})", 61, charged="unknown", aid=aid,
                    next_action=_resolve_hint(aid, out), detail={"exit": rc})

    # images on disk that gflow reported as saved settle the row, whatever happened after (a late timeout)
    if res is not None and (res.get("status") == "ok" or res.get("images")):
        files = _landed(out, res)
        if files:
            first = (res.get("images") or [{}])[0]
            if not settle_ok(st, aid, files, extra={"profile_used": used, "project_id": res.get("project_id")}):
                a = st.attempt(aid)  # settled by hand meanwhile: that settlement stands
                if a["status"] != "ok":
                    raise _err("flow.settled", f"{aid} was settled by hand as {a['status']} while gflow ran", 64,
                               charged="no", aid=aid, next_action="nothing to do")
            r = _result(st.attempt(aid), False)
            r["s"] = secs
            if rc != 0 or res.get("status") != "ok" or len(files) < len(res.get("images") or []):
                r["warning"] = "partial: some images were not saved" if first else "settled from a late result"
            return r
        if res.get("status") == "ok":
            raise unknown("ok without a file on disk")
    if timed_out:
        raise unknown(f"no answer in {int(timeout)} s")
    if rc is None or rc < 0:  # ended by a signal: whatever it printed may not be its last word
        raise unknown(f"ended by signal {-(rc or 0)}")
    if res is None:
        printed = [ln for ln in (stdout or "").splitlines()
                   if ln.strip() and not (NOISE is not None and re.match(NOISE, ln))]
        if rc in (41, 43) and not printed:  # the wrapper refused before sending anything (reason on stderr)
            _finish(st, aid, "failed", charged=0, error=f"flow.stopped: exit {rc}")
            raise _err("flow.stopped", f"gflow stopped before sending (exit {rc})", 63, charged="no", aid=aid,
                       next_action="send nothing more to Flow now; see the gflow side's status")
        raise unknown("no result" if rc == 0 else f"exit {rc}, no result")
    e = res.get("error")
    if res.get("status") != "fail" or not isinstance(e, dict):
        raise unknown(f"an unexpected result (status {res.get('status')!r})")
    charged = str(e.get("charged") or "maybe").lower()
    if charged not in ("no", "yes"):
        raise unknown(f"gflow says charged={charged}")
    if e.get("next_action") == "reconcile" or rc == 27 or e.get("exit_code") == 27:
        # something may have reached Flow: check before sending again
        raise unknown(f"gflow asks to check the project first ({e.get('title') or e.get('type')})")
    code_n = e.get("exit_code") if isinstance(e.get("exit_code"), int) else rc
    kind = str(e.get("type") or "failed").rstrip("/").rsplit("/", 1)[-1]
    _finish(st, aid, "failed", charged=1 if charged == "yes" else 0,
              error=f"flow.{kind}: {e.get('detail') or ''}"[:500])
    nxt = {"retry": "run again later", "fix_input": "fix the arguments"}.get(e.get("next_action"), "")
    if code_n == 2:
        raise _err(f"flow.{kind}", str(e.get("detail") or "gflow refused the arguments"), 2, charged=charged,
                   aid=aid, next_action=nxt or "fix the arguments")
    raise _err(f"flow.{kind}", str(e.get("detail") or e.get("title") or "gflow failed"),
               63 if code_n in STOP_EXITS else 64, charged=charged, aid=aid,
               next_action=nxt or ("send nothing more to Flow now" if code_n in STOP_EXITS
                                   else str(e.get("remediation_hint") or "see `gflow docs errors`")),
               detail={"gflow_exit": code_n, "retryable": bool(e.get("retryable"))})


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _stop(p: subprocess.Popen) -> tuple[str, str]:
    """End this call's own process group (TERM, up to 10 s, then KILL), descendants included; never another
    process. The group is checked itself: the leader can exit while a child it started lingers."""
    out = ("", "")
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        out = p.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    deadline = time.time() + 10
    while _group_alive(p.pid) and time.time() < deadline:
        time.sleep(0.2)
    if _group_alive(p.pid):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    if p.returncode is None:
        try:
            out = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    return out
