"""Turn a Conversation into one or more model inputs that fit a context budget."""
from __future__ import annotations

from ..models import Conversation


def transcript(conv: Conversation, user_label: str = "User") -> str:
    return "\n\n".join(
        f"[{user_label if m.role == 'user' else 'Assistant'}] {m.text}" for m in conv.messages
    )


def model_inputs(conv: Conversation, chunk_chars: int = 48_000, overlap_chars: int = 4_000,
                 user_label: str = "User") -> list[str]:
    """Split long conversations into overlapping chunks rather than dropping the middle.
    Every chunk repeats the title, date and any source summary for context."""
    if overlap_chars >= chunk_chars:
        raise ValueError("overlap_chars must be smaller than chunk_chars")
    text = transcript(conv, user_label)
    step = chunk_chars - overlap_chars
    chunks = [text[i:i + chunk_chars] for i in range(0, max(len(text), 1), step)]
    if len(chunks) > 1 and len(chunks[-1]) <= overlap_chars:
        chunks.pop()  # wholly contained in the previous chunk's overlap

    header = [f"Title: {conv.title or '(untitled)'}", f"Date: {conv.date or 'unknown'}",
              f"Source: {conv.source}"]
    if conv.summary:
        header.append("Summary written at the time:\n" + conv.summary)
    head = "\n".join(header)
    if len(chunks) == 1:
        return [f"{head}\n\nTranscript:\n{chunks[0]}"]
    return [f"{head}\n\nTranscript, part {n} of {len(chunks)} (extract only from this part):\n{c}"
            for n, c in enumerate(chunks, 1)]
