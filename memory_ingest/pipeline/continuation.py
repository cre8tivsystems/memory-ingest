"""When a conversation continues after it was processed, extract only the new messages.

What was processed is known from the progress table: a short hash of each message. A
continued conversation is done up to the first message that differs, so an edited message
or a switched branch is extracted again from that point. Databases from before the table
existed only have the conversation's earlier version in their processed keys: then every
message dated no later than that version counts as done.
"""
from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime

from ..models import Conversation

CONTEXT_MESSAGES = 2  # earlier messages shown to the model so the new part makes sense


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


def messages_already_done(conv: Conversation, hashes: list[str] | None, last_version: str | None) -> int:
    """How many leading messages of `conv` were already extracted."""
    if hashes is not None:
        done = 0
        for old, new in zip(hashes, message_hashes(conv.messages), strict=False):
            if old != new:
                break  # edited or another branch from here on
            done += 1
        return done
    cutoff = parse_time(last_version or "")
    if cutoff is None:
        return 0
    done = 0
    for m in conv.messages:
        t = parse_time(m.created_at)
        if t is None:
            break  # undated: treat this and the rest as new
        if t > cutoff:
            break
        done += 1
    return done


def new_part(conv: Conversation, done: int) -> Conversation | None:
    """The part of `conv` still to extract, or None if nothing is new."""
    if done <= 0 or done > len(conv.messages):
        return conv
    if done == len(conv.messages):
        return None
    context = conv.messages[max(0, done - CONTEXT_MESSAGES):done]
    fresh = conv.messages[done:]
    return replace(conv, messages=[*context, *fresh], context=len(context),
                   summary="",  # it describes the whole conversation, mostly the part already done
                   created_at=fresh[0].created_at or conv.created_at)
