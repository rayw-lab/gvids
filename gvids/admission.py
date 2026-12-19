"""When a profile may send: cooldown after a refusal, launch spacing, an hourly cap, machine-wide send spacing.

One Google account, used politely:
- a refusal (HTTP 403/429 only) cools the profile FIRST_COOLDOWN_S (30 min); a second refusal within
  REPEAT_WINDOW_S (2 h) cools it REPEAT_COOLDOWN_S (6 h). `gvids cooling` shows it, `gvids cooling --clear`
  lifts it by hand;
- the same profile waits PROFILE_GAP_S (60 s) after its last finished job before the next launch;
- a profile takes at most MAX_SUBMITS_PER_HOUR (12) submits per rolling hour, counted in the ledger;
  past that, gvids waits for the oldest one to age out (and says so on stderr);
- any two admitted sends on this machine are GLOBAL_GAP_S (15 s) apart.

Every launch passes `gate()` before opening a session and `wait_launch()` once its profile lease is held;
`admitted()` is the only place a generation request is let out, and `Store.reserve` re-checks the cooldown
in the same transaction that claims the submit. A batch stopped by refusals may not reopen for BATCH_HOLD_S.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from contextlib import asynccontextmanager

from . import errors
from .store import Store

FIRST_COOLDOWN_S = 30 * 60
REPEAT_COOLDOWN_S = 6 * 3600
REPEAT_WINDOW_S = 2 * 3600
PROFILE_GAP_S = int(os.environ.get("GVIDS_PROFILE_GAP_S", 60))
GLOBAL_GAP_S = int(os.environ.get("GVIDS_GLOBAL_GAP_S", 15))
MAX_SUBMITS_PER_HOUR = int(os.environ.get("GVIDS_MAX_SUBMITS_PER_HOUR", 12))
BATCH_HOLD_S = int(os.environ.get("GVIDS_BATCH_HOLD_S", 1800))
MACHINE_HOLD = "machine"  # a hold under this name stops every generation and poll; the published gvids never sets one
# Called inside record_refusal's transaction as fn(conn, profile, now, repeat); a maintainer's extension may
# add one. Whatever it returns (a dict) is merged into record_refusal's answer.
ON_REFUSAL: list = []


def record_refusal(store: Store, profile: str, why: str) -> dict:
    now = time.time()
    with store.tx() as c:
        c.execute("INSERT INTO admission(profile) VALUES(?) ON CONFLICT(profile) DO NOTHING", (profile,))
        row = dict(c.execute("SELECT * FROM admission WHERE profile=?", (profile,)).fetchone())
        repeat = now - (row["last_refusal_at"] or 0) < REPEAT_WINDOW_S
        cool = REPEAT_COOLDOWN_S if repeat else FIRST_COOLDOWN_S
        c.execute("UPDATE admission SET cooldown_until=?, last_refusal_at=?, refusals=?, cooling_why=? WHERE profile=?",
                  (now + cool, now, (row["refusals"] or 0) + 1 if repeat else 1, why[:200], profile))
        extra = {}
        for fn in ON_REFUSAL:  # an extension's failure must not take this profile's cooldown down with it
            c.execute("SAVEPOINT on_refusal")
            try:
                extra.update(fn(c, profile, now, repeat) or {})
            except Exception as e:  # noqa: BLE001
                c.execute("ROLLBACK TO on_refusal")
                extra.setdefault("hook_errors", []).append(f"{getattr(fn, '__name__', fn)}: {type(e).__name__}: {e}"[:200])
                print(f"gvids: refusal hook failed ({type(e).__name__}); the cooldown still holds", file=sys.stderr)
            c.execute("RELEASE on_refusal")
    return {"profile": profile, "cooldown_s": cool, "repeat": repeat, "until": now + cool, **extra}


def gate(store: Store, profile: str) -> None:
    """Raise unless this profile may launch now (no machine hold, not cooling)."""
    if (h := store.hold(MACHINE_HOLD)):
        raise errors.machine_held(h.get("why"))
    row = store.admission_row(profile)
    if (row["cooldown_until"] or 0) > time.time():
        raise errors.cooling(profile, row["cooldown_until"])


def cooling_status(store: Store, profile: str) -> dict:
    row = store.admission_row(profile)
    now = time.time()
    until = row["cooldown_until"] or 0
    return {"profile": profile, "cooling": until > now, "until": until if until > now else None,
            "why": row.get("cooling_why") if until > now else None,
            "submits_last_hour": store.submits_since(profile, now - 3600), "max_submits_per_hour": MAX_SUBMITS_PER_HOUR,
            **({"machine_hold": h.get("why")} if (h := store.hold(MACHINE_HOLD)) else {})}


def clear_cooling(store: Store, profile: str) -> bool:
    row = store.admission_row(profile)
    was = (row["cooldown_until"] or 0) > time.time()
    store.admission_update(profile, cooldown_until=0, refusals=0, cooling_why=None)
    return was


@asynccontextmanager
async def admitted(store: Store, profile: str, *, spacing: bool = True):
    """The point a request leaves: the only place a send or a poll is admitted.

    One BEGIN IMMEDIATE on its own connection reads this profile's cooldown, waits out GLOBAL_GAP_S since the
    last admitted send (spacing=True), records this send, and stays open while the caller hands the request to
    the browser; it commits when the block exits. record_refusal takes the same write lock, so there are only
    two orders: the refusal commits first and this request is stopped, or this request was admitted first."""
    conn = sqlite3.connect(store.path, isolation_level=None, timeout=30.0)
    said = False
    try:
        while True:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            held = conn.execute("SELECT why FROM holds WHERE name=? AND until>?", (MACHINE_HOLD, now)).fetchone()
            if held:
                conn.execute("ROLLBACK")
                raise errors.machine_held(held[0])
            row = conn.execute("SELECT cooldown_until FROM admission WHERE profile=?", (profile,)).fetchone()
            if row and (row[0] or 0) > now:
                conn.execute("ROLLBACK")
                raise errors.cooling(profile, row[0])
            wait = 0.0
            if spacing:
                last = conn.execute("SELECT last_send_at FROM send_slot WHERE name='global'").fetchone()
                wait = (last[0] if last else 0) + GLOBAL_GAP_S - now
            if wait <= 0:
                if spacing:
                    conn.execute("INSERT INTO send_slot(name, last_send_at) VALUES('global', ?) "
                                 "ON CONFLICT(name) DO UPDATE SET last_send_at=excluded.last_send_at", (now,))
                break
            conn.execute("ROLLBACK")
            if wait > 5 and not said:
                print(f"gvids: {profile} send waits {int(wait)} s (spacing)", file=sys.stderr)
                said = True
            await asyncio.sleep(min(wait, 5))
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")  # nothing left: the spacing slot is not used either
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def cache_quota(store: Store, profile: str, quotas: list) -> None:
    store.admission_update(profile, quota_json=json.dumps([q.to_dict() for q in quotas]), quota_at=time.time())


def cached_remaining(store: Store, profile: str, bucket: int = 36) -> int | None:
    row = store.admission_row(profile)
    if not row.get("quota_json"):
        return None
    for q in json.loads(row["quota_json"]):
        if q["bucket"] == bucket:
            return q["remaining"]
    return None


async def wait_launch(store: Store, profile: str) -> None:
    """Wait for the per-profile gap, the global gap and the hourly cap, then claim the launch slot.

    The check and the claim run in one BEGIN IMMEDIATE so two processes cannot launch together; the
    cooldown is re-checked on every pass, so a refusal elsewhere stops the wait."""
    said = False
    while True:
        gate(store, profile)
        now = time.time()
        with store.tx() as c:
            c.execute("INSERT INTO admission(profile) VALUES(?) ON CONFLICT(profile) DO NOTHING", (profile,))
            row = c.execute("SELECT last_done_at FROM admission WHERE profile=?", (profile,)).fetchone()
            last_any = c.execute("SELECT COALESCE(MAX(last_launch_at),0) FROM admission").fetchone()[0]
            hour = [r[0] for r in c.execute("SELECT created_at FROM attempts WHERE profile=? AND created_at>? "
                                            "AND kind!='flow_image' ORDER BY created_at",  # Flow is not Vids
                                            (profile, now - 3600))]
            cap_wait = (hour[0] + 3600 - now) if len(hour) >= MAX_SUBMITS_PER_HOUR else 0
            wait = max((row[0] or 0) + PROFILE_GAP_S - now, last_any + GLOBAL_GAP_S - now, cap_wait, 0)
            if wait <= 0:
                c.execute("UPDATE admission SET last_launch_at=? WHERE profile=?", (now, profile))
                return
        if wait > 20 and not said:
            print(f"gvids: {profile} waits {int(wait)} s ({'hourly cap' if cap_wait else 'launch spacing'})",
                  file=sys.stderr)
            said = True
        await asyncio.sleep(min(wait, 5))


def mark_done(store: Store, profile: str) -> None:
    store.admission_update(profile, last_done_at=time.time())
