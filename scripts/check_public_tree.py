#!/usr/bin/env python3
"""Refuse anything that must never reach the public tree.

A hit prints `path:line rule excerpt` (the matched text masked) and the script exits 1. The rules live in
gvids/guard.py (frozen zone); allowlisted tokens are listed by sha256 in scripts/public-allowlist.txt.
No file is exempt by path.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from gvids.guard import Finding, scan_text  # noqa: E402  (the rules live in the package)
ALLOW_FILE = ROOT / "scripts" / "public-allowlist.txt"
SKIP_DIRS = {".venv", ".git", "__pycache__", ".pytest_cache", "dist", "build", "node_modules"}
BINARY_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".wav", ".mp3", ".m4a", ".zip",
              ".gz", ".whl", ".ttf", ".ttc", ".otf", ".ico", ".pdf", ".db", ".pyc"}


def load_allow(path: Path = ALLOW_FILE) -> set[str]:
    if not path.is_file():
        return set()
    out = set()
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if re.fullmatch(r"[0-9a-f]{64}", line):
            out.add(line)
    return out


def _is_binary(p: Path) -> bool:
    if p.suffix.lower() in BINARY_EXT:
        return True
    try:
        with open(p, "rb") as f:
            return b"\0" in f.read(8192)
    except OSError:
        return True


def scan(paths: list[Path], allow: set[str]) -> list[Finding]:
    out: list[Finding] = []
    for p in paths:
        p = Path(p)
        if not p.is_file() or _is_binary(p):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            shown = str(p.resolve().relative_to(ROOT))
        except ValueError:
            shown = p.name
        out += scan_text(text, shown, allow)
    return out


def walk(root: Path = ROOT) -> list[Path]:
    out = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if p.is_file():
            out.append(p)
    return out


def listed_files(list_file: Path = ROOT / "public-files.txt", root: Path = ROOT) -> list[Path]:
    """Files named by the public list, expanded exactly as assemble_public.py copies them: Path.glob per
    line (`*` stays inside one folder, `**/*` crosses folders), files only, cache folders left out."""
    out: set[Path] = set()
    for line in list_file.read_text().splitlines():
        g = line.split("#", 1)[0].strip()
        if not g:
            continue
        for f in root.glob(g):
            rel = f.relative_to(root)
            if f.is_file() and not any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts) \
                    and f.suffix != ".pyc":
                out.add(f)
    return sorted(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--files-from", type=Path, help="scan only the files this list names (public-files.txt)")
    ap.add_argument("--root", type=Path, default=ROOT, help="tree to scan (default: this repository)")
    ap.add_argument("paths", nargs="*", type=Path, help="scan these files instead")
    a = ap.parse_args(argv)
    if a.paths:
        files = list(a.paths)
    elif a.files_from:
        files = listed_files(a.files_from, a.root.resolve())
    else:
        files = walk(a.root.resolve())
    hits = scan(files, load_allow())
    for h in hits:
        print(f"{h.path}:{h.line} {h.rule} {h.excerpt}")
    print(f"check_public_tree: {len(files)} files, {len(hits)} hits", file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
