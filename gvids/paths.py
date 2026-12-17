"""Where gvids keeps profiles, the ledger, locks and outputs, and where it finds Chrome."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import errors

DEFAULT_HOME = "~/Library/Application Support/gvids"
CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def home() -> Path:
    return Path(os.environ.get("GVIDS_HOME") or os.path.expanduser(DEFAULT_HOME))


def private_dir(d: Path) -> Path:
    """Create D (and GVIDS_HOME above it) readable by this user only: it holds sign-in cookies, the ledger
    and screenshots of the user's docs, and GVIDS_HOME may be pointed somewhere shared."""
    h = home()
    if not h.exists():
        h.mkdir(mode=0o700, parents=True)  # a GVIDS_HOME that already exists is the user's to set up
    if d != h:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:  # gvids' own folders under it: tighten one an older version made too open
            if d.stat().st_mode & 0o077:
                os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def debug_dir() -> Path:
    return private_dir(home() / "debug")


def profile_dir(name: str) -> Path:
    return home() / f"profile_{name}"


def locks_dir() -> Path:
    return private_dir(home() / "locks")


def db_path() -> Path:
    return private_dir(home()) / "gvids.db"


def out_dir() -> Path:
    d = Path(os.environ.get("GVIDS_OUT") or (home() / "out"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_profiles() -> list[str]:
    h = home()
    if not h.exists():
        return []
    return sorted(p.name[len("profile_"):] for p in h.iterdir() if p.is_dir() and p.name.startswith("profile_"))


def chrome_path() -> Path:
    """GVIDS_CHROME, then the usual install places. gvids drives the Chrome you already have."""
    env = os.environ.get("GVIDS_CHROME")
    cands = ([env] if env else []) + [os.path.expanduser(c) for c in CHROME_CANDIDATES]
    for c in cands:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    raise errors.usage("Google Chrome was not found", next_action="brew install --cask google-chrome  "
                       "(or point GVIDS_CHROME at the Chrome binary)")


def which(tool: str) -> str | None:
    return shutil.which(tool)
