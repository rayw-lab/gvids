"""Which seconds of which file make up the picture: each extend output is the whole chain so far, and the
film takes only its new part, so every second comes from its own render."""
from __future__ import annotations

from pathlib import Path

from .. import errors
from ..compose.timeline import VideoPart


def parts(lock: dict, n: int) -> list[VideoPart]:
    out, prev = [], 0.0
    for k in range(1, n + 1):
        rec = lock.get(f"seg{k}")
        if not rec or not rec.get("file"):
            raise errors.usage(f"seg{k} is not made yet", next_action="run `gvids film make` first")
        t = float(rec["duration"])
        if t <= prev:
            raise errors.GvidsError("film.spec_mismatch", f"seg{k} is {t:.2f} s, not longer than seg{k - 1}",
                                    exit_code=62)
        out.append(VideoPart(Path(rec["file"]), round(prev, 3), round(t, 3)))
        prev = t
    return out
