"""Run a film's remaining steps, in order, in one browser session.

Every step goes through the same gates as a single command (cooldown, launch spacing, the hourly cap) and
through the ledger, so an interrupted run never resends: rerunning picks up from the lock, and an input
whose outcome is unknown stops the run (exit 61) until `gvids jobs fetch` / `jobs resolve` settles it.
A clip that comes back the wrong size or length stops the run before anything builds on it."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import subprocess
from pathlib import Path

from PIL import Image

from .. import admission, errors, ops
from ..store import Store
from . import lock as lock_mod
from . import narration_split
from .plan import Plan, Step, _ledger_key, joined_text, plan, reusable_record
from .spec import FilmSpec

DURATION_TOLERANCE_S = 0.2


def _record(step: Step, r: dict, file: Path, **extra) -> dict:
    return {"input_key": step.input_key, "attempt": r.get("attempt"), "file": str(file), "sha256": ops.sha256(file),
            **extra}


def video_seconds(file: Path) -> float:
    """The picture's own length. The container can run a few hundredths longer on the audio (seen: video
    10.000 s in a 10.027 s file); chain times follow the picture so the seams land on real frames."""
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=duration:format=duration", "-of", "json", str(file)],
                       capture_output=True, text=True, timeout=60)
    j = json.loads(r.stdout or "{}")
    for v in ((j.get("streams") or [{}])[0].get("duration"), (j.get("format") or {}).get("duration")):
        try:
            if v and float(v) > 0:
                return float(v)
        except ValueError:
            continue
    raise errors.GvidsError("media.invalid", f"cannot read the length of {file.name}", exit_code=62)


def check_clip(spec: FilmSpec, name: str, file: Path, expected_s: float) -> tuple[float, int, int]:
    _, w, h = ops._probe(file)
    dur = video_seconds(file)
    if (w, h) != spec.size or abs(dur - expected_s) > DURATION_TOLERANCE_S:
        raise errors.GvidsError(
            "film.spec_mismatch", f"{name} came back {w}x{h}, {dur:.2f} s; expected {spec.size[0]}x{spec.size[1]}, "
            f"{expected_s:.2f} s (±{DURATION_TOLERANCE_S}); nothing more was sent", exit_code=62, charged="yes",
            detail={"step": name, "file": str(file), "got": [dur, w, h], "expected": [expected_s, *spec.size]},
            next_action=f"look at {file}; change that segment's prompt or seconds in the yaml, then run make again")
    return dur, w, h


async def _ensure_canvas(spec: FilmSpec, sess, store: Store) -> str | None:
    """Generations attach to the profile's scratch doc; a film needs one with its own canvas."""
    doc = store.doc_for(sess.profile)
    if doc and store.canvas_of(doc) == spec.orientation:
        return None
    doc = await sess.new_doc(spec.orientation)
    store.set_doc(sess.profile, doc)
    store.set_canvas(doc, spec.orientation)
    return doc


async def _admitted_step(sess, store: Store, fn, **kw) -> dict:
    admission.gate(store, sess.profile)
    await admission.wait_launch(store, sess.profile)
    try:
        return await fn(sess, store, **kw)
    finally:
        admission.mark_done(store, sess.profile)


async def _flow_call(**kw) -> dict:
    """The bridge in a thread of its own (it waits on a subprocess for minutes, with its own ledger connection).
    Cancelled (Ctrl-C), it ends that gflow and waits for the bridge to record the outcome as unknown."""
    from ..bridge import gflow
    ex = concurrent.futures.ThreadPoolExecutor(1)
    fut = ex.submit(gflow.image, **kw)
    try:
        return await asyncio.wrap_future(fut)
    except asyncio.CancelledError:
        gflow.interrupt()
        try:
            fut.result(timeout=40)
        except BaseException:  # noqa: BLE001  (the bridge's own error: the row is settled as unknown)
            pass
        raise
    finally:
        ex.shutdown(wait=False)


