"""The generation flows: reserve in the ledger, call Vids, download, verify, settle."""
from __future__ import annotations

import asyncio
import subprocess
import hashlib
import json
import re
import shutil
import os
import time
from pathlib import Path


from . import admission, errors, paths, wire
from .file_integrity import CHECKS, clip_ok, matches_recorded_file
from .session import Session
from .store import Store



def input_key(kind: str, params: dict) -> str:
    return hashlib.sha1(json.dumps([kind, params], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _bucket(quotas: list[wire.Quota], bucket: int) -> wire.Quota | None:
    return next((q for q in quotas if q.bucket == bucket), None)


def placeholder_seconds(f: Path, fps: int = 2) -> list[float]:
    """Sampled seconds of an export that show Vids' grey card with a warning sign (flat ~242 grey) in place of a clip.

    Seen in testing: the insert reported ok, yet scene 1 exported as that card for 5 s, and four more exports over 3 min
    gave the same, so the clip in the doc is broken, not still processing. Blank scenes are pure white (255) and
    real pictures vary far more. A real shot of a flat light-grey wall would also match: report, don't block."""
    w, h = 32, 18
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo",
                        "-pix_fmt", "gray", "-"], capture_output=True, timeout=300)
    n, out = w * h, []
    for i in range(len(r.stdout) // n):
        px = r.stdout[i * n:(i + 1) * n]
        m = sum(px) / n
        sd = (sum((p - m) ** 2 for p in px) / n) ** 0.5
        if 236 <= m <= 248 and sd <= 4:
            out.append(round(i / fps, 1))
    return out


async def ensure_doc(sess: Session, store: Store) -> str:
    doc = store.doc_for(sess.profile)
    if not doc:
        doc = await sess.new_doc()
        store.set_doc(sess.profile, doc)
    return doc


async def quota(sess: Session, store: Store | None = None) -> list[wire.Quota]:
    out: list[wire.Quota] = []
    seen_buckets: set[int] = set()
    for f in wire.all_features():  # one read per bucket, with the tag quotaSummary wants for it
        if f.bucket_id is None or f.bucket_id in seen_buckets:
            continue
        seen_buckets.add(f.bucket_id)
        out += await sess.quota(f.feature_id, f.quota_tag)
    if not out:
        raise errors.GvidsError("quota.unreadable", "quotaSummary answered but no bucket could be parsed", exit_code=1,
                                next_action="the reply shape changed; see CONTRIBUTING.md (repair zone)")
    seen, uniq = set(), []
    for q in out:
        if q.bucket not in seen:
            seen.add(q.bucket)
            uniq.append(q)
    if store is not None:
        admission.cache_quota(store, sess.profile, uniq)
    return uniq


def _deliver(prev: dict, out: Path | None) -> dict:
    """A finished identical input: hand its file over, copied to `out` when one was asked for."""
    f = Path(prev["file"])
    if out and Path(out).resolve() != f.resolve():
        out = Path(out)
        if out.exists() and not matches_recorded_file(out, sha256=prev["sha256"] or "", size=prev["size"]):
            raise errors.usage(f"{out} exists and is a different file; pick another -o")
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, out)
        f = out
    return {"ok": True, "reused": True, "attempt": prev["id"], "file": str(f), "charged": 0, "profile": prev["profile"]}


def _cool(store: Store, profile: str, e: BaseException) -> None:
    """A refusal cools the profile wherever it is seen, whoever called ops (CLI, film make, a script)."""
    if isinstance(e, errors.GvidsError) and e.code == "remote.refused" and "cooling" not in e.detail:
        e.detail["cooling"] = admission.record_refusal(store, profile, e.message)


