"""What a film still needs, what it will cost, and roughly how long it will take: read before any spend."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from .. import admission, ops
from ..file_integrity import matches_recorded_file
from ..store import Store
from .spec import FilmSpec

Status = Literal["done", "reusable", "pending", "stale"]


@dataclass
class Step:
    name: str
    kind: str
    input_key: str
    cost: dict[str, int]
    status: Status = "pending"
    submits: int = 1
    detail: dict = field(default_factory=dict)


@dataclass
class Plan:
    steps: list[Step]
    budget: dict[str, int]
    est_minutes: float

    def to_dict(self) -> dict:
        d = {"steps": [asdict(s) for s in self.steps], "budget": self.budget, "est_minutes": self.est_minutes}
        flow = [s for s in self.steps if s.kind == "flow_image"]
        if flow:  # v1 films never have this key: their plan reads exactly as before
            d["flow"] = {"images": sum(s.status in ("pending", "stale") for s in flow),
                         "note": "Google Flow, nano3: 0 credits; counts against Flow's daily image allowance"}
        return d


def _key(*parts) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]


def sfx_key(fx) -> str:
    """A sound effect's step key: plan, make and compose all use this one."""
    return _key("sfx", fx.query, fx.seconds)


def joined_text(lines: list[str]) -> str:
    """The narration request for joined mode: one sentence per line, each ending in a full stop."""
    return "\n".join(l if l[-1] in "。.!?！？" else l + "。" for l in lines)


def steps_of(spec: FilmSpec) -> list[Step]:
    """The film's steps in order, each keyed by its own inputs and the key of the step it builds on."""
    out: list[Step] = []
    up = None
    if spec.key_image:
        k = spec.key_image
        if k.file:
            up = _key("key_image", "file", ops.sha256(k.file))
            out.append(Step("key_image", "user_image", up, {}, submits=0, detail={"file": str(k.file)}))
        elif k.source == "gflow":  # made in Flow: no Vids quota, no Vids submit (Flow's daily image allowance)
            up = _key("key_image", "gflow", k.prompt, spec.aspect, [ops.sha256(r) for r in k.refs])
            out.append(Step("key_image", "flow_image", up, {}, submits=0, detail={"flow": True}))
        else:
            up = _key("key_image", k.prompt, spec.aspect)
            out.append(Step("key_image", "image", up, {"images": 1}))
    for i, s in enumerate(spec.segments, 1):
        kind = ("omni_i2v" if spec.key_image else "omni_t2v") if i == 1 else "omni_extend"
        up = _key(f"seg{i}", s.prompt, s.seconds, spec.orientation, spec.resolution, up)
        out.append(Step(f"seg{i}", kind, up, {"video_seconds": s.seconds}))
    if spec.narration:
        n = spec.narration
        nk = _key("narration", n.voice, n.mode, n.lines)
        if n.mode == "joined":
            out.append(Step("narration", "narration", nk, {}))
            out.append(Step("narration_parts", "split", _key("narration_parts", nk), {}, submits=0))
        else:
            out.append(Step("narration_parts", "narration_per_line", nk, {}, submits=len(n.lines)))
    if spec.music:
        bucket = "music_songs" if spec.music.kind == "song" else "music_clips"
        out.append(Step("music", f"music_{spec.music.kind}", _key("music", spec.music.prompt, spec.music.kind),
                        {bucket: 1}))
    for i, fx in enumerate(spec.sfx, 1):  # v2: Openverse sounds, fetched before any Vids session; no quota
        out.append(Step(f"sfx{i}", "sfx", sfx_key(fx), {}, submits=0,
                        detail={"query": fx.query}))
    return out


def _file_ok(rec: dict) -> bool:
    files = rec.get("files") if "files" in rec else [rec.get("file")]
    if not files or not all(f and Path(f).is_file() for f in files):
        return False
    if rec.get("sha256") and rec.get("file"):
        return ops.sha256(Path(rec["file"])) == rec["sha256"]
    return True


