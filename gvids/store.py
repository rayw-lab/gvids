"""SQLite ledger: per-profile scratch doc, every submit attempt, per-profile admission state.

Connection rules follow gflow-cli data/store.py (owner-only file, WAL, busy_timeout, BEGIN IMMEDIATE for
reservations). Attempts are written BEFORE the request leaves the machine, so a crash leaves a `reserved`
row; `gvids jobs fetch` / `gvids jobs resolve` settle it.

Tables: `attempts` (the ledger), `docs` (scratch doc per profile), `admission` (per profile: cooldown,
launch times, cached quota), `send_slot` (last admitted send, for machine-wide spacing), `holds` (timed
holds such as a batch stopped on refusals), `uploads` (Drive ids of clips put on a doc), `doc_canvas`.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import errors, paths

SCHEMA_VERSION = 1
# Statuses that mean "a submit may have happened and is not settled": they block resending that input.
PENDING = ("reserved", "unknown", "downloading", "fetch_pending")
PENDING_SQL = ",".join(f"'{s}'" for s in PENDING)
DDL = """
CREATE TABLE IF NOT EXISTS docs (
  profile TEXT PRIMARY KEY, doc_id TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY, created_at REAL NOT NULL, finished_at REAL,
  profile TEXT NOT NULL, kind TEXT NOT NULL, feature INTEGER, input_key TEXT NOT NULL,
  params TEXT NOT NULL, doc_id TEXT, status TEXT NOT NULL,
  quota_before INTEGER, quota_after INTEGER, charged INTEGER,
  url TEXT, width INTEGER, height INTEGER, file TEXT, sha256 TEXT, size INTEGER,
  error TEXT, batch TEXT, task TEXT
);
CREATE INDEX IF NOT EXISTS attempts_key ON attempts(input_key, status);
CREATE INDEX IF NOT EXISTS attempts_profile ON attempts(profile, created_at);
CREATE TABLE IF NOT EXISTS admission (
  profile TEXT PRIMARY KEY, cooldown_until REAL DEFAULT 0, last_launch_at REAL DEFAULT 0,
  last_done_at REAL DEFAULT 0, last_refusal_at REAL DEFAULT 0, refusals INTEGER DEFAULT 0,
  cooling_why TEXT, quota_json TEXT, quota_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS send_slot (name TEXT PRIMARY KEY, last_send_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS holds (name TEXT PRIMARY KEY, until REAL NOT NULL, why TEXT);
CREATE TABLE IF NOT EXISTS doc_canvas (doc_id TEXT PRIMARY KEY, canvas TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS uploads (
  sha256 TEXT NOT NULL, profile TEXT NOT NULL, doc_id TEXT NOT NULL, drive_id TEXT NOT NULL, name TEXT,
  created_at REAL NOT NULL, PRIMARY KEY (sha256, profile, doc_id)
);
"""
ADMISSION_DEFAULT = {"cooldown_until": 0, "last_launch_at": 0, "last_done_at": 0, "last_refusal_at": 0,
                     "refusals": 0, "cooling_why": None, "quota_json": None, "quota_at": 0}


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or paths.db_path())
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        try:
            self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        except sqlite3.Error as e:
            raise errors.store(f"cannot open {self.path}: {e}") from e
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        v = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if v > SCHEMA_VERSION:
            raise errors.store(f"{self.path} has schema v{v}, this gvids knows v{SCHEMA_VERSION}; upgrade gvids")
        if v < SCHEMA_VERSION:
            # executescript commits on its own, so the migration carries its own transaction.
            self.conn.executescript("BEGIN IMMEDIATE;" + DDL + f"PRAGMA user_version={SCHEMA_VERSION};COMMIT;")

    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()

    # -- docs ------------------------------------------------------------
    def doc_for(self, profile: str) -> str | None:
        r = self.conn.execute("SELECT doc_id FROM docs WHERE profile=?", (profile,)).fetchone()
        return r["doc_id"] if r else None

    def set_doc(self, profile: str, doc_id: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO docs(profile, doc_id, created_at) VALUES(?,?,?) "
                      "ON CONFLICT(profile) DO UPDATE SET doc_id=excluded.doc_id, created_at=excluded.created_at",
                      (profile, doc_id, time.time()))

    def upload_for(self, sha: str, profile: str, doc_id: str) -> str | None:
        """Drive id of a local file already uploaded onto this profile's doc (so Omni edit/extend can point at it)."""
        r = self.conn.execute("SELECT drive_id FROM uploads WHERE sha256=? AND profile=? AND doc_id=?",
                              (sha, profile, doc_id)).fetchone()
        return r["drive_id"] if r else None

    def add_upload(self, sha: str, profile: str, doc_id: str, drive_id: str, name: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO uploads(sha256, profile, doc_id, drive_id, name, created_at) "
                      "VALUES(?,?,?,?,?,?)", (sha, profile, doc_id, drive_id, name, time.time()))

    def canvas_of(self, doc_id: str) -> str | None:
        """The canvas `doc new` picked, so reopening an empty doc's start dialog keeps it."""
        r = self.conn.execute("SELECT canvas FROM doc_canvas WHERE doc_id=?", (doc_id,)).fetchone()
        return r["canvas"] if r else None

    def set_canvas(self, doc_id: str, canvas: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO doc_canvas(doc_id, canvas) VALUES(?,?)", (doc_id, canvas))

    # -- attempts --------------------------------------------------------
    def reserve(self, *, profile: str, kind: str, feature: int | None, input_key: str, params: dict,
                doc_id: str | None, quota_before: int | None, batch: str | None = None, task: str | None = None,
                hold: bool = False) -> str:
        """Insert a `reserved` row unless the same input is already in flight or unsettled.

        The check and the insert share one BEGIN IMMEDIATE, so two processes cannot both pass. A cooldown
        written by another process while this one waited is checked in the same transaction.
        hold=True records something that already happened (a setup step may have sent): a cooldown must not
        stop that row from being written, or the input would lose its hold."""
        aid = uuid.uuid4().hex[:12]
        with self.tx() as c:
            now = time.time()  # read once the write lock is ours: a hold that ran out while we waited is over
            m = c.execute("SELECT why FROM holds WHERE name='machine' AND until>?", (now,)).fetchone()
            if not hold and m:  # checked first, as gate() and admitted() do: the machine stop outranks a cooldown
                raise errors.machine_held(m[0])
            f = c.execute("SELECT cooldown_until FROM admission WHERE profile=?", (profile,)).fetchone()
            if not hold and f and (f[0] or 0) > now:
                raise errors.cooling(profile, f[0])
            r = c.execute(f"SELECT id, status FROM attempts WHERE input_key=? AND status IN ({PENDING_SQL}) "
                          "ORDER BY created_at DESC LIMIT 1", (input_key,)).fetchone()
            if r:
                raise errors.pending(r["id"], r["status"])
            c.execute("INSERT INTO attempts(id, created_at, profile, kind, feature, input_key, params, doc_id, status, "
                      "quota_before, batch, task) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (aid, now, profile, kind, feature, input_key, json.dumps(params, ensure_ascii=False),
                       doc_id, "reserved", quota_before, batch, task))
        return aid

    def finish(self, aid: str, status: str, **fields) -> None:
        cols = ["status=?", "finished_at=?"] + [f"{k}=?" for k in fields]
        with self.tx() as c:
            c.execute(f"UPDATE attempts SET {', '.join(cols)} WHERE id=?", (status, time.time(), *fields.values(), aid))

    def move(self, aid: str, was: tuple[str, ...], status: str, **fields) -> bool:
        """Like finish, only from one of the states WAS (read before): False when it moved on meanwhile."""
        cols = ["status=?", "finished_at=?"] + [f"{k}=?" for k in fields]
        with self.tx() as c:
            return c.execute(f"UPDATE attempts SET {', '.join(cols)} WHERE id=? AND status IN "
                             f"({', '.join('?' * len(was))})",
                             (status, time.time(), *fields.values(), aid, *was)).rowcount == 1

    def attempt(self, aid: str) -> dict | None:
        """By id, or by an unambiguous prefix of it (at least 4 characters, no wildcards)."""
        r = self.conn.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
        if r:
            return dict(r)
        if len(aid) < 4 or not re.fullmatch(r"[0-9a-f]+", aid):
            return None
        rows = self.conn.execute("SELECT * FROM attempts WHERE substr(id, 1, ?)=? LIMIT 2", (len(aid), aid)).fetchall()
        if len(rows) > 1:
            raise errors.usage(f"attempt prefix {aid!r} matches more than one attempt; give more of the id")
        return dict(rows[0]) if rows else None

    def attempts(self, limit: int = 20, profile: str | None = None, batch: str | None = None) -> list[dict]:
        q, args, conds = "SELECT * FROM attempts", [], []
        if profile:
            conds.append("profile=?")
            args.append(profile)
        if batch:
            conds.append("batch=?")
            args.append(batch)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.conn.execute(q, args)]

    def pending_for_key(self, input_key: str) -> dict | None:
        r = self.conn.execute(f"SELECT * FROM attempts WHERE input_key=? AND status IN ({PENDING_SQL}) "
                              "ORDER BY created_at DESC LIMIT 1", (input_key,)).fetchone()
        return dict(r) if r else None

    def unsettled(self, profile: str | None = None) -> list[dict]:
        q = f"SELECT * FROM attempts WHERE status IN ({PENDING_SQL})" + (
            " AND profile=? AND kind!='flow_image'" if profile else "")  # a profile's Vids work only
        return [dict(r) for r in self.conn.execute(q + " ORDER BY created_at", (profile,) if profile else ())]

    def submits_since(self, profile: str, since: float) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM attempts WHERE profile=? AND created_at>? "
                                 "AND kind!='flow_image'", (profile, since)).fetchone()[0]  # Flow is not Vids

    def done_for_key(self, input_key: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM attempts WHERE input_key=? AND status='ok' ORDER BY created_at DESC LIMIT 1",
                              (input_key,)).fetchone()
        return dict(r) if r else None

    def recent_failures(self, input_key: str, window_s: float = 86400) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM attempts WHERE input_key=? AND status='failed' AND created_at>?",
                                 (input_key, time.time() - window_s)).fetchone()[0]

    # -- admission (per profile) -------------------------------------------
    def admission_row(self, profile: str) -> dict:
        r = self.conn.execute("SELECT * FROM admission WHERE profile=?", (profile,)).fetchone()
        return dict(r) if r else {"profile": profile, **ADMISSION_DEFAULT}

    def admission_update(self, profile: str, **fields) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO admission(profile) VALUES(?) ON CONFLICT(profile) DO NOTHING", (profile,))
            if fields:
                c.execute(f"UPDATE admission SET {', '.join(f'{k}=?' for k in fields)} WHERE profile=?",
                          (*fields.values(), profile))

    # -- holds -------------------------------------------------------------
    def hold(self, name: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM holds WHERE name=? AND until>?", (name, time.time())).fetchone()
        return dict(r) if r else None

    def set_hold(self, name: str, seconds: float, why: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO holds(name, until, why) VALUES(?,?,?) "
                      "ON CONFLICT(name) DO UPDATE SET until=excluded.until, why=excluded.why",
                      (name, time.time() + seconds, why))