async def _generate(sess: Session, store: Store, *, kind: str, feature: int, params: dict, build, need: int = 1,
                    out: Path | None = None, force: bool = False, batch: str | None = None, task: str | None = None,
                    timeout_s: int = 300, method: str = "generate", prepare=None, follow: bool = False) -> dict:
    """One generation: reuse → guard → quota check → reserve → send → download → settle.

    Ledger states: reserved (row written before the request leaves) → downloading → ok, or
    failed (Vids answered and nothing usable came back), unknown (sent, outcome not known),
    fetch_pending (charged, file not on disk yet). reserved/unknown/downloading/fetch_pending
    block any resend of the same input until `jobs fetch` or `jobs resolve` settles them.
    `build(doc_id)` returns the request body; it runs once with a dummy id first so a bad input
    fails before the account is touched.
    """
    key = input_key(kind, params)
    if (prev := store.done_for_key(key)) and not force:
        f = Path(prev["file"] or "")
        if f.is_file() and matches_recorded_file(f, sha256=prev["sha256"] or "", size=prev["size"]):
            return _deliver(prev, out)
    if (p := store.pending_for_key(key)):
        raise errors.pending(p["id"], p["status"])
    if not force and store.recent_failures(key) >= 2:
        raise errors.GvidsError("input.failed_twice", "this exact input failed twice in 24 h", exit_code=2,
                                next_action="change the prompt or parameters, or pass --force")
    build("x")
    # Every send from here on, the setup ones in prepare included (an avatar's TTS), goes through admission.
    sess.admit = lambda spacing=True: admission.admitted(store, sess.profile, spacing=spacing)
    sess.canvas_of = store.canvas_of
    admission.gate(store, sess.profile)
    doc = await ensure_doc(sess, store)
    tag, bucket = wire.meter(feature)
    try:
        before = _bucket(await sess.quota(feature, tag), bucket) if bucket else None
    except errors.GvidsError as e:
        _cool(store, sess.profile, e)
        raise
    if bucket and before is None:
        raise errors.GvidsError("quota.unreadable", f"could not read the {wire.bucket_names().get(bucket)} bucket before sending",
                                exit_code=1, next_action="run `gvids quota`; nothing was sent")
    if before and not before.unlimited and before.remaining < need:
        raise errors.quota_exhausted(sess.profile, before.name, before.remaining, need)
    if prepare is not None:  # unmetered setup call (e.g. the TTS an avatar lip-syncs to); fails before any reservation
        failed: BaseException | None = None
        try:
            await prepare()
        except (KeyboardInterrupt, asyncio.CancelledError):
            raise
        except Exception as e:  # noqa: BLE001 - settled below, after the bucket is re-read
            failed = e
            _cool(store, sess.profile, e)  # a refusal during setup cools the profile whatever happens next
        if bucket:  # whatever a page did during prepare, failed or not, the bucket must not have moved
            reread_err = None
            try:
                again = _bucket(await sess.quota(feature, tag), bucket)
            except Exception as e:  # noqa: BLE001
                reread_err = e
                if failed is None or not getattr(failed, "detail", {}).get("cooling"):
                    _cool(store, sess.profile, e)  # one refusal episode is one cooldown, not a 30 min → 6 h jump
                again = None
            if again is None or again.remaining < before.remaining:
                aid = store.reserve(profile=sess.profile, kind=kind, feature=feature, input_key=key, params=params,
                                    doc_id=doc, quota_before=before.remaining, batch=batch, task=task, hold=True)
                spent = None if again is None else before.remaining - again.remaining
                store.finish(aid, "unknown", error="quota moved during prepare (a page may have sent)",
                             charged=spent, quota_after=again.remaining if again else None)
                cooling = (getattr(failed, "detail", {}).get("cooling") if failed is not None else None) \
                    or getattr(reread_err, "detail", {}).get("cooling")
                raise errors.GvidsError("prepare.quota_moved", f"the {before.name} bucket "
                                        f"{'could not be re-read' if again is None else f'dropped by {spent}'} "
                                        "while the editor was being driven; nothing more was sent"
                                        + (f" (setup failed first: {failed.code})"
                                           if isinstance(failed, errors.GvidsError) else ""), exit_code=61,
                                        charged="unknown",
                                        detail={"attempt": aid, **({"cooling": cooling} if cooling else {})},
                                        next_action="check the doc in Vids, then `gvids jobs resolve`") from failed
        if failed is not None:
            if isinstance(failed, errors.GvidsError) and failed.charged == "unknown":
                # e.g. capture.unconfirmed: the page's own request may have gone; hold this input until resolved
                aid = store.reserve(profile=sess.profile, kind=kind, feature=feature, input_key=key, params=params,
                                    doc_id=doc, quota_before=before.remaining if before else None, batch=batch,
                                    task=task, hold=True)
                store.finish(aid, "unknown", error=failed.code)
                failed.detail["attempt"] = aid
            raise failed
    aid = store.reserve(profile=sess.profile, kind=kind, feature=feature, input_key=key, params=params, doc_id=doc,
                        quota_before=before.remaining if before else None, batch=batch, task=task)
    try:  # last look right before the send: another process may have cooled this profile
        admission.gate(store, sess.profile)
    except errors.GvidsError as e:
        store.finish(aid, "void", error="not sent: " + e.code, charged=0)  # never left the machine
        e.detail["attempt"] = aid
        raise
    try:
        text = await sess.genai(method, build(doc), timeout_s=timeout_s)
    except errors.GvidsError as e:
        if e.code in ("profile.cooling", "machine.held"):  # stopped by the guard: never sent
            store.finish(aid, "void", error="not sent: " + e.code, charged=0)
        elif e.charged == "no":  # 401 after heal, 403/429, other 4xx: Google did not process it
            store.finish(aid, "failed", error=e.code, charged=0)
            _cool(store, sess.profile, e)
        else:
            store.finish(aid, "unknown", error=e.code)
        e.detail["attempt"] = aid
        raise
    except BaseException as e:  # timeout, browser gone, Ctrl-C: it may have been processed
        store.finish(aid, "unknown", error=type(e).__name__)
        if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
            raise
        err = errors.unknown_outcome(f"genai/{method}", type(e).__name__)
        err.detail["attempt"] = aid
        raise err from e
    raw = _keep_raw(aid, text)
    op = wire.parse_operation(text) if follow else None
    if op:  # an async job was accepted: persist the handle before anything else can fail
        store.finish(aid, "fetch_pending", url="op:" + op)
    try:
        after = _bucket(wire.parse_generate_quota(text), bucket) if bucket else None
        media = wire.parse_media(text)
    except Exception as e:  # noqa: BLE001 - a reply we cannot read is an unknown outcome, never a free retry
        if op:
            raise errors.GvidsError("fetch.pending", f"accepted, reply partly unreadable ({type(e).__name__})",
                                    exit_code=9, charged="unknown", retryable=True,
                                    next_action=f"`gvids jobs fetch {aid}` (polls the kept operation; nothing is resent)",
                                    detail={"attempt": aid, "raw": raw}) from e
        store.finish(aid, "unknown", error="unreadable reply: " + type(e).__name__)
        err = errors.unknown_outcome(f"genai/{method}", f"unreadable reply ({type(e).__name__})")
        err.detail.update(attempt=aid, raw=raw)
        raise err from e
    charged = (before.remaining - after.remaining) if (before and after) else None
    if bucket is None:
        charged = 0  # unmetered feature (narration): the ledger says 0, the same as the "no" reported
    word = _charged_word(charged, metered=bucket is not None)
    if op and not media:  # accepted and charged; the result comes later
        store.finish(aid, "fetch_pending", url="op:" + op, charged=charged,
                     quota_after=after.remaining if after else None)
        try:
            text = await _poll(sess, op, timeout_s)
        except BaseException as e:
            store.finish(aid, "fetch_pending", error=(e.code if isinstance(e, errors.GvidsError) else type(e).__name__))
            if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
                raise
            if isinstance(e, errors.GvidsError) and e.code in ("operation.failed", "profile.cooling", "machine.held"):
                e.charged = word  # a finished failure, or a stop before the next poll: say so, keep the handle
                e.detail["attempt"] = aid
                raise
            if isinstance(e, errors.GvidsError) and e.code == "remote.refused":
                raise errors.GvidsError("remote.refused", f"accepted, but polling was refused: {e.message}",
                                        exit_code=10, charged=word,
                                        next_action=f"profile is cooling; `gvids jobs fetch {aid}` after it",
                                        detail={"attempt": aid, "cooling": admission.record_refusal(
                                            store, sess.profile, e.message)}) from e
            raise errors.GvidsError("fetch.pending", f"accepted and charged, but not ready: {type(e).__name__}",
                                    exit_code=9, charged=word, retryable=True,
                                    next_action=f"`gvids jobs fetch {aid}` later (it polls again; nothing is resent)",
                                    detail={"attempt": aid}) from e
        media = wire.parse_media(text)
    if not media:
        reason = _refusal_reason(text)
        if after is None:  # cannot tell whether it was processed (narration never carries a reading)
            store.finish(aid, "unknown", error="no media, no quota reading: " + reason[:200])
            err = errors.unknown_outcome("genai/generate", "reply had neither media nor a quota reading")
            err.detail.update(attempt=aid, raw=raw)
            raise err
        if charged:  # paid for and nothing to show: keep the input blocked until someone has looked
            store.finish(aid, "unknown", error="charged, no media: " + reason[:250], charged=charged,
                         quota_after=after.remaining)
            raise errors.GvidsError("generate.charged_no_media", f"charged {charged} but no media: {reason[:200]}",
                                    exit_code=61, charged="yes",
                                    next_action=f"read the kept reply {raw}; then `gvids jobs resolve {aid} --void` "
                                                "(add `--abandon-paid` if it asks) before sending this input again", detail={"attempt": aid, "raw": raw})
        store.finish(aid, "failed", error=reason[:300], charged=0, quota_after=after.remaining)
        raise errors.GvidsError("generate.no_media", f"Vids returned no media: {reason[:200]}", exit_code=1,
                                charged="no", next_action="rephrase the prompt; see `gvids jobs show`",
                                detail={"attempt": aid})
    m = media[0]
    dest = Path(out) if out else paths.out_dir() / f"{aid}.{m.ext}"
    # An async job keeps its operation name until the file is safe, so `jobs fetch` can always poll again.
    store.finish(aid, "downloading", url=("op:" + op) if op else m.url, width=m.width, height=m.height,
                 charged=charged, quota_after=after.remaining if after else None)
    try:
        await sess.download(m.url, dest, check=m.ext if m.ext in CHECKS else None)
    except BaseException as e:
        store.finish(aid, "fetch_pending", error=(e.code if isinstance(e, errors.GvidsError) else type(e).__name__))
        if isinstance(e, (KeyboardInterrupt, asyncio.CancelledError)):
            raise
        if isinstance(e, errors.GvidsError):
            _cool(store, sess.profile, e)  # a 429 on the download cools the profile here too, not only in the CLI
            if e.code in ("download.failed", "media.invalid"):
                e.next_action = (f"`gvids jobs fetch {aid}`; if it keeps failing the temp URL has expired: give it "
                                 f"up with `gvids jobs resolve {aid} --void` (add `--abandon-paid` if it asks)")
            e.charged = word
            e.detail["attempt"] = aid
            raise
        raise errors.GvidsError("download.failed", f"download failed: {type(e).__name__}", exit_code=9, charged=word,
                                retryable=True, next_action=f"gvids jobs fetch {aid}", detail={"attempt": aid}) from e
    # The signed temp URL is dropped once the file is safe on disk, and so is the kept reply that carries it.
    store.finish(aid, "ok", file=str(dest), sha256=sha256(dest), size=dest.stat().st_size, url=None)
    _drop_raw(raw)
    res = {"ok": True, "attempt": aid, "file": str(dest), "mime": m.mime, "charged": charged,
           "quota": {after.name: after.remaining} if after else None, "doc_id": doc, "profile": sess.profile}
    if m.width:
        res.update(width=m.width, height=m.height)
    return res


