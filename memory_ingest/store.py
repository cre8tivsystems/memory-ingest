"""Local SQLite state: runs, what has been processed, and the review queue of candidates.

Candidate status flow:  pending -> approved -> loaded
                                -> rejected
                        approved -> duplicate   (a near-identical memory already exists)
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import UTC, datetime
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
CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    source_type TEXT NOT NULL,
    sample TEXT NOT NULL,            -- JSON list of conversation ids, in display order
    params TEXT NOT NULL,            -- JSON: strategy, size, min_chars, seed
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS variants (
    id INTEGER PRIMARY KEY,
    experiment_id INTEGER NOT NULL REFERENCES experiments(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    label TEXT NOT NULL,
    overrides TEXT NOT NULL,         -- JSON {dotted setting: value}; may hold an API key
    adopted_at TEXT
);
CREATE TABLE IF NOT EXISTS experiment_results (
    id INTEGER PRIMARY KEY,
    variant_id INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL,
    conversation_key TEXT NOT NULL,
    conversation_ref TEXT,
    message_hashes TEXT,
    title TEXT,
    date TEXT,
    chars INTEGER,
    memories TEXT NOT NULL DEFAULT '[]',  -- JSON list of candidate dicts, each may carry "rating"
    error TEXT,
    seconds REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE (variant_id, conversation_id)
);
CREATE TABLE IF NOT EXISTS progress (
    conversation TEXT PRIMARY KEY,   -- source:id
    messages INTEGER NOT NULL,       -- how many messages have been extracted
    hashes TEXT NOT NULL,            -- JSON list: a short hash of each of them, to notice edits
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,  -- sha256 of the token; the token itself is shown once
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    uploads INTEGER NOT NULL DEFAULT 0,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,            -- "section.name", e.g. "llm.base_url"
    value TEXT NOT NULL              -- JSON
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")  # the web app reads while a job writes
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring databases created by earlier versions up to date."""
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(variants)")}
        if "settings" not in cols:
            # The settings in effect when a comparison was created (see compare.snapshot).
            self.db.execute("ALTER TABLE variants ADD COLUMN settings TEXT")
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(experiment_results)")}
        if "conversation_ref" not in cols:
            # So that adopting a comparison's results records which messages they cover.
            self.db.execute("ALTER TABLE experiment_results ADD COLUMN conversation_ref TEXT")
            self.db.execute("ALTER TABLE experiment_results ADD COLUMN message_hashes TEXT")
        self.db.commit()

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
            "INSERT INTO processed (key, run_id, title, status, candidates, error, processed_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET run_id=excluded.run_id, status=excluded.status, "
            "candidates=excluded.candidates, error=excluded.error, processed_at=excluded.processed_at",
            (key, run_id, title, status, candidates, error[:1000], now()))
        self.db.commit()

    def done_hashes(self, ref: str) -> list[str] | None:
        """Hashes of the messages of conversation `ref` that have been extracted, in order."""
        row = self.db.execute("SELECT hashes FROM progress WHERE conversation=?", (ref,)).fetchone()
        return json.loads(row["hashes"]) if row else None

    def messages_done(self, ref: str) -> int | None:
        row = self.db.execute("SELECT messages FROM progress WHERE conversation=?", (ref,)).fetchone()
        return row["messages"] if row else None

    def set_done(self, ref: str, hashes: list[str]) -> None:
        self.db.execute("INSERT INTO progress (conversation, messages, hashes, updated_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(conversation) DO UPDATE SET messages=excluded.messages, "
                        "hashes=excluded.hashes, updated_at=excluded.updated_at",
                        (ref, len(hashes), json.dumps(hashes), now()))
        self.db.commit()

    def last_done_version(self, ref: str) -> str | None:
        """The updated_at of the newest processed version of a conversation, from its keys."""
        prefix = ref + ":"
        row = self.db.execute(
            "SELECT key FROM processed WHERE status='done' AND substr(key, 1, ?)=? ORDER BY key DESC LIMIT 1",
            (len(prefix), prefix)).fetchone()
        return row["key"][len(prefix):] if row else None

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

    def _where(self, status, tag, origin, q) -> tuple[str, list]:
        sql, args = " WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status)
        if tag:
            sql += " AND EXISTS (SELECT 1 FROM json_each(candidates.tags) WHERE value=?)"
            args.append(tag)
        if origin:
            sql += " AND origin LIKE ?"
            args.append(f"{origin}%")
        if q:
            sql += " AND (content LIKE ? OR title LIKE ?)"
            args += [f"%{q}%", f"%{q}%"]
        return sql, args

    def candidates(self, status: str | None = None, tag: str | None = None, origin: str | None = None,
                   limit: int | None = None, q: str | None = None, offset: int = 0) -> list[sqlite3.Row]:
        where, args = self._where(status, tag, origin, q)
        sql = "SELECT * FROM candidates" + where + " ORDER BY date, id"
        if limit:
            sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        return self.db.execute(sql, args).fetchall()

    def count_candidates(self, status=None, tag=None, origin=None, q=None) -> int:
        where, args = self._where(status, tag, origin, q)
        return self.db.execute("SELECT COUNT(*) FROM candidates" + where, args).fetchone()[0]

    def tag_counts(self, status: str | None = None, limit: int = 50) -> list[tuple[str, int]]:
        where, args = self._where(status, None, None, None)
        rows = self.db.execute(
            "SELECT j.value tag, COUNT(*) n FROM candidates, json_each(candidates.tags) j" + where
            + " GROUP BY j.value ORDER BY n DESC, tag LIMIT ?", args + [limit]).fetchall()
        return [(r["tag"], r["n"]) for r in rows]

    def get(self, cid: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()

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

    def mark_loaded(self, cid: int, expected_hash: str, destination_id: str) -> bool:
        """Mark loaded only if the content is still what was written."""
        n = self.db.execute(
            "UPDATE candidates SET status='loaded', note='', destination_id=?, updated_at=? "
            "WHERE id=? AND hash=? AND status='approved'", (destination_id, now(), cid, expected_hash)).rowcount
        self.db.commit()
        return n == 1

    def edit(self, cid: int, content: str | None = None, tags: list[str] | None = None,
             memory_type: str | None = None) -> None:
        row = self.db.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        if not row:
            raise KeyError(cid)
        if row["status"] == "loaded":
            raise ValueError("this candidate is already in the memory store; edit it there")
        content = content if content is not None else row["content"]
        dup = self.db.execute("SELECT id FROM candidates WHERE hash=? AND id<>?",
                              (content_hash(content), cid)).fetchone()
        if dup:
            raise ValueError(f"candidate {dup['id']} already has this content")
        self.db.execute(
            "UPDATE candidates SET content=?, hash=?, tags=?, memory_type=?, updated_at=? WHERE id=?",
            (content, content_hash(content), json.dumps(tags if tags is not None else json.loads(row["tags"])),
             memory_type or row["memory_type"], now(), cid))
        self.db.commit()

    def runs(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # ------------------------------------------------------------------ settings saved from the web UI

    def saved_settings(self) -> dict[str, object]:
        return {r["key"]: json.loads(r["value"]) for r in self.db.execute("SELECT * FROM settings")}

    def save_settings(self, values: dict[str, object]) -> None:
        for k, v in values.items():
            if v is None:
                self.db.execute("DELETE FROM settings WHERE key=?", (k,))
            else:
                self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, json.dumps(v)))
        self.db.commit()

    # ------------------------------------------------------------------ devices (upload tokens)

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_device(self, name: str) -> str:
        """Register a device and return its new upload token (stored only as a hash)."""
        name = name.strip()
        if not name or len(name) > 60:
            raise ValueError("give the device a name of up to 60 characters")
        if self.db.execute("SELECT 1 FROM devices WHERE name=? AND revoked_at IS NULL", (name,)).fetchone():
            raise ValueError(f"a device named {name!r} already exists")
        self.db.execute("DELETE FROM devices WHERE name=? AND revoked_at IS NOT NULL", (name,))
        token = "mi_" + secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO devices (name, token_hash, created_at) VALUES (?,?,?)",
                        (name, self._token_hash(token), now()))
        self.db.commit()
        return token

    def devices(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT id, name, created_at, last_seen_at, uploads, revoked_at FROM devices "
                               "ORDER BY revoked_at IS NOT NULL, name").fetchall()

    def revoke_device(self, device_id: int) -> bool:
        n = self.db.execute("UPDATE devices SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                            (now(), device_id)).rowcount
        self.db.commit()
        return n == 1

    def device_for_token(self, token: str) -> sqlite3.Row | None:
        if not token:
            return None
        return self.db.execute("SELECT * FROM devices WHERE token_hash=? AND revoked_at IS NULL",
                               (self._token_hash(token),)).fetchone()

    def device_seen(self, device_id: int, uploads: int) -> None:
        self.db.execute("UPDATE devices SET last_seen_at=?, uploads=uploads+? WHERE id=?", (now(), uploads, device_id))
        self.db.commit()

    # ------------------------------------------------------------------ small internal values

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta (key, value) VALUES (?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.db.commit()

    def counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM candidates GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}


def row_to_candidate(row: sqlite3.Row) -> Candidate:
    return Candidate(content=row["content"], memory_type=row["memory_type"], tags=json.loads(row["tags"]),
                     origin=row["origin"] or "", title=row["title"] or "", date=row["date"] or "")
