"""Conversation -> candidate memories, via the LLM."""
from __future__ import annotations

from ..llm import LLMClient, parse_memories
from ..models import MEMORY_TYPES, Candidate, Conversation
from ..sources.base import slug
from .chunking import model_inputs
from .filters import contains_secret


def extract_candidates(conv: Conversation, llm: LLMClient, system_prompt: str, *,
                       chunk_chars: int = 48_000, overlap_chars: int = 4_000,
                       date_prefix: bool = True) -> list[Candidate]:
    raw: list[dict] = []
    for text in model_inputs(conv, chunk_chars, overlap_chars):
        raw.extend(parse_memories(llm.chat(system_prompt, text)))
    return clean_candidates(raw, conv, date_prefix=date_prefix)


def clean_candidates(raw: list[dict], conv: Conversation, *, date_prefix: bool = True) -> list[Candidate]:
    out, seen = [], set()
    for m in raw:
        content = str(m.get("content") or "").strip()
        if len(content) < 12 or contains_secret(content):
            continue
        if date_prefix and conv.date:
            content = f"[{conv.date}] {content}"
        mtype = m.get("type") if m.get("type") in MEMORY_TYPES else "fact"
        tags = [slug(t) for t in (m.get("tags") or []) if isinstance(t, str) and slug(t)][:4]
        cand = Candidate(
            content=content,
            memory_type=mtype,
            tags=sorted(set(tags + conv.tags + [conv.source])),
            origin=f"{conv.source}:conversation:{conv.id}",
            title=conv.title,
            date=conv.date,
        )
        if cand.hash not in seen:
            seen.add(cand.hash)
            out.append(cand)
    return out
