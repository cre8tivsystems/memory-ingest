"""Local SQLite state: runs, what has been processed, and the review queue of candidates.

Candidate status flow:  pending -> approved -> loaded
                                -> rejected
                        approved -> duplicate   (a near-identical memory already exists)
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import Candidate, content_hash

STATUSES = ("pending", "approved", "rejected", "loaded", "duplicate", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    source_path TEXT NOT NULL,
    source_type TEXT NOT NULL,
    model TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats TEXT
);
CREATE TABLE IF NOT EXISTS processed (
    key TEXT PRIMARY KEY,            -- source:id:updated_at, or a note key
    run_id INTEGER,
    title TEXT,
    status TEXT NOT NULL,            -- done | error
    candidates INTEGER DEFAULT 0,
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY,
    hash TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    memory_type TEXT NOT NULL,
    tags TEXT NOT NULL,              -- JSON list
    origin TEXT,
    title TEXT,
    date TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    run_id INTEGER,
    source_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    destination_id TEXT,
    note TEXT                        -- why it was skipped or failed
);
CREATE INDEX IF NOT EXISTS candidates_status ON candidates(status);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------ runs

    def start_run(self, source_path: str, source_type: str, model: str | None) -> int:
        cur = self.db.execute("INSERT INTO runs (source_path, source_type, model, started_at) VALUES (?,?,?,?)",
                              (source_path, source_type, model, now()))
        self.db.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, stats: dict) -> None:
        self.db.execute("UPDATE runs SET finished_at=?, stats=? WHERE id=?", (now(), json.dumps(stats), run_id))
        self.db.commit()

    # ------------------------------------------------------------------ processed

    def is_done(self, key: str) -> bool:
        row = self.db.execute("SELECT status FROM processed WHERE key=?", (key,)).fetchone()
        return bool(row and row["status"] == "done")

    def mark(self, key: str, run_id: int, title: str, status: str, candidates: int = 0, error: str = "") -> None:
        self.db.execute(
            "INSERT INTO processed (key, run_id, title, status, candidates, error, processed_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET run_id=excluded.run_id, status=excluded.status, "
            "candidates=excluded.candidates, error=excluded.error, processed_at=excluded.processed_at",
            (key, run_id, title, status, candidates, error[:1000], now()))
        self.db.commit()

    def errors(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM processed WHERE status='error' ORDER BY processed_at").fetchall()

    # ------------------------------------------------------------------ candidates

    def add_candidates(self, cands: list[Candidate], run_id: int, source_key: str, status: str = "pending") -> int:
        """Insert new candidates; identical content already in the queue is ignored."""
        added = 0
        for c in cands:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO candidates (hash, content, memory_type, tags, origin, title, date, status, "
                "run_id, source_key, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (c.hash, c.content, c.memory_type, json.dumps(c.tags), c.origin, c.title, c.date, status,
                 run_id, source_key, now(), now()))
            added += cur.rowcount
        self.db.commit()
        return added

    def candidates(self, status: str | None = None, tag: str | None = None, origin: str | None = None,
                   limit: int | None = None) -> list[sqlite3.Row]:
        sql, args = "SELECT * FROM candidates WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status)
        if tag:
            sql += " AND EXISTS (SELECT 1 FROM json_each(candidates.tags) WHERE value=?)"
            args.append(tag)
        if origin:
            sql += " AND origin LIKE ?"
            args.append(f"{origin}%")
        sql += " ORDER BY date, id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.db.execute(sql, args).fetchall()

    def set_status(self, ids: list[int], status: str, note: str = "", destination_id: str = "") -> int:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        n = 0
        for i in ids:
            n += self.db.execute(
                "UPDATE candidates SET status=?, note=?, destination_id=COALESCE(NULLIF(?, ''), destination_id), "
                "updated_at=? WHERE id=?", (status, note, destination_id, now(), i)).rowcount
        self.db.commit()
        return n

    def edit(self, cid: int, content: str | None = None, tags: list[str] | None = None,
             memory_type: str | None = None) -> None:
        row = self.db.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        if not row:
            raise KeyError(cid)
        if row["status"] == "loaded":
            raise ValueError("this candidate is already in the memory store; edit it there")
        content = content if content is not None else row["content"]
        dup = self.db.execute("SELECT id FROM candidates WHERE hash=? AND id<>?", (content_hash(content), cid)).fetchone()
        if dup:
            raise ValueError(f"candidate {dup['id']} already has this content")
        self.db.execute(
            "UPDATE candidates SET content=?, hash=?, tags=?, memory_type=?, updated_at=? WHERE id=?",
            (content, content_hash(content), json.dumps(tags if tags is not None else json.loads(row["tags"])),
             memory_type or row["memory_type"], now(), cid))
        self.db.commit()

    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM candidates GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}


def row_to_candidate(row: sqlite3.Row) -> Candidate:
    return Candidate(content=row["content"], memory_type=row["memory_type"], tags=json.loads(row["tags"]),
                     origin=row["origin"] or "", title=row["title"] or "", date=row["date"] or "")
