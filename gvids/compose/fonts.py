"""Find a font that can draw Chinese. gvids ships no font; macOS has PingFang."""
from __future__ import annotations

import os
from pathlib import Path

from .. import errors

SYSTEM_FONTS = ("/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Medium.ttc",
                "/System/Library/Fonts/Hiragino Sans GB.ttc")
FONT_HELP = ("set GVIDS_FONT (or text.font in film.yaml) to a .ttf/.otf/.ttc that covers Chinese, e.g. the "
             "open-source Resource Han Rounded: https://github.com/CyanoHao/Resource-Han-Rounded/releases")


def find_font(explicit: str | os.PathLike | None = None) -> Path:
    for named in (explicit, os.environ.get("GVIDS_FONT")):
        if named:  # a font someone named must exist; never fall back silently
            if Path(named).expanduser().is_file():
                return Path(named).expanduser()
            raise errors.usage(f"font not found: {named}", next_action=FONT_HELP)
    for cand in SYSTEM_FONTS:
        if Path(cand).is_file():
            return Path(cand)
    raise errors.usage("no font that covers Chinese was found", next_action=FONT_HELP)
