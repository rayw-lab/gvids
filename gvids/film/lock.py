"""film.lock.json: what each step produced, so a rerun picks up where the last one stopped.

Keys are step names (key_image, seg1..segN, narration, narration_parts, music); each value is
{input_key, attempt, file, sha256, duration, width, height} (narration_parts: {input_key, files, warnings})."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .. import errors


def load(path: Path) -> dict:
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        d = json.loads(path.read_text())
    except ValueError as e:
        raise errors.usage(f"{path.name} is not valid JSON: {e}",
                           next_action="fix or move the lock file; without it every step counts as not done") from e
    return d if isinstance(d, dict) else {}


def write(path: Path, lock: dict) -> None:
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(lock, ensure_ascii=False, indent=1, sort_keys=True))
    os.replace(tmp, path)