def _ledger_key(spec: FilmSpec, step: Step, lock: dict) -> str | None:
    """The ledger's own key for this step's request, when it can be known before running (else None)."""
    if step.kind == "image":
        return ops.input_key("image", {"prompt": spec.key_image.prompt, "aspect": spec.aspect, "style": None})
    if step.kind == "flow_image":
        from ..bridge import gflow
        return gflow.input_key(spec.key_image.prompt, list(spec.key_image.refs), spec.aspect)
    if step.kind == "omni_t2v":
        s = spec.segments[0]
        return ops.input_key("omni_t2v", {"prompt": s.prompt, "seconds": s.seconds, "orientation": spec.orientation,
                                          "resolution": spec.resolution})
    if step.kind == "omni_i2v":
        img = spec.key_image.file or (lock.get("key_image") or {}).get("file")
        if not img or not Path(img).is_file():
            return None
        s = spec.segments[0]
        return ops.input_key("omni_i2v", {"images": [ops.sha256(Path(img))], "prompt": s.prompt, "seconds": s.seconds,
                                          "orientation": spec.orientation, "resolution": spec.resolution})
    if step.kind == "omni_extend":
        k = int(step.name[3:])
        prev = (lock.get(f"seg{k - 1}") or {}).get("file")
        if not prev or not Path(prev).is_file():
            return None
        s = spec.segments[k - 1]
        return ops.input_key("omni_extend", {"clip_sha256": ops.sha256(Path(prev)), "prompt": s.prompt, "mode": "extend",
                                             "seconds": s.seconds, "orientation": spec.orientation,
                                             "resolution": spec.resolution})
    if step.kind == "narration":
        return ops.input_key("narration", {"text": joined_text(spec.narration.lines), "voice": spec.narration.voice})
    if step.kind.startswith("music_"):
        return ops.input_key(step.kind, {"prompt": spec.music.prompt})
    return None


_UPSTREAM = {"omni_i2v": "key_image", "split": "narration"}


def _upstream(st: Step) -> str | None:
    if st.kind == "omni_extend":
        return f"seg{int(st.name[3:]) - 1}"
    return _UPSTREAM.get(st.kind)


def _flow_reusable(store: Store, lk: str | None) -> dict | None:
    from ..bridge import gflow  # the same test make uses: the key image (the first image) on disk, whole
    return gflow.reusable(store, lk, first_only=True) if lk else None


def spend(p: Plan) -> dict[str, int]:
    """What a make asks agreement for: the Vids budget plus the Flow images to make (0 credits, still asked)."""
    flow_n = sum(s.kind == "flow_image" and s.status in ("pending", "stale") for s in p.steps)
    return {**p.budget, "flow_images": flow_n}


def reusable_record(store: Store, lk: str | None) -> dict | None:
    """The ledger's finished result for this exact input, only if its file is still on disk, whole."""
    prev = store.done_for_key(lk) if lk else None
    if prev and prev.get("file") and matches_recorded_file(Path(prev["file"]), sha256=prev.get("sha256") or "",
                                                           size=prev.get("size")):
        return prev
    return None


def _sfx_safe(st: Step, rec: dict) -> bool:
    """A sound effect whose cached file cannot be read is fetched again (free); anything else still says so."""
    if st.kind != "sfx":
        return _file_ok(rec)
    try:
        return _file_ok(rec)
    except OSError:
        return False


def plan(spec: FilmSpec, lock: dict, store: Store) -> Plan:
    steps = steps_of(spec)
    status: dict[str, str] = {}
    known = dict(lock)  # the lock, plus the files reusable steps will bring (their downstream keys depend on them)
    for st in steps:
        rec = lock.get(st.name)
        if st.kind == "user_image":
            st.status = "done"
        elif rec and rec.get("input_key") == st.input_key and _sfx_safe(st, rec):
            st.status = "done"
        else:
            st.status = "stale" if rec else "pending"
            up = _upstream(st)
            # The ledger key of a step whose upstream will be made again is not known yet: never guess it from the
            # old upstream file (that would price a resend at zero). Budget it instead; make reuses if it can.
            lk = _ledger_key(spec, st, known) if (up is None or status.get(up) in ("done", "reusable")) else None
            if prev := (_flow_reusable(store, lk) if st.kind == "flow_image" else reusable_record(store, lk)):
                st.status = "reusable"
                known[st.name] = {"input_key": st.input_key, "file": prev["file"], "sha256": prev.get("sha256")}
            elif lk and (p := store.pending_for_key(lk)):
                st.detail["unsettled_attempt"] = p["id"]
            elif st.kind == "narration_per_line":
                n = spec.narration
                for line in n.lines:
                    if p := store.pending_for_key(ops.input_key("narration", {"text": line, "voice": n.voice})):
                        st.detail.setdefault("unsettled_attempts", []).append(p["id"])
        status[st.name] = st.status
    budget: dict[str, int] = {}
    submits = 0
    video_s = 0
    for st in steps:
        if st.status in ("pending", "stale"):
            for k, v in st.cost.items():
                budget[k] = budget.get(k, 0) + v
            submits += st.submits
            video_s += st.cost.get("video_seconds", 0)
    # ~1.5 min a submit (launch, send, download), +2 min per 10 s of video, and the hourly cap's queue.
    queue_min = 60 * max(0, (submits - 1) // admission.MAX_SUBMITS_PER_HOUR)
    est = round(submits * 1.5 + video_s / 10 * 2 + queue_min, 1)
    return Plan(steps, {k: v for k, v in budget.items() if v}, est)