async def omni_t2v(sess: Session, store: Store, *, prompt: str, seconds: int, orientation: str, resolution: str,
                   take: int = 1, out: Path | None = None, force: bool = False,
                   batch: str | None = None, task: str | None = None) -> dict:
    params = {"prompt": prompt, "seconds": seconds, "orientation": orientation, "resolution": resolution}
    if take != 1:
        params["take"] = take  # a second candidate of the same shot is a different input
    r = await _generate(
        sess, store, kind="omni_t2v", feature=wire.feature("omni_t2v").feature_id,
        params=params, need=seconds, out=out, force=force, batch=batch, task=task,
        build=lambda doc: wire.omni_t2v_body(doc, prompt, seconds, orientation, resolution))
    r["charged_seconds"] = r.pop("charged", 0)
    return r


REF_MARKER = "GVIDSPROMPTSLOT"


async def omni_i2v(sess: Session, store: Store, *, images: list[Path], prompt: str, seconds: int, orientation: str,
                   resolution: str, take: int = 1, out: Path | None = None, force: bool = False,
                   batch: str | None = None, task: str | None = None) -> dict:
    """Omni video from 1–3 reference images (图片 1..N) plus a prompt. The editor uploads the images and
    builds the request; it is stopped in the browser, patched and sent through the ledger (one send)."""
    imgs = [Path(i) for i in images]
    if not 1 <= len(imgs) <= 3:
        raise errors.usage("give 1 to 3 reference images")
    for i in imgs:
        if not i.is_file() or i.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
            raise errors.usage(f"not a JPG/PNG/WebP image: {i}")
    params = {"images": [sha256(i) for i in imgs], "prompt": prompt, "seconds": seconds,
              "orientation": orientation, "resolution": resolution}
    if take != 1:
        params["take"] = take
    held: dict = {}

    async def capture() -> None:  # unmetered: upload + build in the editor, aborted before it leaves
        held["doc"] = await ensure_doc(sess, store)
        held["body"] = await sess.capture_ref_body(held["doc"], imgs, REF_MARKER)
        wire.omni_ref_body(held["body"], held["doc"], REF_MARKER, prompt, seconds, orientation, resolution)

    def build(doc: str) -> list:
        if "body" not in held:  # the dry run before anything is touched: just check the knobs
            return wire.omni_t2v_body(doc, prompt, seconds, orientation, resolution)
        return wire.omni_ref_body(held["body"], held["doc"], REF_MARKER, prompt, seconds, orientation, resolution)
    r = await _generate(sess, store, kind="omni_i2v", feature=wire.feature("omni_i2v").feature_id, params=params,
                        need=seconds,
                        out=out, force=force, batch=batch, task=task, build=build, prepare=capture)
    r["charged_seconds"] = r.pop("charged", 0)
    return r


