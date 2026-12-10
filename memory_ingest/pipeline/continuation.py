"""When a conversation continues after it was processed, extract only the new messages.

How much was processed is known from the progress table (a message count). Databases from
before it existed, and conversations finished by adopting a comparison, only have the
conversation's earlier version in their processed keys: then every message dated no later
than that version counts as done.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from ..models import Conversation

CONTEXT_MESSAGES = 2  # earlier messages shown to the model so the new part makes sense


def parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def messages_already_done(conv: Conversation, count: int | None, last_version: str | None) -> int:
    if count is not None:
        return count
    cutoff = parse_time(last_version or "")
    if cutoff is None:
        return 0
    done = 0
    for m in conv.messages:
        t = parse_time(m.created_at)
        if t is None or (t.tzinfo is None) != (cutoff.tzinfo is None):
            break  # undated or not comparable: treat this and the rest as new
        if t > cutoff:
            break
        done += 1
    return done


def new_part(conv: Conversation, done: int) -> Conversation | None:
    """The part of `conv` still to extract, or None if nothing is new. If the conversation
    shrank (edited or branched), it is treated as new from the start."""
    if done <= 0 or done > len(conv.messages):
        return conv
    if done == len(conv.messages):
        return None
    context = conv.messages[max(0, done - CONTEXT_MESSAGES):done]
    fresh = conv.messages[done:]
    return replace(conv, messages=[*context, *fresh], context=len(context),
                   summary="",  # it describes the whole conversation, mostly the part already done
                   created_at=fresh[0].created_at or conv.created_at)