async def flow_step(spec: FilmSpec, lock: dict, st: Step, store: Store, log=print) -> dict:
    """The key image made in Google Flow (nano3), outside any Vids session. The bridge keeps its own ledger
    row: a finished key image is reused, an unknown outcome stops here (exit 61) until it is settled."""
    from ..bridge import gflow
    k = spec.key_image
    log(f"gvids film: {st.name} (flow_image{', reused' if st.status == 'reusable' else ''})")
    key = gflow.input_key(k.prompt, list(k.refs), spec.aspect)
    if prev := gflow.reusable(store, key, first_only=True):  # the test plan used: nothing is sent
        r = {**gflow._result(prev, True), "sha256": prev.get("sha256")}
    elif st.status == "reusable":
        raise errors.usage(f"{st.name}: the finished Flow image `film plan` counted on is gone or changed",
                           next_action="run `gvids film plan` again: it prices this step now")
    else:
        r = await _flow_call(prompt=k.prompt, out=spec.out_dir / "flow", refs=list(k.refs), aspect=spec.aspect,
                             profile=k.profile)
    f = Path(r["file"])
    with Image.open(f) as im:
        w, h = im.size
    if (w < h) != (spec.orientation == "portrait"):
        raise errors.GvidsError("film.spec_mismatch", f"the Flow key image is {w}x{h}, not {spec.orientation}",
                                exit_code=62, charged="no", detail={"step": st.name, "file": str(f)},
                                next_action="check key_image in the yaml")
    rec = _record(st, r, f, width=w, height=h, source="gflow", flow_profile=r.get("profile"))
    lock[st.name] = rec
    lock_mod.write(spec.lock_path, lock)
    return {"step": st.name, "kind": st.kind, "file": str(f), "reused": bool(r.get("reused"))}


async def flow_phase(spec: FilmSpec, lock: dict, store: Store, log=print) -> list[dict]:
    """Every Flow step first, before a Vids browser opens (a Google account is never open in both at once)."""
    ran = []
    for st in plan(spec, lock, store).steps:
        if st.kind == "flow_image" and st.status != "done":
            ran.append(await flow_step(spec, lock, st, store, log))
    return ran


def sfx_phase(spec: FilmSpec, lock: dict, store: Store, log=print) -> tuple[list[dict], list[str]]:
    """The film's sound effects from Openverse, before any Vids session. A sound that cannot be had (no
    searches left, nothing found, a failed download) is a warning: the film goes on without it, and the next
    make tries again."""
    from .. import sfx
    ran, warnings = [], []
    for st in plan(spec, lock, store).steps:
        if st.kind != "sfx" or st.status == "done":
            continue
        fx = spec.sfx[int(st.name[3:]) - 1]
        old = lock.get(st.name) or {}
        f_old = Path(old.get("file") or "")
        try:
            if f_old.is_file() and old.get("sha256") and ops.sha256(f_old) != old["sha256"]:
                f_old.unlink()  # the cached sound changed under the lock: download it again, never credit another
        except OSError:
            pass  # unreadable: fetch says so as a warning
        log(f"gvids film: {st.name} (sfx: {fx.query})")
        try:
            r = sfx.fetch(fx.query, fx.seconds)
        except errors.GvidsError as e:
            if not e.code.startswith("sfx."):
                raise
            warnings.append(f"{st.name} ({fx.query}): {e.message}; the film goes on without it")
            log(f"gvids film: {warnings[-1]}")
            continue
        lock[st.name] = {"input_key": st.input_key, **{k: r[k] for k in (
            "file", "sha256", "id", "title", "license", "attribution", "url", "lufs", "seconds")}}
        lock_mod.write(spec.lock_path, lock)
        ran.append({"step": st.name, "kind": "sfx", "file": r["file"], "cached_search": r["cached_search"],
                    "cached_download": r.get("cached_download")})
    return ran, warnings


