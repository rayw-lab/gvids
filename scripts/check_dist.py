"""Check built packages (wheel, sdist) before they ship: each must open and list its members, and none may
hold a maintainer-only folder (gvids/local/ or tests/local/, at any depth under the archive's top folder).

    python scripts/check_dist.py dist/*.whl dist/*.tar.gz

Every byte is read (zip members against their CRC, the gzip stream to its trailer). Exit 0 when every
archive reads whole and none holds such a folder; 1 when one does; 2 when an archive is missing, cut,
corrupt or holds no file (a broken archive never passes)."""
from __future__ import annotations

import gzip
import io
import stat
import sys
import tarfile
import zipfile
from pathlib import PurePosixPath

KEPT_OUT = (("gvids", "local"), ("tests", "local"))


def members(path: str) -> tuple[list[str], int]:
    """Every member name and how many are files, after reading every byte: each zip member against its CRC,
    the whole gzip stream to its trailer (a cut or a flipped bit raises)."""
    if path.endswith(".whl") or path.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            if (bad := z.testzip()) is not None:
                raise ValueError(f"member {bad} fails its CRC")
            infos = z.infolist()
            return [i.filename for i in infos], sum(1 for i in infos if _zip_regular(i))
    if path.endswith(".tar.gz") or path.endswith(".tgz"):
        with gzip.open(path, "rb") as g:
            data = g.read()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
            ms = t.getmembers()
        _tar_ends_clean(data, ms)
        return [m.name for m in ms], sum(1 for m in ms if m.isfile())
    raise ValueError(f"not a wheel or sdist: {path}")


def _zip_regular(i: zipfile.ZipInfo) -> bool:
    """A regular file: not a folder, and when the entry carries a Unix file type, that type is a regular file."""
    if i.is_dir():
        return False
    mode = i.external_attr >> 16
    return not stat.S_IFMT(mode) or stat.S_ISREG(mode)


def _tar_ends_clean(data: bytes, ms: list) -> None:
    """tarfile stops quietly at the first header it cannot read and takes that for the end. Require what a
    whole archive has instead: after the last member's data, only zero blocks, at least the two of the
    end-of-archive record. A broken later header or a missing end leaves something else there."""
    end = 0
    if ms:
        last = ms[-1]
        end = last.offset_data + (-(-last.size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE if last.isreg() else 0)
    tail = data[end:]
    if len(tail) < 2 * tarfile.BLOCKSIZE or tail.strip(b"\0"):
        raise ValueError("the tar does not end where its last readable member ends (a broken header or no end record)")


def kept_out(name: str) -> bool:
    parts = PurePosixPath(name).parts
    return any(parts[i:i + 2] == pair for pair in KEPT_OUT for i in range(len(parts) - 1))


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    bad = 0
    for path in argv:
        try:
            names, nfiles = members(path)
        except (OSError, EOFError, ValueError, zipfile.BadZipFile, tarfile.TarError, gzip.BadGzipFile) as e:
            print(f"check_dist: cannot read {path}: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        if not nfiles:
            print(f"check_dist: {path} holds no files", file=sys.stderr)
            return 2
        hits = [n for n in names if kept_out(n)]
        for n in hits:
            print(f"check_dist: {path}: {n}", file=sys.stderr)
        bad += bool(hits)
        print(f"check_dist: {path}: {len(names)} members, {len(hits)} kept-out")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