async def narration(sess: Session, store: Store, *, text: str, voice: str, out: Path | None = None,
                    force: bool = False, batch: str | None = None, task: str | None = None) -> dict:
    return await _generate(sess, store, kind="narration", feature=wire.feature("narration").feature_id,
                           params={"text": text, "voice": voice},
                           out=out, force=force, batch=batch, task=task,
                           build=lambda doc: wire.narration_body(text, voice))


async def music(sess: Session, store: Store, *, prompt: str, full_song: bool = False, out: Path | None = None,
                force: bool = False, batch: str | None = None, task: str | None = None) -> dict:
    kind = "music_song" if full_song else "music_clip"
    return await _generate(sess, store, kind=kind,
                           feature=wire.feature(kind).feature_id, params={"prompt": prompt}, out=out, force=force,
                           batch=batch, task=task, timeout_s=600, build=lambda doc: wire.music_body(prompt, full_song))


async def image(sess: Session, store: Store, *, prompt: str, aspect: str | None = None, style: str | None = None,
                out: Path | None = None, force: bool = False, batch: str | None = None, task: str | None = None) -> dict:
    params = {"prompt": prompt}
    if aspect or style:
        params.update(aspect=aspect, style=style)
    return await _generate(sess, store, kind="image", feature=wire.feature("image").feature_id, params=params,
                           out=out, force=force,
                           batch=batch, task=task, build=lambda doc: wire.image_body(doc, prompt, aspect, style))


