"""The format conversations travel in between the agent on a computer and the server.

Only what extraction uses is sent: text of user and assistant messages, timestamps and a
few labels. Tool calls, tool output and file contents never leave the computer.
"""
from __future__ import annotations

import re
from typing import Any

from .models import Conversation, Message
from .pipeline.continuation import parse_time

FORMAT = "memory-ingest/conversation-v1"
MAX_MESSAGES = 20_000
MAX_TEXT = 200_000          # characters per message
MAX_TOTAL = 20_000_000      # characters per conversation
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")


def to_wire(conv: Conversation, project: str = "") -> dict[str, Any]:
    return {
        "format": FORMAT,
        "source": conv.source,
        "id": conv.id,
        "title": conv.title,
        "created_at": conv.created_at,
        "updated_at": conv.updated_at,
        "summary": conv.summary,
        "tags": list(conv.tags),
        "project": project,
        "messages": [{"role": m.role, "text": m.text, "created_at": m.created_at} for m in conv.messages],
    }


def _str(d: dict, key: str, limit: int = 500, required: bool = False) -> str:
    v = d.get(key, "")
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise ValueError(f"{key} must be text")
    if required and not v.strip():
        raise ValueError(f"{key} is required")
    if len(v) > limit:
        raise ValueError(f"{key} is too long")
    return v


def _time(d: dict, key: str) -> str:
    """An ISO 8601 time or empty. One without a timezone is taken as UTC (see parse_time)."""
    v = _str(d, key, 40)
    if v and parse_time(v) is None:
        raise ValueError(f"{key} is not an ISO 8601 time")
    return v


def from_wire(d: Any, device: str = "") -> Conversation:
    """Validate and convert. Raises ValueError with a short reason on anything malformed."""
    if not isinstance(d, dict) or d.get("format") != FORMAT:
        raise ValueError(f"not a {FORMAT} object")
    source = _str(d, "source", 60, required=True)
    cid = _str(d, "id", 200, required=True)
    if not _ID.match(cid) or not re.match(r"^[a-z0-9][a-z0-9-]*$", source):
        raise ValueError("id or source contains characters that are not allowed")
    msgs = d.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise ValueError("messages must be a non-empty list")
    if len(msgs) > MAX_MESSAGES:
        raise ValueError("too many messages")
    messages, total = [], 0
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            raise ValueError("each message needs role user or assistant")
        text = _str(m, "text", MAX_TEXT)
        total += len(text)
        if text.strip():
            messages.append(Message(m["role"], text, _time(m, "created_at")))
    if total > MAX_TOTAL:
        raise ValueError("conversation is too large")
    if not messages:
        raise ValueError("no message has text")
    tags = d.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) and len(t) <= 60 for t in tags):
        raise ValueError("tags must be a list of short strings")
    project = _str(d, "project", 120)
    extra = [t for t in (project.lower(), f"device-{device}" if device else "") if t]
    return Conversation(
        source=source, id=cid, title=_str(d, "title", 500),
        created_at=_time(d, "created_at"), updated_at=_time(d, "updated_at") or _time(d, "created_at"),
        messages=messages, summary=_str(d, "summary", 20_000),
        tags=sorted({t.lower() for t in [*tags[:10], *extra] if t}),
    )
