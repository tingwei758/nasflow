"""SQLite item store.

One table keyed by torrent hash. The important invariant is that a human
decision is durable: `upsert_discovered` must never clobber a chosen TMDB id
or an `ignored` state, because re-seeing a torrent on the next poll should
not re-ask a question the human already answered.
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .models import Candidate
from .qbit import Torrent

# The persisted vocabulary. The board maps these to its own column names.
# "pending" sits before "identifying": a human must send it into the pipeline
# before anything else happens to it.
STATES = ("discovered", "pending", "identifying", "needs_you", "ready", "done", "ignored")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    hash            TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    content_path    TEXT NOT NULL,
    state           TEXT NOT NULL,
    kind            TEXT,
    reason          TEXT NOT NULL DEFAULT '',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    chosen_tmdb_id  INTEGER,
    dest_root       TEXT,
    discovered_at   REAL NOT NULL,
    updated_at      REAL NOT NULL,
    retry           INTEGER NOT NULL DEFAULT 0,
    video_count     INTEGER,
    total_bytes     INTEGER NOT NULL DEFAULT 0,
    completed_on    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS flags (
    name TEXT PRIMARY KEY
);
"""

# Columns added after the first release, applied to existing databases on open.
_MIGRATIONS = {
    "retry": "ALTER TABLE items ADD COLUMN retry INTEGER NOT NULL DEFAULT 0",
    "video_count": "ALTER TABLE items ADD COLUMN video_count INTEGER",
    "total_bytes": "ALTER TABLE items ADD COLUMN total_bytes INTEGER NOT NULL DEFAULT 0",
    "completed_on": "ALTER TABLE items ADD COLUMN completed_on INTEGER NOT NULL DEFAULT 0",
}