async def _poll(sess: Session, op: str, timeout_s: float, every_s: float = 8) -> str:
    """Poll an operation until its reply carries media. Raises TimeoutError past timeout_s."""
    deadline = time.monotonic() + timeout_s
    while True:
        text = await sess.operation(op)
        if wire.parse_media(text):
            return text
        try:
            j = json.loads(text)
        except ValueError:
            j = None
        if isinstance(j, dict) and j.get("done") and j.get("error"):  # finished, and Google says it failed
            raise errors.GvidsError("operation.failed", f"Google reports the operation failed: {str(j['error'])[:200]}",
                                    exit_code=9, retryable=False,
                                    next_action="the handle is kept; check `gvids quota`, then give the paid result up "
                                                "with `gvids jobs resolve <id> --void --abandon-paid`")
        if time.monotonic() + every_s > deadline:
            raise TimeoutError(f"operation not done after {timeout_s:.0f}s")
        await asyncio.sleep(every_s)


async def fetch(sess: Session, store: Store, aid: str, out: Path | None = None) -> dict:
    a = store.attempt(aid)
    if not a:
        raise errors.usage(f"no attempt {aid}")
    if not a.get("url"):
        raise errors.usage(f"attempt {a['id']} ({a['status']}) has no media URL to fetch",
                           next_action=f"if it never produced one: `gvids jobs resolve {a['id']} --void`")
    word = _charged_word(a.get("charged"), metered=a.get("kind") != "narration")
    src = a["url"]
    media_ext = None
    sess.admit = lambda spacing=True: admission.admitted(store, sess.profile, spacing=spacing)
    sess.canvas_of = store.canvas_of
    try:
        admission.gate(store, sess.profile)  # a cooling or broken-out profile does not poll either; the handle stays
        if src.startswith("op:"):  # poll the kept operation; the row keeps it until the file is on disk
            try:
                text = await _poll(sess, src[3:], 120)
            except (TimeoutError, asyncio.TimeoutError) as e:
                raise errors.GvidsError("fetch.pending", "the operation is still not done", exit_code=9,
                                        retryable=True, next_action=f"`gvids jobs fetch {a['id']}` later") from e
            media = wire.parse_media(text)
            if not media:
                raise errors.GvidsError("fetch.pending", "operation finished without media", exit_code=9)
            if not store.move(a["id"], (a["status"],), "downloading", width=media[0].width,
                              height=media[0].height):
                raise errors.GvidsError("fetch.settled", f"attempt {a['id']} was settled meanwhile", exit_code=2,
                                        next_action=f"`gvids jobs show {a['id']}`")
            a["status"] = "downloading"
            src = media[0].url
            media_ext = media[0].ext
        ext = media_ext or {"narration": "wav", "music_clip": "wav", "music_song": "wav",
                            "image": "png"}.get(a.get("kind"), "mp4")
        dest = Path(out or a.get("file") or paths.out_dir() / f"{a['id']}.{ext}")
        try:
            await sess.download(src, dest, check=ext)
        except errors.GvidsError as e:
            if e.code in ("download.failed", "media.invalid"):  # an expired temp URL fails the same way every time
                e.next_action = (f"`gvids jobs fetch {a['id']}` again; if it keeps failing the temp URL has expired: "
                                 f"give it up with `gvids jobs resolve {a['id']} --void` (add `--abandon-paid` if it asks)")
            raise
        except Exception as e:  # noqa: BLE001
            raise errors.GvidsError("download.failed", f"download failed: {type(e).__name__}", exit_code=9,
                                    retryable=True, next_action=f"the temp URL may have expired: `gvids jobs fetch "
                                    f"{a['id']}` again, or give it up with `gvids jobs resolve {a['id']} --void "
                                    f"--abandon-paid`") from e
    except (KeyboardInterrupt, asyncio.CancelledError):
        raise
    except Exception as e:  # noqa: BLE001 - network trouble while polling: still pending, charge per the ledger
        if not isinstance(e, errors.GvidsError):
            e = errors.GvidsError("fetch.pending", f"poll failed: {type(e).__name__}", exit_code=9, retryable=True,
                                  next_action=f"`gvids jobs fetch {a['id']}` later")
        e.charged = word  # whatever went wrong here, the charge is what the ledger says
        e.detail["attempt"] = a["id"]
        if e.code == "remote.refused" and "cooling" not in e.detail:
            e.detail["cooling"] = admission.record_refusal(store, sess.profile, e.message)
        raise e
    if not store.move(a["id"], (a["status"],), "ok", file=str(dest), sha256=sha256(dest), size=dest.stat().st_size,
                      url=None):  # settled by hand meanwhile: that settlement stands, the file is still handed over
        return {"ok": True, "attempt": a["id"], "file": str(dest), "warnings": [
            f"attempt {a['id']} was settled by hand while fetching; the ledger keeps that settlement"]}
    _drop_raw(str(paths.home() / "raw" / f"{a['id']}.txt"))
    return {"ok": True, "attempt": a["id"], "file": str(dest)}


