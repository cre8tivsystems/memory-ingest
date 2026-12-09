"""Claude Code session transcripts: ~/.claude/projects/<encoded-cwd>/<session-id>.jsonl

Each line is one event. User and assistant turns carry `message.content`, either a string
or a list of blocks. Only text is kept: tool calls and tool results are mostly file
contents and command output, which are better re-read than remembered. Subagent
transcripts (…/subagents/*.jsonl, agent-*.jsonl) are skipped.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from ..models import Conversation, Message
from .base import Source

# Text Claude Code injects into the user turn that is not something the user typed.
_NOISE_PREFIXES = ("<command-", "<local-command-", "<system-reminder>", "Caveat:", "[Request interrupted")


def _session_files(path: Path) -> list[Path]:
    if path.is_file() and path.suffix == ".jsonl":
        return [path]
    return sorted(p for p in path.rglob("*.jsonl")
                  if "subagents" not in p.parts and not p.name.startswith("agent-"))


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            parts.append(b["text"])
    return "\n".join(parts)


class ClaudeCodeSessions(Source):
    name = "claude-code"
    description = "Claude Code session transcripts (~/.claude/projects)"

    @classmethod
    def detect(cls, path: Path) -> bool:
        if path.is_file():
            files = [path] if path.suffix == ".jsonl" else []
        else:
            # Sessions sit at projects/<project>/<session>.jsonl, so look one or two levels down
            # only (a folder that merely contains an export somewhere deeper is not a match) and
            # stop after a few files (a projects folder can hold thousands).
            files = []
            for p in (*path.glob("*.jsonl"), *path.glob("*/*.jsonl")):
                if "subagents" not in p.parts and not p.name.startswith("agent-"):
                    files.append(p)
                if len(files) >= 5:
                    break
        for f in files:
            try:
                with f.open(encoding="utf-8") as fh:
                    first = fh.readline()
                if '"sessionId"' in first or '"type"' in first:
                    return True
            except OSError:
                continue
        return False

    def conversations(self) -> Iterator[Conversation]:
        for f in self.contained(_session_files(self.path)):
            messages, first_ts, last_ts, cwd, title = [], "", "", "", ""
            with f.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "summary" and ev.get("summary"):
                        title = title or ev["summary"]
                    if ev.get("type") not in ("user", "assistant") or ev.get("isSidechain") or ev.get("isMeta"):
                        continue
                    msg = ev.get("message") or {}
                    text = _block_text(msg.get("content")).strip()
                    if not text or text.startswith(_NOISE_PREFIXES):
                        continue
                    ts = ev.get("timestamp") or ""
                    first_ts = first_ts or ts
                    last_ts = ts or last_ts
                    cwd = cwd or ev.get("cwd") or ""
                    messages.append(Message("user" if ev["type"] == "user" else "assistant", text, ts))
            if not any(m.role == "user" for m in messages):
                continue
            project = Path(cwd).name if cwd else f.parent.name
            yield Conversation(
                source=self.name,
                id=f.stem,
                title=title or f"Claude Code session in {project}",
                created_at=first_ts,
                updated_at=last_ts or first_ts,
                messages=messages,
                tags=[project.lower()] if project else [],
            )
