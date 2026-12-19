"""Sound effects from Openverse (openverse.org): CC0 and CC BY audio, searched without an account.

Anonymous use allows 10 searches a day, so every search is cached by its query under GVIDS_HOME/sfx/, and
a cached query costs nothing. A failed search (429, network, a bad reply) is never cached as "no result".
The picked clip is downloaded once, and its loudness is measured on the part a film uses (leading silence
removed, cut to length): compose then applies a fixed gain, since a one-pass loudnorm is not reliable on a
one-second sound.

Credits: CC BY asks for attribution. Every picked sound carries Openverse's own `attribution` line, and
`film compose` writes the ones it mixed in next to the film."""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, errors, ops, paths

try:
    import fcntl
except ImportError:  # no flock here: searches are not serialised across processes
    fcntl = None

API = "https://api.openverse.org/v1/audio/"
LICENSES = ("cc0", "by")
SEARCHES_PER_DAY = 10
# what the measured part starts with: the same filter is used again when the film is mixed
TRIM_HEAD = "silenceremove=start_periods=1:start_threshold=-50dB"
GAIN_RANGE = (-40.0, 20.0)  # dB: a nearly silent clip is not pushed up into noise
KEEP = ("id", "title", "creator", "license", "license_version", "attribution", "url", "filetype", "duration",
        "foreign_landing_url", "provider")


def _api() -> str:
    return os.environ.get("GVIDS_OPENVERSE_URL") or API


def _dir(*parts) -> Path:
    d = paths.home() / "sfx"
    for p in parts:
        d = d / p
    d.mkdir(parents=True, exist_ok=True)
    return d


def _qkey(query: str) -> str:
    return hashlib.sha1(" ".join(query.lower().split()).encode()).hexdigest()[:16]