def _locked(method):
    """Serialise access: the poll thread and the web threadpool share one
    connection, and sqlite3 connections are not safe for concurrent use."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class Item:
    hash: str
    name: str
    content_path: str
    state: str
    kind: str | None
    reason: str
    chosen_tmdb_id: int | None
    dest_root: str | None
    discovered_at: float
    updated_at: float
    # A stop that can clear by itself (TMDB down, destination occupied) and is
    # retried by the next poll. Judgement stops wait for the human.
    retry: bool = False
    # None until `set_scan` runs: the scan hasn't happened yet, which is a
    # different fact from "the scan found zero video files".
    video_count: int | None = None
    total_bytes: int = 0
    completed_on: int = 0


class Store:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        present = {row["name"] for row in self._conn.execute("PRAGMA table_info(items)")}
        for column, statement in _MIGRATIONS.items():
            if column not in present:
                self._conn.execute(statement)
        self._conn.commit()

    @_locked
    def close(self) -> None:
        self._conn.close()

    @_locked
    def get_flag(self, name: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM flags WHERE name = ?", (name,)).fetchone()
        return row is not None

    @_locked
    def set_flag(self, name: str) -> None:
        with self._conn:
            self._conn.execute("INSERT OR IGNORE INTO flags (name) VALUES (?)", (name,))

    @_locked
    def is_empty(self) -> bool:
        return self._conn.execute("SELECT 1 FROM items LIMIT 1").fetchone() is None

    @_locked
    def ping(self) -> int:
        """Item count, as a health probe: the file is open, readable, and sane."""
        return self._conn.execute("SELECT count(*) FROM items").fetchone()[0]

    @_locked
    def upsert_discovered(self, torrent: Torrent) -> None:
        """Record a torrent we have seen, without disturbing prior decisions."""
        now = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO items (hash, name, content_path, state,
                                   completed_on, discovered_at, updated_at)
                VALUES (?, ?, ?, 'discovered', ?, ?, ?)
                ON CONFLICT(hash) DO UPDATE SET
                    name = excluded.name,
                    content_path = excluded.content_path,
                    completed_on = excluded.completed_on
                """,
                (torrent.hash, torrent.name, torrent.content_path, torrent.completed_on, now, now),
            )

    @_locked
    def park_pending(self, torrent: Torrent, reason: str) -> None:
        """Record a torrent as awaiting the owner's decision, in one commit.

        Recording it and then setting the state would be two commits, and a
        hard stop in the gap leaves a durable `discovered` row that the next
        start reads as an already-triaged database.

        Forcing `state = 'pending'` on conflict would clobber a decision
        anywhere else; it is safe here because the backlog pass is the only
        caller and runs only while every row already present is `pending` or
        the `discovered` leftover of an interrupted sweep.
        """
        now = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO items (hash, name, content_path, state, reason,
                                   completed_on, discovered_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)
                ON CONFLICT(hash) DO UPDATE SET
                    name = excluded.name,
                    content_path = excluded.content_path,
                    state = 'pending',
                    reason = excluded.reason,
                    completed_on = excluded.completed_on,
                    updated_at = excluded.updated_at
                """,
                (
                    torrent.hash,
                    torrent.name,
                    torrent.content_path,
                    reason,
                    torrent.completed_on,
                    now,
                    now,
                ),
            )

    @_locked
    def set_state(
        self, hash_: str, state: str, reason: str | None = None, retry: bool = False
    ) -> None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        with self._conn:
            self._conn.execute(
                "UPDATE items SET state = ?, reason = ?, retry = ?, updated_at = ? WHERE hash = ?",
                (state, reason or "", int(retry), time.time(), hash_),
            )

    @_locked
    def set_candidates(self, hash_: str, candidates: list[Candidate]) -> None:
        payload = json.dumps([asdict(c) for c in candidates], ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                "UPDATE items SET candidates_json = ?, updated_at = ? WHERE hash = ?",
                (payload, time.time(), hash_),
            )

    @_locked
    def get_candidates(self, hash_: str) -> list[Candidate]:
        row = self._conn.execute(
            "SELECT candidates_json FROM items WHERE hash = ?", (hash_,)
        ).fetchone()
        if row is None:
            return []
        return [Candidate(**raw) for raw in json.loads(row["candidates_json"])]

    @_locked
    def set_resolution(self, hash_: str, tmdb_id: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE items SET chosen_tmdb_id = ?, updated_at = ? WHERE hash = ?",
                (tmdb_id, time.time(), hash_),
            )

    @_locked
    def set_kind(self, hash_: str, kind: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE items SET kind = ?, updated_at = ? WHERE hash = ?",
                (kind, time.time(), hash_),
            )

    @_locked
    def set_linked(self, hash_: str, dest_root: str) -> None:
        with self._conn:
            self._conn.execute(
                """UPDATE items SET dest_root = ?, state = 'ready', reason = '',
                   updated_at = ? WHERE hash = ?""",
                (dest_root, time.time(), hash_),
            )

    @_locked
    def set_scan(self, hash_: str, kind: str | None, video_count: int, total_bytes: int) -> None:
        """Persist what the filesystem scan found, so `/api/torrents` never
        has to touch the filesystem itself."""
        with self._conn:
            self._conn.execute(
                """UPDATE items SET kind = ?, video_count = ?, total_bytes = ?,
                   updated_at = ? WHERE hash = ?""",
                (kind, video_count, total_bytes, time.time(), hash_),
            )

    @_locked
    def clear_decision(self, hash_: str) -> None:
        """Forget a prior answer, so the item can be re-sent through the
        pipeline and asked about again from scratch."""
        with self._conn:
            self._conn.execute(
                """UPDATE items SET chosen_tmdb_id = NULL, candidates_json = '[]',
                   dest_root = NULL, reason = '', retry = 0, updated_at = ?
                   WHERE hash = ?""",
                (time.time(), hash_),
            )

    @_locked
    def get(self, hash_: str) -> Item | None:
        row = self._conn.execute("SELECT * FROM items WHERE hash = ?", (hash_,)).fetchone()
        return _to_item(row) if row else None

    @_locked
    def all_items(self) -> list[Item]:
        rows = self._conn.execute("SELECT * FROM items ORDER BY updated_at DESC").fetchall()
        return [_to_item(r) for r in rows]

    @_locked
    def items_in(self, states: list[str]) -> list[Item]:
        if not states:
            return []
        placeholders = ",".join("?" for _ in states)
        rows = self._conn.execute(
            f"SELECT * FROM items WHERE state IN ({placeholders}) ORDER BY updated_at DESC",
            states,
        ).fetchall()
        return [_to_item(r) for r in rows]

    @_locked
    def counts_by_state(self) -> dict[str, int]:
        """Badge counts for the triage page's filter tabs. States with no rows
        are absent rather than zero, so the board doesn't render empty tabs."""
        rows = self._conn.execute("SELECT state, count(*) AS n FROM items GROUP BY state")
        return {row["state"]: row["n"] for row in rows}

    @_locked
    def items_for(self, states: list[str], q: str = "") -> list[Item]:
        """The triage page's query: newest-finished-first within the given
        states, optionally narrowed by a literal (non-wildcard) name search."""
        if not states:
            return []
        placeholders = ",".join("?" for _ in states)
        params: list[str] = list(states)
        sql = f"SELECT * FROM items WHERE state IN ({placeholders})"
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            sql += " AND name LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        sql += " ORDER BY completed_on DESC, discovered_at DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [_to_item(r) for r in rows]


def _to_item(row: sqlite3.Row) -> Item:
    return Item(
        hash=row["hash"],
        name=row["name"],
        content_path=row["content_path"],
        state=row["state"],
        kind=row["kind"],
        reason=row["reason"],
        chosen_tmdb_id=row["chosen_tmdb_id"],
        dest_root=row["dest_root"],
        discovered_at=row["discovered_at"],
        updated_at=row["updated_at"],
        retry=bool(row["retry"]),
        video_count=row["video_count"],
        total_bytes=row["total_bytes"],
        completed_on=row["completed_on"],
    )
