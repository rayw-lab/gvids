"""A PR labelled `repair` may only touch the repair zone: what Vids expects on the wire and on screen, and tests.

    python scripts/check_repair_zone.py BASE [HEAD]      # every change in BASE...HEAD (HEAD defaults to HEAD)

Exit 0 when every changed path is in the zone; exit 1 listing the ones that are not. The zone is a
whitelist: everything else (sign-in, the ledger, admission, the session with its interception and
self-healing, the public-tree check, CI) needs a normal review.

Renames are not followed: a file moved into the zone counts as deleted where it was, so a frozen file
cannot be carried in. Symlinks and submodules are refused anywhere, and so is a path with `.`, `..`, a
backslash or an empty segment."""
from __future__ import annotations

import fnmatch
import subprocess
import sys

ZONE = ("gvids/data/*", "gvids/data/**", "gvids/wire.py", "gvids/locales.py", "tests/*", "tests/**")
NOT_A_FILE = {"120000": "symlink", "160000": "submodule"}


def _plain(p: str) -> bool:
    parts = p.split("/")
    return bool(p) and "\\" not in p and not p.startswith("/") and all(s not in ("", ".", "..") for s in parts)


def outside(paths: list[str]) -> list[str]:
    return [p for p in paths if not (_plain(p) and any(fnmatch.fnmatchcase(p, g) for g in ZONE))]


def changes(base: str, head: str = "HEAD") -> list[tuple[str, str, str]]:
    """(path, old mode, new mode) for every path the diff touches, renames split into delete + add."""
    r = subprocess.run(["git", "-c", "core.quotePath=false", "diff", "--raw", "--no-renames", "-z",
                        f"{base}...{head}"], capture_output=True, check=True)
    fields = r.stdout.decode("utf-8", "surrogateescape").split("\0")
    out, i = [], 0
    while i < len(fields) - 1:
        meta, path = fields[i], fields[i + 1]
        i += 2
        if not meta.startswith(":"):
            continue
        old_mode, new_mode = meta[1:].split()[:2]
        out.append((path, old_mode, new_mode))
    return out


def changed(base: str, head: str = "HEAD") -> list[str]:
    return [p for p, _, _ in changes(base, head)]


def problems(base: str, head: str = "HEAD") -> list[str]:
    ch = changes(base, head)
    special = {p: NOT_A_FILE.get(new) or NOT_A_FILE.get(old) for p, old, new in ch
               if new in NOT_A_FILE or old in NOT_A_FILE}
    return [f"{p} ({kind})" for p, kind in special.items()] + [p for p in outside([p for p, _, _ in ch])
                                                                 if p not in special]


def main(argv: list[str]) -> int:
    if not 1 <= len(argv) <= 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    bad = problems(*argv)
    if bad:
        print("check_repair_zone: a repair PR may only change plain files under gvids/data/**, gvids/wire.py, "
              "gvids/locales.py and tests/**; these are outside it:")
        for p in bad:
            print("  " + p)
        return 1
    print("check_repair_zone: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
