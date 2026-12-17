"""The Vids editor's control names, by action id, in every language gvids knows (data/locales/*.json).

The editor follows the Google account's display language (a URL's hl= does not override it), so a control
is found by the name it has in any known language: match(action) joins them into one pattern. Repair zone:
when Vids renames a control, the fix is a line in a locale file, not code."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib import resources

LANGS = ("zh-Hans", "en")
_FLAGS = {"i": re.I, "s": re.S}


@lru_cache(maxsize=None)
def table(lang: str) -> dict:
    try:
        raw = resources.files("gvids.data").joinpath("locales", f"{lang}.json").read_text(encoding="utf-8")
    except FileNotFoundError as e:
        raise KeyError(f"no locale {lang}") from e
    return {k: v for k, v in json.loads(raw).items() if not k.startswith("_")}


def actions() -> set[str]:
    return set().union(*(table(l) for l in LANGS))


def role(action: str) -> str:
    for lang in LANGS:
        if action in table(lang):
            return table(lang)[action]["role"]
    raise KeyError(action)


_SLOT = re.compile(r"\{([A-Za-z_]\w*)\}")  # {i}; a regex count like {1,2} is not a slot


def _fill(text: str, fmt: dict, escape: bool) -> str:
    def one(m: re.Match) -> str:
        if m.group(1) not in fmt:
            raise KeyError(f"locale text needs {m.group(0)}")
        v = str(fmt[m.group(1)])
        return re.escape(v) if escape else v
    if not escape:
        return _SLOT.sub(one, text)
    return "".join(re.escape(p) if i % 2 == 0 else one(_SLOT.match("{" + p + "}"))
                   for i, p in enumerate(_SLOT.split(text)))


def _body(entry: dict, fmt: dict) -> str:
    """One language's pattern, its own flags scoped to it so they never leak into another language's."""
    for f in entry.get("flags", ""):
        _FLAGS[f]  # an unknown flag letter fails here
    if "pattern" in entry:
        body = _fill(entry["pattern"], fmt, escape=False)
    else:
        for kind, tail in (("exact", "$"), ("prefix", "")):
            if kind in entry:
                names = entry[kind] if isinstance(entry[kind], list) else [entry[kind]]
                body = "^(?:" + "|".join(_fill(n, fmt, escape=True) for n in names) + ")" + tail
                break
        else:
            raise ValueError("a locale entry needs exact, prefix or pattern")
    flags = "".join(sorted(set(entry.get("flags", ""))))
    return f"(?{flags}:{body})" if flags else f"(?:{body})"


def match(action: str, page_lang: str = "any", **fmt) -> re.Pattern:
    """The accessible-name pattern for ACTION: every known language's name when page_lang is "any"."""
    langs = LANGS if page_lang == "any" else (page_lang,)
    bodies = [_body(e, fmt) for lang in langs if (e := table(lang).get(action)) is not None]
    if not bodies:
        raise KeyError(f"no locale has {action!r}")
    return re.compile("|".join(bodies))