def _charged_word(charged, metered: bool = True) -> str:
    if not metered:
        return "no"
    return "unknown" if charged is None else ("yes" if charged else "no")


def _drop_raw(raw: str | None) -> None:
    if raw:
        try:
            Path(raw).unlink()
        except OSError:
            pass


def _keep_raw(aid: str, text: str) -> str | None:
    """Keep the first 256 KB of a reply, so a charged-but-unreadable result can still be traced by hand."""
    try:
        d = paths.private_dir(paths.home() / "raw")
        p = d / f"{aid}.txt"
        with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(text[:262144])
        return str(p)
    except OSError:
        return None


def _refusal_reason(text: str) -> str:
    m = re.search(r'"([^"]{12,200}(?:policy|safety|unable|无法|违反|政策)[^"]{0,200})"', text, re.I)
    return m.group(1) if m else text[:300]


def check_file(path: Path) -> bool:
    return clip_ok(path)


async def avatar(sess: Session, store: Store, *, text: str, avatar: str = "jingle", voice: str | None = None,
                 out: Path | None = None, force: bool = False, batch: str | None = None, task: str | None = None) -> dict:
    """Talking avatar: Gemini TTS of `text` (unmetered), then a preset actor lip-synced to it (avatar bucket)."""
    key = avatar.lower() if avatar.isascii() else avatar
    info = wire.AVATARS_124.get(key)
    if not info:
        raise errors.usage(f"unknown avatar {avatar!r}; see `gvids avatars`")
    voice = voice or wire.AVATAR_VOICE.get(key) or "puck"
    if not text.strip():
        raise errors.usage("avatar script is empty")
    ref: dict = {}

    async def prepare():
        t = await sess.genai("generate", wire.narration_body(text, voice, for_avatar=True), timeout_s=120)
        r = wire.parse_audio_ref(t)
        if not r:
            raise errors.GvidsError("avatar.no_audio", "the TTS step returned no audio to lip-sync", exit_code=1,
                                    next_action="shorten or rephrase the script")
        ref["key"], ref["mime"] = r

    return await _generate(
        sess, store, kind="avatar", feature=wire.feature("avatar").feature_id, params={"text": text, "avatar": key, "voice": voice}, need=1,
        out=out, force=force, batch=batch, task=task, timeout_s=600, method="streamGenerate", prepare=prepare,
        follow=True,
        build=lambda doc: wire.avatar_body(doc, ref.get("key", "0" * 40), ref.get("mime", "audio/mpeg"), info["actor"]))


