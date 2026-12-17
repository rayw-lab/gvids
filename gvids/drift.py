"""When Vids changes under gvids: keep the shape of what was expected and what came back, never the values,
and turn it into a repair brief a person or a coding agent can act on.

record() writes GVIDS_HOME/drift/<time>-<where>.json (0600): strings become "str", numbers "int"/"float",
lists keep their length, dicts keep their keys, nesting is cut at 6 levels. No prompt, id, link or name
survives, so a drift file can be pasted into an issue as it is."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import paths

MAX_DEPTH = 6

# what each kind of drift points at: the file to fix and the offline test that proves the fix
REPAIR = {
    "ui": ("gvids/data/locales/en.json and gvids/data/locales/zh-Hans.json",
           "a control's accessible name or role changed",
           "test_locale_{name}_matches_new_name",
           'assert locales.match("{action}").search("<the name the editor shows now>")'),
    "wire": ("gvids/wire.py or gvids/data/templates/*.json (feature ids and buckets: gvids/data/features.json)",
             "Vids no longer accepts the request body, or answers in a new shape",
             "test_{name}_body_matches_capture",
             "body = wire.<builder>(...)\n    assert shape(body) == shape(<the request the editor sends now>)"),
}


def skeleton(x, depth: int = 0):
    if depth >= MAX_DEPTH:
        return "..."
    if isinstance(x, dict):
        return {str(k): skeleton(v, depth + 1) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [skeleton(v, depth + 1) for v in x]
    if x is None:
        return None
    if isinstance(x, bool):
        return "bool"
    if isinstance(x, str):
        s = x.strip()
        if s.startswith(")]}'"):  # Google's anti-XSSI prefix in front of a JSON reply
            s = s[4:].lstrip()
        if s[:1] in "[{":  # a JSON reply kept as text: its shape, not its words
            try:
                return skeleton(json.loads(s), depth)
            except ValueError:
                pass
        return "str"
    return type(x).__name__


def _slug(where: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", where).strip("-")[:60] or "drift"


def record(where: str, expected: object, got: object, *, kind: str = "wire", action: str | None = None,
           pair: str = "expected/got") -> Path:
    """pair="request/reply": `expected` is the request gvids sent and `got` is Vids' answer (an error body), so
    the brief lists both shapes instead of diffing two different things."""
    d = paths.private_dir(paths.home() / "drift")
    stem = f"{time.strftime('%Y%m%d-%H%M%S')}-{_slug(where)}"
    doc = {"where": where, "kind": kind, "action": action, "at": int(time.time()), "pair": pair,
           "expected": skeleton(expected), "got": skeleton(got)}
    for n in range(1, 1000):  # two drifts in one second keep both files
        f = d / (f"{stem}.json" if n == 1 else f"{stem}-{n}.json")
        try:
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(stem)
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return f


def latest() -> Path | None:
    d = paths.home() / "drift"
    fs = sorted(d.glob("*.json")) if d.is_dir() else []
    return fs[-1] if fs else None


def _diff(a, b, at: str = "$", out: list | None = None) -> list[str]:
    out = [] if out is None else out
    if type(a) is not type(b):
        out.append(f"{at}: expected {json.dumps(a, ensure_ascii=False)[:80]}, got {json.dumps(b, ensure_ascii=False)[:80]}")
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in b:
                out.append(f"{at}.{k}: missing")
            elif k not in a:
                out.append(f"{at}.{k}: new")
            else:
                _diff(a[k], b[k], f"{at}.{k}", out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{at}: length {len(a)} -> {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            _diff(x, y, f"{at}[{i}]", out)
    elif a != b:
        out.append(f"{at}: {a} -> {b}")
    return out


def brief(path: Path) -> str:
    doc = json.loads(Path(path).read_text())
    kind = doc.get("kind") if doc.get("kind") in REPAIR else "wire"
    files, what, test, body = REPAIR[kind]
    name = re.sub(r"[^a-z0-9]+", "_", (doc.get("action") or doc["where"]).lower()).strip("_") or "drift"
    body = body.format(action=doc.get("action") or "<action id>")
    if doc.get("pair") == "request/reply":
        shapes = ("**What was sent and what came back** (shapes only, values are never kept). Capture the "
                  "request the editor sends now for the same action and compare it with the first line:")
        diffs = [f"request: `{json.dumps(doc.get('expected'), ensure_ascii=False)[:600]}`",
                 f"reply: `{json.dumps(doc.get('got'), ensure_ascii=False)[:600]}`"]
    else:
        shapes = "**Shape difference** (values are never kept):"
        diffs = _diff(doc.get("expected"), doc.get("got")) or ["(same shape: the values changed; capture the request again)"]
    return "\n".join([
        f"# gvids drift: {doc['where']}",
        "",
        f"**What happened.** {what} ({doc['where']}, {time.strftime('%Y-%m-%d %H:%M', time.localtime(doc['at']))}).",
        "",
        f"**Fix it in.** {files}. Only the repair zone may change: `gvids/data/**`, `gvids/wire.py`, "
        "`gvids/locales.py`, `tests/**`. A repair PR that touches anything else (auth, the ledger, admission, "
        "the session) is refused by `scripts/check_repair_zone.py`.",
        "",
        "**Add this offline test** (it must fail before the fix and pass after):",
        "",
        "```python",
        f"def {test.format(name=name)}():",
        f"    {body}",
        "```",
        "",
        shapes,
        "",
        *[f"- {x}" for x in diffs[:40]],
        "",
        f"Drift file: {Path(path).name}",
    ])
