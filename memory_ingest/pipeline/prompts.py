"""The extraction prompt. Override it with `extraction.prompt_file` in the config; the
placeholders {subject} and {max_memories} are filled in either way."""
from __future__ import annotations

from pathlib import Path

DEFAULT_PROMPT = """You are building a long-term memory store for {subject} from one of their past conversations with an AI assistant.

Extract only DURABLE knowledge that would help an AI assistant help {subject} in a future, unrelated conversation:
- facts about {subject}: their work, businesses, projects, tools, infrastructure and the people in their life
- decisions they made and why
- their stated preferences (how they like things done, tools they chose or rejected)
- non-obvious technical discoveries, fixes and gotchas that cost effort to learn

Rules:
- Each memory is ONE self-contained statement of 1-3 sentences that makes sense with no other context. Name the subject ("{subject}", the project name, the product), never "the user" or "this project".
- Record what {subject} said, decided or adopted. Do not record the assistant's suggestions unless {subject} accepted them.
- Skip small talk, one-off questions with no lasting relevance, general knowledge anyone could look up, and anything transient.
- Never include passwords, API keys, tokens, account numbers or other credentials.
- Prefer fewer, high-value memories. Zero is a valid answer for a trivial conversation. At most {max_memories}.
- tags: 1-4 short lowercase tags naming the project or topic.

Reply with JSON only, no prose:
{{"memories": [{{"content": "...", "type": "fact|decision|preference|learning|project|person", "tags": ["..."]}}]}}
"""


def build_prompt(subject: str = "", max_memories: int = 12, prompt_file: str | None = None) -> str:
    template = Path(prompt_file).read_text(encoding="utf-8") if prompt_file else DEFAULT_PROMPT
    return template.format(subject=subject.strip() or "the user", max_memories=max_memories)
