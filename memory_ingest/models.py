"""Core data types shared by sources, the pipeline and destinations."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime

MEMORY_TYPES = ("fact", "decision", "preference", "learning", "project", "person")


@dataclass
class Message:
    role: str  # "user" or "assistant"
    text: str
    created_at: str = ""


@dataclass
class Conversation:
    """One chat or session from any source, reduced to the text that matters."""

    source: str          # adapter name, e.g. "claude-export"
    id: str              # stable id within the source
    title: str
    created_at: str      # ISO 8601
    updated_at: str      # ISO 8601; a change means the conversation should be re-processed
    messages: list[Message]
    summary: str = ""    # a summary the source already provides, if any
    tags: list[str] = field(default_factory=list)
    #: The first `context` messages were extracted before and are included only so the model
    #: understands what follows (set when a conversation continued after it was processed).
    context: int = 0

    @property
    def key(self) -> str:
        """Identifies this version of the conversation: a change means new messages."""
        return f"{self.source}:{self.id}:{self.updated_at}"

    @property
    def ref(self) -> str:
        """Identifies the conversation across versions."""
        return f"{self.source}:{self.id}"

    @property
    def date(self) -> str:
        return self.created_at[:10]


@dataclass
class Candidate:
    """A memory proposed by the pipeline, waiting for review before it is loaded."""

    content: str
    memory_type: str = "fact"
    tags: list[str] = field(default_factory=list)
    origin: str = ""     # where it came from, e.g. "claude-export:conversation:<uuid>"
    title: str = ""
    date: str = ""       # YYYY-MM-DD the underlying information is from

    @property
    def hash(self) -> str:
        return content_hash(self.content)


@dataclass
class Note:
    """Already-distilled knowledge a source provides directly (e.g. an assistant's saved
    memories). Notes become candidates without going through the LLM."""

    candidate: Candidate
    key: str             # stable id + version, used to skip notes already processed


def content_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.lower().split()).encode("utf-8")).hexdigest()[:16]


# Helpers with no dependencies, used by the pipeline, the exchange format and the server.

def parse_time(value: str) -> datetime | None:
    """An ISO 8601 time, always timezone-aware (a time without a zone is taken as UTC), so any
    two can be compared."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def message_hashes(messages) -> list[str]:
    return [hashlib.sha256(f"{m.role}\0{m.text}".encode()).hexdigest()[:16] for m in messages]
