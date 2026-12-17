"""The rules that keep private data out of anything meant for other eyes.

Used by scripts/check_public_tree.py (the public-tree guard), `gvids doctor --bundle` and the `--json`
output filter. Frozen zone. Every sample that would match is written as a concatenation, so this file
passes its own scan.

- email          an e-mail address, except GitHub's own noreply addresses (...@users.noreply.github.com)
- home_path      an absolute home path (/Users/<name>, /home/<name>, C:\\Users\\<name>)
- long_id        a 25+ char token of [A-Za-z0-9_-] that mixes upper case, lower case and digits: the shape
                 of Drive file ids, doc ids and API keys. Tokens starting with TEST_ pass, and so does any
                 token whose sha256 is allowlisted. Identifiers and hex digests never match, nor does a
                 whole line in a wheel RECORD's form (path,sha256=<43-char digest>,size).
- forbidden_word features that stay out of the public tool (watermark removal, account rotation,
                 importing profiles from other tools) and short account names like the letter p and one digit
- signed_url     query parameters of a signed download link
- cookie_value   a Google session cookie with a value
"""
from __future__ import annotations

import hashlib
import re
from typing import NamedTuple


class Finding(NamedTuple):
    path: str
    line: int
    rule: str
    excerpt: str


EMAIL = re.compile(r"[A-Za-z0-9._%+-]+" + "@" + r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
HOME = re.compile(r"(?<![A-Za-z0-9_.~-])(?:/" + "Users" + r"/|/" + "home" + r"/|[A-Za-z]:\\" + "Users" + r"\\)"
                  r"(?!Shared\b)[A-Za-z0-9._-]+")
TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{25,}(?![A-Za-z0-9_-])")
FORBIDDEN = re.compile("|".join([
    r"import[-_]" + "gflow",
    r"mark_" + "box",
    r"profile_" + r"p\d",
    r"de" + "logo",
    r"def " + r"clean\(",
    r"\b" + "fl" + r"eet\b",
    r"BREAKER_" + "PROFILES",
    r"(?<![A-Za-z0-9_])" + "p" + r"[1-9](?![A-Za-z0-9_])",  # an account name like the maintainer's
]))
SIGNED_PARAMS = r"(?:Expires|Signature|X-Goog-Signature|X-Goog-Credential|X-Goog-Date|GoogleAccessId|" \
    + "Key-Pair-" + r"Id|Policy)"
SIGNED = re.compile(r"[?&]" + SIGNED_PARAMS + "=", re.I)
NOREPLY = "@users.noreply." + "github.com"
COOKIE = re.compile(r"\b(?:" + "SAP" + r"ISID|__Secure-[13]P(?:API)?SID\w*|" + "API" + r"SID|HSID|SSID|OSID)"
                    r"=[A-Za-z0-9_/+.-]{3,}")


def mixed(tok: str) -> bool:
    return any(c.isupper() for c in tok) and any(c.islower() for c in tok) and any(c.isdigit() for c in tok)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def mask(s: str) -> str:
    return s[:3] + "…" + str(len(s)) if len(s) > 4 else "…"


RECORD_LINE = re.compile(r"^[^,\s]+,sha" + r"256=[A-Za-z0-9_-]{43},\d*$")


def _long_id(tok: str, allow: set[str]) -> bool:
    return not tok.startswith("TEST_") and mixed(tok) and sha(tok) not in allow


def scan_text(text: str, path: str, allow: set[str]) -> list[Finding]:
    out: list[Finding] = []
    for n, line in enumerate(text.splitlines(), 1):
        for m in EMAIL.finditer(line):
            if not m.group(0).lower().endswith(NOREPLY):
                out.append(Finding(path, n, "email", mask(m.group(0))))
        for m in HOME.finditer(line):
            out.append(Finding(path, n, "home_path", mask(m.group(0))))
        for m in TOKEN.finditer(line):
            if RECORD_LINE.match(line):
                continue  # a wheel RECORD line: path,<file digest>,size
            if _long_id(m.group(0), allow):
                out.append(Finding(path, n, "long_id", mask(m.group(0))))
        for m in FORBIDDEN.finditer(line):
            out.append(Finding(path, n, "forbidden_word", mask(m.group(0))))
        for m in SIGNED.finditer(line):
            out.append(Finding(path, n, "signed_url", mask(m.group(0))))
        for m in COOKIE.finditer(line):
            out.append(Finding(path, n, "cookie_value", mask(m.group(0))))
    return out


def redact_secrets(text: str) -> str:
    """Mask e-mail addresses, cookie values and signed-link parameters in a string (paths and ids stay)."""
    text = EMAIL.sub(lambda m: m.group(0) if m.group(0).lower().endswith(NOREPLY) else "<email>", text)
    text = COOKIE.sub(lambda m: m.group(0).split("=", 1)[0] + "=<redacted>", text)
    # an API key in a URL (?key=…) or on its own (Google keys start AIza): a transport error quotes the URL
    # (?key= / &key=, also URL-encoded as %3Fkey%3D); a bare AIza… key must start a token, or follow a %XX escape
    text = re.sub(r"((?:[?&]|%3F|%26)key(?:=|%3D))[A-Za-z0-9_-]+", r"\1<key>", text, flags=re.I)
    text = re.sub(r"(?:(?<![A-Za-z0-9_-])|(?<=%[0-9A-Fa-f]{2}))AIza[0-9A-Za-z_-]{20,}", "<key>", text)
    # any query string that carries a signing parameter goes, with or without a scheme in front of it
    return re.sub(r"\?[^\s\"'?#]*?(?<=[?&])" + SIGNED_PARAMS + r"=[^\s\"'#]*", "?<signed>", text, flags=re.I)
