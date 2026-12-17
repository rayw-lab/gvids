"""Cut one narration WAV into its sentences at the pauses between them.

One request reads all lines in one voice and one take, which sounds more even than separate requests and
costs one submit; this puts each sentence back on its own so it can be placed on the timeline."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .. import errors

NOISE = "-35dB"
MIN_SILENCE_S = 0.18
EDGE_FADE_S = 0.015
WARN_SHARE = 0.40
GAP_WEIGHT = 3.0  # how much a longer pause outweighs being where the text says the cut should be


def _ff(args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=600)
    except FileNotFoundError as e:
        raise errors.usage("ffmpeg is needed to split narration", next_action="brew install ffmpeg") from e


def _duration(wav: Path) -> float:
    r = _ff(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)])
    try:
        return float(r.stdout.strip())
    except ValueError as e:
        raise errors.GvidsError("media.invalid", f"cannot read {wav.name}", exit_code=62) from e


def silences(wav: Path) -> list[tuple[float, float]]:
    """Interior pauses (start, end): a pause touching either end of the file is not between sentences."""
    dur = _duration(wav)
    r = _ff(["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav), "-af",
             f"silencedetect=noise={NOISE}:d={MIN_SILENCE_S}", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", r.stderr)]
    out = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else dur
        if s > 0.05 and e < dur - 0.05:
            out.append((s, e))
    return out


def choose_cuts(gaps: list[tuple[float, float]], dur: float, chars: list[int]) -> list[int]:
    """Pick len(chars)-1 of the pauses, in order, as the cuts between sentences.

    The n-1 longest pauses are not enough: a speaker can hold a comma longer than a full stop. Each cut is
    scored by how far it sits from where the text puts it (the share of characters before it, in units of
    an average line) and rewarded for a longer pause; the best ordered choice is found exactly."""
    n, total, g_n = len(chars), sum(chars), len(gaps)
    want = [dur * sum(chars[:k]) / total for k in range(1, n)]
    unit, longest = dur / n, max(e - s for s, e in gaps)

    def cost(k: int, g: int) -> float:
        s, e = gaps[g]
        return (((s + e) / 2 - want[k]) / unit) ** 2 - GAP_WEIGHT * (e - s) / longest

    inf = float("inf")
    best = [[inf] * g_n for _ in range(n - 1)]
    back = [[-1] * g_n for _ in range(n - 1)]
    for g in range(g_n):
        best[0][g] = cost(0, g)
    for k in range(1, n - 1):
        run, arg = inf, -1  # the best choice for cut k-1 among pauses before g
        for g in range(k, g_n):
            if best[k - 1][g - 1] < run:
                run, arg = best[k - 1][g - 1], g - 1
            best[k][g], back[k][g] = run + cost(k, g), arg
    g = min(range(g_n), key=lambda q: best[n - 2][q])
    picked = [g]
    for k in range(n - 2, 0, -1):
        g = back[k][g]
        picked.append(g)
    return sorted(picked)


def split(wav: Path, n: int, lines: list[str], out_dir: Path) -> tuple[list[Path], list[str]]:
    """n pieces cut at the midpoints of n-1 pauses chosen by choose_cuts. Returns (pieces, warnings)."""
    wav, out_dir = Path(wav), Path(out_dir)
    if n < 1 or len(lines) != n:
        raise errors.usage("split: need one line of text per piece")
    dur = _duration(wav)
    chars = [max(1, len(re.sub(r"\s", "", l))) for l in lines]
    cuts: list[float] = []
    if n > 1:
        gaps = silences(wav)
        if len(gaps) < n - 1:
            raise errors.usage(f"found {len(gaps)} pauses in the narration, need {n - 1} to cut {n} sentences",
                               next_action='set narration.mode to "per_line" (one request per line; each counts '
                                           "toward the hourly cap), or check the lines are separate sentences")
        cuts = [(gaps[g][0] + gaps[g][1]) / 2 for g in choose_cuts(gaps, dur, chars)]
    bounds = [0.0, *cuts, dur]
    out_dir.mkdir(parents=True, exist_ok=True)
    pieces = []
    for i in range(n):
        a, b = bounds[i], bounds[i + 1]
        d = b - a
        p = out_dir / f"line{i + 1:02d}.wav"
        fo = max(0.0, d - EDGE_FADE_S)
        r = _ff(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-af",
                 f"atrim=start={a:.4f}:end={b:.4f},asetpts=PTS-STARTPTS,afade=t=in:d={EDGE_FADE_S},"
                 f"afade=t=out:st={fo:.4f}:d={EDGE_FADE_S}", str(p)])
        if r.returncode != 0:
            raise errors.GvidsError("media.invalid", f"cutting piece {i + 1} failed: {r.stderr.strip()[-200:]}",
                                    exit_code=62)
        pieces.append(p)
    warnings = []
    total_c = sum(chars)
    for i in range(n):
        ds = (bounds[i + 1] - bounds[i]) / dur
        cs = chars[i] / total_c
        if abs(ds - cs) / cs > WARN_SHARE:
            warnings.append(f"line {i + 1} is {ds:.0%} of the audio but {cs:.0%} of the text: listen to "
                            f"{pieces[i].name} to check the cut")
    return pieces, warnings