UPLOAD_LIMIT_MB = float(os.environ.get("GVIDS_UPLOAD_LIMIT_MB", 15.0))


def upload_proxy(clip: Path, limit_mb: float | None = None) -> Path:
    """The file to upload for an Omni extend/edit: the clip itself when it is small enough, else an H.264
    proxy (CRF 23, AAC 128k) made once per source and kept under out/proxies/<sha256[:16]>.mp4.

    Uploads of 40+ MB timed out in the Vids editor; 12.8 MB went through. The proxy only travels to Vids:
    the extend output is Vids' own render, and a film takes only the new part of it."""
    clip = Path(clip)
    limit = UPLOAD_LIMIT_MB if limit_mb is None else limit_mb
    if clip.stat().st_size <= limit * 1024 * 1024:
        return clip
    dest = paths.out_dir() / "proxies" / f"{sha256(clip)[:16]}.mp4"
    if dest.is_file() and clip_ok(dest):
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.stem + ".part.mp4")
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-c:v", "libx264", "-crf", "23",
                            "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                            "-movflags", "+faststart", str(part)], capture_output=True, text=True, timeout=900)
    except FileNotFoundError as e:
        raise errors.usage("ffmpeg is needed to shrink a large clip before upload",
                           next_action="brew install ffmpeg") from e
    if r.returncode != 0 or not clip_ok(part):
        part.unlink(missing_ok=True)
        raise errors.GvidsError("proxy.failed", f"could not make an upload proxy: {r.stderr[-300:]}", exit_code=1)
    os.replace(part, dest)
    return dest


