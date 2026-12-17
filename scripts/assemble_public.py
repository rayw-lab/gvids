"""Copy exactly the files public-files.txt lists into an empty folder: the tree a user would clone.

    python scripts/assemble_public.py DEST

DEST must not exist or be empty. Prints the number of files copied; anything a glob matches under a
cache folder (__pycache__, .pytest_cache) is left out."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP = {"__pycache__", ".pytest_cache", ".venv"}


def files() -> list[Path]:
    out: set[Path] = set()
    for line in (ROOT / "public-files.txt").read_text().splitlines():
        g = line.strip()
        if not g or g.startswith("#"):
            continue
        for p in ROOT.glob(g):
            if p.is_file() and not SKIP & set(p.relative_to(ROOT).parts) and p.suffix != ".pyc":
                out.add(p)
    return sorted(out)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0].startswith("-"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    dest = Path(argv[0]).expanduser().resolve()
    if dest == ROOT or ROOT in dest.parents:
        print(f"assemble_public: {dest} is inside the tree it copies", file=sys.stderr)
        return 2
    if dest.exists() and any(dest.iterdir()):
        print(f"assemble_public: {dest} is not empty", file=sys.stderr)
        return 2
    fs = files()
    for f in fs:
        to = dest / f.relative_to(ROOT)
        to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, to)
    print(f"assemble_public: {len(fs)} files -> {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
