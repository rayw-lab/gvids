# matches_recorded_file is vendored from gflow-cli 0.118.1 file_integrity.py (MIT, see THIRD_PARTY_NOTICES.md);
# clip_ok follows the same MP4 box walk; wav_ok / png_ok / jpeg_ok are gvids' own.
"""Small file-integrity checks shared by catalog resolution and UI upload."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path


def matches_recorded_file(path: Path, *, sha256: str, size: int | None = None) -> bool:
    """Return whether an on-disk file still matches its required catalog digest."""
    if not sha256:
        return False
    try:
        if not path.is_file() or (size is not None and path.stat().st_size != size):
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == sha256
    except OSError:
        return False


def clip_ok(path) -> bool:
    """Top-level MP4 boxes must tile the file exactly and include
    moov + mdat. Catches truncated downloads (ffprobe still reads a cut file whose index is up
    front) and HTML login pages saved as .mp4. Uses one open fd for both size and reads."""
    p = Path(path)
    try:
        with open(p, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size < 8:
                return False
            pos, seen = 0, set()
            while pos < size:
                f.seek(pos)
                h = f.read(16)
                if len(h) < 8:
                    return False
                n, t = int.from_bytes(h[:4], "big"), h[4:8]
                if n == 1:
                    if len(h) < 16:
                        return False
                    n = int.from_bytes(h[8:16], "big")
                elif n == 0:
                    n = size - pos
                if n < 8:
                    return False
                seen.add(t)
                pos += n
            return pos == size and {b"moov", b"mdat"} <= seen
    except OSError:
        return False


def wav_ok(path) -> bool:
    """RIFF/WAVE whose declared size matches the file and whose chunks tile it, with a data chunk."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            head = f.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                return False
            if int.from_bytes(head[4:8], "little") + 8 != size:
                return False
            pos, seen = 12, False
            while pos + 8 <= size:
                f.seek(pos)
                h = f.read(8)
                n = int.from_bytes(h[4:8], "little")
                seen = seen or h[:4] == b"data"
                pos += 8 + n + (n & 1)
            return seen and pos in (size, size + 1)
    except OSError:
        return False


def png_ok(path) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            f.seek(-12, os.SEEK_END)
            return f.read(12)[4:8] == b"IEND"
    except OSError:
        return False


def jpeg_ok(path) -> bool:
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return False
            f.seek(-2, os.SEEK_END)
            return f.read(2) == b"\xff\xd9"
    except OSError:
        return False


CHECKS = {"mp4": clip_ok, "wav": wav_ok, "png": png_ok, "jpg": jpeg_ok}


def media_ok(path, kind: str) -> bool:
    return CHECKS[kind](path)