async def make(spec: FilmSpec, lock: dict, sess, store: Store, *, yes: bool, log=print) -> dict:
    p: Plan = plan(spec, lock, store)
    if p.budget and not yes:
        raise errors.spend_not_confirmed(p.budget)
    out = spec.out_dir
    out.mkdir(parents=True, exist_ok=True)
    ran: list[dict] = []
    new_doc = None
    canvas_checked = False

    def save(name: str, rec: dict) -> None:
        lock[name] = rec
        lock_mod.write(spec.lock_path, lock)

    for st in p.steps:
        if st.kind == "user_image":  # the person's own image: always the one the yaml names now
            if (lock.get("key_image") or {}).get("input_key") != st.input_key:
                save("key_image", {"input_key": st.input_key, "file": str(spec.key_image.file),
                                   "sha256": ops.sha256(spec.key_image.file)})
            continue
        if st.status == "done":
            continue
        if st.kind == "flow_image":
            if sess is not None:  # Flow and Vids are never open at once: the key image changed after flow_phase
                raise errors.GvidsError("film.flow_changed", "the Flow key image changed while the film was running",
                                        exit_code=62, charged="no", detail={"step": st.name},
                                        next_action="run `gvids film make` again: it makes the key image first")
            ran.append(await flow_step(spec, lock, st, store, log))
            continue
        if st.kind == "sfx":  # fetched by sfx_phase before the session; one still missing is left out
            continue
        reuse = None
        if st.status == "reusable":  # priced at zero: hand the ledger's file over, never send
            reuse = reusable_record(store, _ledger_key(spec, st, lock))
            if reuse is None:
                raise errors.usage(f"{st.name}: the finished file `film plan` counted on is gone or changed",
                                   next_action="run `gvids film plan` again: it prices this step now")
        remote = st.kind not in ("split", "user_image") and reuse is None
        if remote and not canvas_checked:
            new_doc = await _ensure_canvas(spec, sess, store)
            canvas_checked = True
        log(f"gvids film: {st.name} ({st.kind}{', reused' if reuse else ''})")

        async def step(fn, **kw) -> dict:
            if reuse is not None:
                return ops._deliver(reuse, kw.get("out"))
            return await _admitted_step(sess, store, fn, **kw)
        if st.kind == "image":
            f = out / f"key-{st.input_key[:8]}.png"
            r = await step(ops.image, prompt=spec.key_image.prompt, aspect=spec.aspect, out=f, task=st.name)
            with Image.open(f) as im:
                save(st.name, _record(st, r, f, width=im.width, height=im.height))
        elif st.kind in ("omni_t2v", "omni_i2v", "omni_extend"):
            k = int(st.name[3:])
            seg = spec.segments[k - 1]
            f = out / f"{st.name}-{st.input_key[:8]}.mp4"  # a changed input never lands on an old file
            common = dict(prompt=seg.prompt, seconds=seg.seconds, orientation=spec.orientation,
                          resolution=spec.resolution, out=f, task=st.name)
            if st.kind == "omni_t2v":
                r = await step(ops.omni_t2v, **common)
                prev_s = 0.0
            elif st.kind == "omni_i2v":
                img = spec.key_image.file or Path(lock["key_image"]["file"])
                r = await step(ops.omni_i2v, images=[img], **common)
                prev_s = 0.0
            else:
                prev = lock[f"seg{k - 1}"]
                r = await step(ops.omni_clip, clip=Path(prev["file"]), mode="extend", **common)
                prev_s = float(prev["duration"])
            dur, w, h = check_clip(spec, st.name, f, prev_s + seg.seconds)
            save(st.name, _record(st, r, f, duration=round(dur, 3), width=w, height=h))
        elif st.kind == "narration":
            n = spec.narration
            f = out / f"narration-{st.input_key[:8]}.wav"
            r = await step(ops.narration, text=joined_text(n.lines), voice=n.voice, out=f, task=st.name)
            save(st.name, _record(st, r, f))
        elif st.kind == "split":
            n = spec.narration
            pieces, warnings = narration_split.split(Path(lock["narration"]["file"]), len(n.lines), n.lines,
                                                     out / f"narration-{st.input_key[:8]}")
            save(st.name, {"input_key": st.input_key, "files": [str(x) for x in pieces], "warnings": warnings})
        elif st.kind == "narration_per_line":
            n = spec.narration
            files = []
            for i, line in enumerate(n.lines, 1):
                f = out / f"narration-{st.input_key[:8]}" / f"line{i:02d}.wav"
                f.parent.mkdir(parents=True, exist_ok=True)
                await _admitted_step(sess, store, ops.narration, text=line, voice=n.voice, out=f, task=f"{st.name}{i}")
                files.append(str(f))
            save(st.name, {"input_key": st.input_key, "files": files, "warnings": []})
        elif st.kind.startswith("music_"):
            f = out / f"music-{st.input_key[:8]}.wav"
            r = await step(ops.music, prompt=spec.music.prompt, full_song=spec.music.kind == "song", out=f,
                           task=st.name)
            save(st.name, _record(st, r, f))
        ran.append({"step": st.name, "was": st.status})
    res = {"ok": True, "ran": ran, "budget": p.budget, "lock": str(spec.lock_path), "out_dir": str(out),
           "next": "gvids film sheet " + spec.path.name}
    if new_doc:
        res["doc_id"] = new_doc
    if (parts := lock.get("narration_parts")) and parts.get("warnings"):
        res["warnings"] = parts["warnings"]
    return res