@contextlib.contextmanager
def _locked(name: str):
    """One holder at a time across processes (two films searching the same words spend one search)."""
    if fcntl is None:
        yield
        return
    fd = os.open(_dir("locks") / f"{name}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _count_file() -> Path:
    return _dir() / "searches.json"


def searches_left() -> int | None:
    """What this machine knows of today's anonymous searches (a hint: the server's own count decides)."""
    try:
        d = json.loads(_count_file().read_text())
    except (OSError, ValueError):
        return None
    if d.get("day") != _today():
        return None
    return d.get("left")


def _note_search(left: int | None) -> None:
    with _locked("count"):
        _note_search_locked(left)


def _note_search_locked(left: int | None) -> None:
    f = _count_file()
    try:
        d = json.loads(f.read_text())
    except (OSError, ValueError):
        d = {}
    if d.get("day") != _today():
        d = {"day": _today(), "used": 0}
    d["used"] = d.get("used", 0) + 1
    d["left"] = left if left is not None else max(0, SEARCHES_PER_DAY - d["used"])
    f.write_text(json.dumps(d))


def _exhausted(why: str) -> errors.GvidsError:
    return errors.GvidsError("sfx.search_exhausted", f"no Openverse searches left today ({why})", exit_code=63,
                             charged="no", next_action="use a query searched before (cached), or try again after "
                                                       "midnight UTC")


def _get(url: str, timeout: float = 30) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": f"gvids/{__version__}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read() or b""
        except (OSError, http.client.HTTPException):
            body = b""
        return e.code, dict(e.headers or {}), body
    except http.client.HTTPException as e:  # a reply cut short (IncompleteRead) and the like: nothing usable came
        raise OSError(f"{type(e).__name__}") from None


def search(query: str) -> dict:
    """Openverse audio results for QUERY (CC0 and CC BY), from the cache when it was searched before.
    Returns {query, results, cached, searches_left}."""
    query = " ".join(str(query).split())
    if not query:
        raise errors.usage("sfx: empty query")
    with _locked(f"q-{_qkey(query)}"):  # checked again under the lock: a search made meanwhile is reused
        return _search_locked(query)


def _search_locked(query: str) -> dict:
    cf = _dir("search") / f"{_qkey(query)}.json"
    if cf.is_file():
        try:
            d = json.loads(cf.read_text())
            return {"query": query, "results": d["results"], "cached": True, "searches_left": searches_left()}
        except (OSError, ValueError, KeyError):
            pass  # a damaged cache entry: search again
    if searches_left() == 0:
        raise _exhausted("counted on this machine")
    url = _api() + "?" + urllib.parse.urlencode({"q": query, "license": ",".join(LICENSES), "page_size": 20})
    try:
        status, headers, body = _get(url)
    except (OSError, ValueError, http.client.HTTPException) as e:  # nothing came back: not a search, not a result
        raise errors.GvidsError("sfx.unavailable", f"Openverse did not answer ({type(e).__name__})", exit_code=64,
                                charged="no", next_action="try again later") from None
    h = {k.lower(): v for k, v in headers.items()}
    left = h.get("x-ratelimit-available-anon_search")
    left = int(left) if left and left.strip().isdigit() else None
    if status == 429:
        _note_search(0)
        raise _exhausted("Openverse answered 429")
    if status != 200:
        raise errors.GvidsError("sfx.unavailable", f"Openverse answered HTTP {status}", exit_code=64, charged="no",
                                next_action="try again later")
    try:
        results = json.loads(body)["results"]
        if not isinstance(results, list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise errors.GvidsError("sfx.unavailable", "Openverse sent an unreadable reply", exit_code=64,
                                charged="no", next_action="try again later") from None
    _note_search(left)
    keep = [{k: r.get(k) for k in KEEP} for r in results if isinstance(r, dict)]
    tmp = cf.with_suffix(".part")
    tmp.write_text(json.dumps({"query": query, "at": time.time(), "results": keep}, ensure_ascii=False))
    tmp.replace(cf)
    return {"query": query, "results": keep, "cached": False, "searches_left": searches_left()}


def pick(results: list[dict], seconds: float) -> dict | None:
    """The shortest result at least SECONDS long (ties by id); if none is that long, the longest one."""
    ok = [r for r in results if r.get("url") and r.get("license") in LICENSES and isinstance(r.get("duration"), int)
          and r["duration"] > 0]
    if not ok:
        return None
    long_enough = [r for r in ok if r["duration"] >= seconds * 1000]
    if long_enough:
        return min(long_enough, key=lambda r: (r["duration"], r["id"]))
    return max(ok, key=lambda r: (r["duration"], r["id"]))


def _ext(r: dict) -> str:
    ext = str(r.get("filetype") or "").lower()
    if not re.fullmatch(r"[a-z0-9]{2,4}", ext):
        ext = Path(urllib.parse.urlparse(r["url"]).path).suffix.lstrip(".").lower() or "mp3"
    return ext


def _decodes(f: Path) -> bool:
    """The whole file decodes as audio, with no error (a cut-short file with a good header fails here)."""
    try:
        p = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(f), "-map", "0:a:0", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and not p.stderr.strip()


def download(r: dict) -> Path:
    """The result's audio file, downloaded once into GVIDS_HOME/sfx/audio/ (only a file that reads as audio
    is kept: an error page served with 200 is dropped, and the next make downloads again)."""
    f = _dir("audio") / f"{re.sub(r'[^A-Za-z0-9-]', '', str(r['id']))[:64]}.{_ext(r)}"
    if f.is_file() and f.stat().st_size > 0:
        return f
    try:
        status, _, body = _get(r["url"], timeout=120)
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise errors.GvidsError("sfx.unavailable", f"could not download the sound ({type(e).__name__})",
                                exit_code=64, charged="no", next_action="try again later") from None
    if status != 200 or not body:
        raise errors.GvidsError("sfx.unavailable", f"the sound's download answered HTTP {status}", exit_code=64,
                                charged="no", next_action="try again later")
    tmp = f.with_name(f".{f.stem}.{os.getpid()}.part.{f.suffix.lstrip('.')}")
    tmp.write_bytes(body)
    if not _decodes(tmp):
        tmp.unlink(missing_ok=True)
        raise errors.GvidsError("sfx.unavailable", "the downloaded sound is not readable audio", exit_code=64,
                                charged="no", next_action="try again later")
    tmp.replace(f)
    return f


def measure(file: Path, seconds: float) -> tuple[float, float]:
    """(integrated loudness in LUFS, length in s) of the part a film uses: leading silence off, cut to SECONDS."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(file), "-af",
                            f"{TRIM_HEAD},atrim=0:{seconds},ebur128", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise errors.GvidsError("sfx.unavailable", f"cannot measure {file.name}", exit_code=62, charged="no",
                                next_action="try again later") from None
    m = re.findall(r"^\s+I:\s+(-?[\d.]+|-inf) LUFS", r.stderr, re.M)
    t = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr)
    length = 0.0
    if t:
        h, mi, s = t[-1]
        length = min(seconds, int(h) * 3600 + int(mi) * 60 + float(s))
    # ebur128 reports -70 for silence and for nothing at all: either way there is no sound to mix in
    if r.returncode != 0 or not m or m[-1] == "-inf" or float(m[-1]) <= -69.9 or length < 0.05:
        raise errors.GvidsError("sfx.unavailable", f"{file.name} has no sound in the part a film would use",
                                exit_code=62, charged="no", next_action="try other words")
    return float(m[-1]), round(length, 3)


def gain_db(lufs: float, target: float, extra: float = 0.0) -> float:
    lo, hi = GAIN_RANGE
    return round(max(lo, min(hi, target - lufs)) + extra, 2)


def fetch(query: str, seconds: float) -> dict:
    """Search (or reuse the cached search), pick, download and measure one sound for SECONDS of a film."""
    s = search(query)
    r = pick(s["results"], seconds)
    had = None
    if r is None:
        raise errors.GvidsError("sfx.no_result", f"no CC0 or CC BY sound for {query!r}", exit_code=64,
                                charged="no", next_action="try other words")
    if r is not None:
        g = _dir("audio") / f"{re.sub(r'[^A-Za-z0-9-]', '', str(r['id']))[:64]}.{_ext(r)}"
        had = g.is_file() and g.stat().st_size > 0
    f = download(r)
    try:
        if not _decodes(f):  # a damaged cached file: drop it, the next make downloads it again
            f.unlink(missing_ok=True)
            raise errors.GvidsError("sfx.unavailable", "the cached sound is damaged", exit_code=64, charged="no",
                                    next_action="run `gvids film make` again: it downloads the sound again")
        lufs, length = measure(f, seconds)
        sha = ops.sha256(f)
    except OSError as e:  # the cache cannot be read (permissions, a vanished disk): retried next make
        raise errors.GvidsError("sfx.unavailable", f"cannot read the cached sound ({type(e).__name__})",
                                exit_code=64, charged="no", next_action="check $GVIDS_HOME/sfx") from None
    return {"query": s["query"], "id": r["id"], "title": r.get("title"), "license": r.get("license"),
            "attribution": r.get("attribution") or "", "url": r["url"], "file": str(f), "sha256": sha,
            "lufs": lufs, "seconds": length, "cached_search": s["cached"], "cached_download": bool(had)}