def _probe(clip: Path) -> tuple[float, int, int]:
    """(duration s, width, height) of a local clip via ffprobe."""
    import subprocess
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height:format=duration", "-of", "json", str(clip)],
                           capture_output=True, text=True, timeout=60)
        j = json.loads(r.stdout or "{}")
        s = j["streams"][0]
        return float(j["format"]["duration"]), int(s["width"]), int(s["height"])
    except FileNotFoundError as e:
        raise errors.usage("ffprobe is needed to read the source clip") from e
    except Exception as e:  # noqa: BLE001
        raise errors.usage(f"{clip} is not a readable video") from e


async def omni_clip(sess: Session, store: Store, *, clip: Path, prompt: str, mode: str, seconds: int | None = None,
                    orientation: str | None = None, resolution: str = "720p", out: Path | None = None,
                    force: bool = False, batch: str | None = None, task: str | None = None) -> dict:
    """Omni modify / extend a local clip: upload it onto the profile's doc once (cached by sha256), then generate."""
    clip = Path(clip)
    if not clip.is_file():
        raise errors.usage(f"no such clip: {clip}")
    dur, w, h = _probe(clip)
    orientation = orientation or ("portrait" if h > w else "landscape")
    if mode == "edit":  # captured only with output length == source length, source 3..15 s
        if not 2.9 <= dur <= 15.1:  # 0.1 s for container / stream rounding
            raise errors.usage(f"Omni edit takes a 3–15 s clip; {clip.name} is {dur:.1f} s (trim it first)")
        if seconds is not None and seconds != max(3, min(15, round(dur))):
            raise errors.usage("Omni edit keeps the source length; drop -s (or trim the clip)")
        seconds = max(3, min(15, round(dur)))
    elif seconds is None:
        seconds = 8
    sha = sha256(clip)
    held: dict = {}

    async def upload() -> None:  # runs after the ledger, cooling and quota checks: nothing remote before them
        up = upload_proxy(clip)  # large sources go up as a smaller proxy; the output is Vids' own render either way
        up_sha = sha if up == clip else sha256(up)
        doc = await ensure_doc(sess, store)
        drive_id = store.upload_for(up_sha, sess.profile, doc)
        if not drive_id:
            await sess.insert_files(doc, [up])
            # Bound by Drive's own upload reply (same file name and byte count), not by which clips happened
            # to stream; without that reply nothing is guessed and nothing is charged.
            drive_id = getattr(sess, "uploaded", {}).get(up.name)
            if not drive_id:
                raise errors.ui_drift(f"the upload of {up.name} finished but Drive's reply naming it was not seen; "
                                      "nothing was charged")
            store.add_upload(up_sha, sess.profile, doc, drive_id, up.name)
        held["drive_id"] = drive_id

    params = {"clip_sha256": sha, "prompt": prompt, "mode": mode, "seconds": seconds, "orientation": orientation,
              "resolution": resolution}
    r = await _generate(
        sess, store, kind=f"omni_{mode}", feature=wire.feature(f"omni_{mode}").feature_id, params=params, need=seconds,
        out=out, force=force, batch=batch, task=task, prepare=upload,
        build=lambda d: wire.omni_clip_body(mode, d, held.get("drive_id", "TEST_DRY_RUN_CLIP"), prompt, dur, seconds,
                                            orientation, resolution))
    r["charged_seconds"] = r.pop("charged", 0)
    r["source_drive_id"] = held.get("drive_id")
    if mode == "edit" and r.get("file"):  # Vids keeps the source length; say so when it did not
        try:
            got = _probe(Path(r["file"]))[0]
            if abs(got - dur) > 0.5:
                r["length_mismatch"] = {"source_s": round(dur, 2), "output_s": round(got, 2)}
        except errors.GvidsError:
            pass
    return r
