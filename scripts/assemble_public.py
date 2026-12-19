"""Copy exactly the files public-files.txt lists into an empty folder: the tree a user would clone.

    python scripts/assemble_public.py DEST

DEST must not exist or be empty. Prints the number of files copied; the list is expanded by
check_public_tree.listed_files, the same expansion the guard scans."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_public_tree import listed_files  # noqa: E402  (one expansion for the copy and the scan)


def files() -> list[Path]:
    return listed_files(ROOT / "public-files.txt", ROOT)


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
