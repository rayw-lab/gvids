"""How gvids proves it is the signed-in browser: the SAPISIDHASH header and the web client's API key.

Frozen zone (see CONTRIBUTING.md): a repair PR does not touch this file.

The API key is not a secret of the user's: it is the key Google's own Vids page sends with every request
to its generation server. gvids does not ship it. It reads it at run time from the page's own requests
(the session's request fence sees their URLs) or, failing that, from the field the Vids home page keeps it
in (wire.CLIENT_KEY_FIELD, repair zone), caches it in GVIDS_HOME/client_key.json, and re-reads it
once when Google rejects it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from . import errors, paths

if TYPE_CHECKING:  # pragma: no cover
    from .session import Session

ORIGIN = "https://docs.google.com"
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_KEY_REJECTED = re.compile(r"API[ _]?key|API_KEY_INVALID|API_KEY_HTTP_REFERRER_BLOCKED", re.I)


def sapisidhash(cookies: dict[str, str], origin: str = ORIGIN, now: int | None = None) -> str:
    ts = str(int(now if now is not None else time.time()))
    parts = []
    for name, label in (("SAP" + "ISID", "SAPISIDHASH"), ("__Secure-1PAP" + "ISID", "SAPISID1PHASH"),
                        ("__Secure-3PAP" + "ISID", "SAPISID3PHASH")):
        v = cookies.get(name)
        if v:
            parts.append(f"{label} {ts}_{hashlib.sha1(f'{ts} {v} {origin}'.encode()).hexdigest()}")
    return " ".join(parts)


def headers(cookies: dict[str, str], authuser: str = "0") -> dict[str, str]:
    return {
        "authorization": sapisidhash(cookies),
        "content-type": "application/json+protobuf",
        "origin": ORIGIN,
        "referer": ORIGIN + "/",
        "x-goog-authuser": authuser,
    }


def key_in_url(url: str) -> str | None:
    k = parse_qs(urlparse(url).query).get("key", [None])[0]
    return k if k and KEY_RE.fullmatch(k) else None


def key_in_html(html: str) -> str | None:
    """The page's own copy of its key: the value of wire.CLIENT_KEY_FIELD (the Vids home page carries it once)."""
    from . import wire
    hits = set(re.findall(r'"' + re.escape(wire.CLIENT_KEY_FIELD) + r'"\s*:\s*"([A-Za-z0-9_-]{20,64})"', html))
    return hits.pop() if len(hits) == 1 else None


def key_rejected(status: int, body: str) -> bool:
    """A 400/403 that names the API key: rejected before any processing, so a re-read and one resend is safe."""
    return status in (400, 403) and bool(_KEY_REJECTED.search(body or ""))


def _cache_file():
    return paths.home() / "client_key.json"


def cached_key() -> str | None:
    try:
        k = json.loads(_cache_file().read_text()).get("key")
    except (OSError, ValueError):
        return None
    return k if isinstance(k, str) and KEY_RE.fullmatch(k) else None


def save_key(key: str) -> None:
    f = _cache_file()
    paths.private_dir(f.parent)
    tmp = f.with_name(f.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"key": key, "read_at": int(time.time())}, fh)
    os.replace(tmp, f)


async def client_key(sess: "Session", *, refresh: bool = False, wait_s: float = 45) -> str:
    """The Vids web client's key: from the cache, else from the next request a Vids page sends."""
    if not refresh:
        k = getattr(sess, "seen_key", None) or cached_key()
        if k:
            return k
    sess.seen_key = None
    pg = await sess.page()
    await pg.goto(sess.VIDS_HOME, wait_until="domcontentloaded", timeout=60_000)
    if "accounts.google.com" in pg.url:
        raise errors.not_signed_in(sess.profile)
    t = time.time()
    while time.time() - t < wait_s:
        if sess.seen_key:
            save_key(sess.seen_key)
            return sess.seen_key
        if time.time() - t > 2 and (k := key_in_html(await pg.content())):
            sess.seen_key = k
            save_key(k)
            return k
        await pg.wait_for_timeout(500)
    raise errors.GvidsError("auth.client_key", "the Vids page sent no request carrying its API key", exit_code=23,
                            next_action="open Vids in Chrome once to check the account works; if it does, the page "
                                        "changed how it calls its server (open an issue)")
