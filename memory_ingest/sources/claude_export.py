"""Claude.ai data export (Settings > Privacy > Export data), unzipped.

Layout used:
  conversations-000/conversations.json   list of conversations with chat_messages
  memories-000/memories/<account>.json   Claude's saved memory (optional)
  projects-000/projects/<uuid>.json      project names, used to label project memories
  claude_code_cloud-000/claude_code_cloud/   Claude Code in the cloud (optional):
      channels/messages.json               channel posts: one conversation per channel per day
                                           in which you wrote or answered something
      channel_session_transcripts.json     session transcripts: their text, when they have any
      channel_memory_files.json            the channel's memory, imported like saved memory
"""
from __future__ import annotations

import glob
import json
import re
from collections.abc import Iterator
from pathlib import Path

from ..models import Candidate, Conversation, Message, Note
from ..pipeline.filters import contains_secret
from .base import Source, slug

# Text in cloud session transcripts that the system added, not something you wrote.
_CLOUD_NOISE = ("Base directory for this skill", "<system-reminder>", "<command-", "Caveat:")

# File names inside Claude's memory that describe the file, not the subject.
GENERIC_FILE_NAMES = {"index", "overview", "learnings", "current-state", "ways-of-working"}


def _find(root: Path, pattern: str) -> list[Path]:
    return sorted(Path(p) for p in glob.glob(str(root / pattern)))


class ClaudeExport(Source):
    name = "claude-export"
    description = "Claude.ai data export (conversations and saved memory)"

    @classmethod
    def detect(cls, path: Path) -> bool:
        return bool(_find(path, "conversations-*/conversations.json"))

    # ------------------------------------------------------------------ conversations

    def conversations(self) -> Iterator[Conversation]:
        for f in self.contained(_find(self.path, "conversations-*/conversations.json")):
            for c in json.loads(f.read_text(encoding="utf-8")):
                messages = []
                for m in c.get("chat_messages") or []:
                    text = _message_text(m).strip()
                    if text:
                        role = "user" if m.get("sender") == "human" else "assistant"
                        messages.append(Message(role, text, m.get("created_at") or ""))
                if not messages:
                    continue
                yield Conversation(
                    source=self.name,
                    id=c["uuid"],
                    title=c.get("name") or "",
                    created_at=c.get("created_at") or "",
                    updated_at=c.get("updated_at") or c.get("created_at") or "",
                    messages=messages,
                    summary=(c.get("summary") or "").strip(),
                )
        yield from self._cloud_channel_days()
        yield from self._cloud_sessions()

    # ------------------------------------------------------------------ Claude Code in the cloud

    def _cloud(self, name: str) -> list:
        out = []
        for f in self.contained(_find(self.path, f"claude_code_cloud-*/claude_code_cloud/{name}")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            rows = data.get("claude_code_cloud") if isinstance(data, dict) else data
            out.extend(r for r in rows or [] if isinstance(r, dict))
        return out

    def _channel_names(self) -> dict[str, str]:
        return {c.get("channel_id"): ((c.get("content") or {}).get("name") or "channel")
                for c in self._cloud("channels/channels.json")}

    def _cloud_channel_days(self) -> Iterator[Conversation]:
        """Channel posts, one conversation per channel per day. Days with only the agent's own
        posts (scheduled briefs, status notices) are left out: nothing in them came from you."""
        names = self._channel_names()
        days: dict[tuple[str, str], list[Message]] = {}
        for m in sorted(self._cloud("channels/messages.json"), key=lambda m: m.get("created_at") or ""):
            ts = m.get("created_at") or ""
            notice = m.get("notice") if isinstance(m.get("notice"), dict) else {}
            if m.get("author_account_uuid") and m.get("text"):
                msg = Message("user", m["text"].strip(), ts)
            elif notice.get("answers"):
                # The agent asked with choices; these are the ones you picked.
                msg = Message("user", "My answer: " + "; ".join(str(a) for a in notice["answers"]), ts)
            elif m.get("text") and not m.get("author_account_uuid"):
                msg = Message("assistant", m["text"].strip(), ts)
            else:
                continue  # notices without answers: status lines, not conversation
            if msg.text:
                days.setdefault((m.get("channel_id") or "", ts[:10]), []).append(msg)
        for (channel, day), msgs in sorted(days.items(), key=lambda kv: kv[0][1]):
            if not any(m.role == "user" for m in msgs):
                continue
            name = names.get(channel, "channel")
            yield Conversation(
                source="claude-code-cloud", id=f"channel-{channel}-{day}",
                title=f"Claude Code channel #{name}, {day}",
                created_at=msgs[0].created_at, updated_at=msgs[-1].created_at, messages=msgs,
                tags=[slug(name)] if name else [],
            )

    def _cloud_sessions(self) -> Iterator[Conversation]:
        """Cloud session transcripts. Tool calls and results are skipped, as for local sessions."""
        sessions: dict[str, list[Message]] = {}
        for e in sorted(self._cloud("channel_session_transcripts.json"),
                        key=lambda e: (e.get("created_at") or "", e.get("part") or 0)):
            role = e.get("role")
            if role not in ("user", "assistant"):
                continue
            text = "\n".join(b.get("text", "") for b in e.get("content") or []
                             if isinstance(b, dict) and b.get("type") == "text")
            if not text.strip() or text.lstrip().startswith(_CLOUD_NOISE):
                continue  # parts are joined as they are, so a space at a split survives
            msgs = sessions.setdefault(e.get("session_id") or "", [])
            if (e.get("part") or 1) > 1 and msgs and msgs[-1].role == role:
                msgs[-1] = Message(role, msgs[-1].text + text, msgs[-1].created_at)  # a long item split in parts
            else:
                msgs.append(Message(role, text, e.get("created_at") or ""))
        for sid, msgs in sessions.items():
            msgs = [Message(m.role, m.text.strip(), m.created_at) for m in msgs]
            if sid and any(m.role == "user" for m in msgs):
                yield Conversation(
                    source="claude-code-cloud", id=f"session-{sid}", title="Claude Code cloud session",
                    created_at=msgs[0].created_at, updated_at=msgs[-1].created_at, messages=msgs,
                )

    # ------------------------------------------------------------------ saved memory

    def notes(self) -> Iterator[Note]:
        for note in self._all_notes():
            text = note.candidate.content
            if len(text) >= 12 and not contains_secret(text):
                yield note

    def _all_notes(self) -> Iterator[Note]:
        yield from self._cloud_memory_notes()
        files = self.contained(_find(self.path, "memories-*/memories/*.json"))
        if not files:
            return
        data = json.loads(files[0].read_text(encoding="utf-8"))
        projects = self._project_names()

        for mf in data.get("memory_files") or []:
            yield from self._memory_file_notes(mf, projects)

        for i, (heading, piece) in enumerate(_section_pieces(data.get("conversations_memory") or "")):
            yield self._note(f"{heading}: {piece}", ["claude-memory", slug(heading)], "fact",
                             "conversations-memory", "", f"summary:{i}")

        for puuid, text in (data.get("project_memories") or {}).items():
            pname = projects.get(puuid, "project")
            for i, (heading, piece) in enumerate(_section_pieces(text or "")):
                yield self._note(f"{pname} — {heading}: {piece}", ["claude-memory", slug(pname)],
                                 "project", f"project-memory:{puuid}", "", f"project:{puuid}:{i}")

    def _cloud_memory_notes(self) -> Iterator[Note]:
        """A cloud channel's memory: Markdown with ## headings over bullet lists. Each bullet
        becomes a note, prefixed with its heading so it stands alone."""
        for mf in self._cloud("channel_memory_files.json"):
            channel, path = mf.get("channel") or "channel", mf.get("path") or "/MEMORY.md"
            date = (mf.get("updated_at") or "")[:10]
            heading = ""
            for i, line in enumerate(_frontmatter(mf.get("content") or "")[1].splitlines()):
                h = re.match(r"^\s*#{2,6}\s+(.+?)\s*#*\s*$", line)
                if h:
                    heading = h.group(1).strip()
                    continue
                if not re.match(r"^\s*[-*]\s+", line):
                    continue
                fact = _clean_line(line)
                if fact:
                    content = f"{heading}: {fact}" if heading else fact
                    tags = ["claude-code-cloud", slug(channel)] + ([slug(heading)] if heading else [])
                    yield self._note(content, tags, "fact", f"channel-memory:{channel}{path}", date,
                                     f"channel:{channel}:{path}:{i}")

    def _memory_file_notes(self, mf: dict, projects: dict[str, str]) -> Iterator[Note]:
        path = mf.get("path", "")
        meta, body = _frontmatter(mf.get("content", ""))
        parts = [p for p in re.sub(r"\.md$", "", path).strip("/").split("/") if p]
        tags, mtype = ["claude-memory"], "fact"
        if len(parts) > 1 and parts[0] == "projects":
            tags.append(slug(projects.get(parts[1], "project")))
            parts = parts[2:]
        if parts:
            mtype = {"people": "person", "areas": "project", "preferences": "preference"}.get(parts[0], "fact")
            if slug(parts[-1]) not in GENERIC_FILE_NAMES:
                tags.append(slug(parts[-1]))
        context = meta.get("description", "")
        date = (mf.get("updated_at") or "")[:10]
        for i, line in enumerate(body.splitlines()):
            if not re.match(r"^\s*[-*]\s+", line):
                continue
            fact = _clean_line(line)
            if fact:
                content = f"{fact} (Context: {context})" if context else fact
                yield self._note(content, tags, mtype, f"memory-file:{path}", date, f"file:{path}:{i}")

    def _note(self, content: str, tags: list[str], mtype: str, origin: str, date: str, key: str) -> Note:
        cand = Candidate(content=content.strip(), memory_type=mtype, tags=sorted(set(tags)),
                         origin=f"{self.name}:{origin}", date=date)
        return Note(candidate=cand, key=f"{self.name}:note:{key}:{cand.hash}")

    def _project_names(self) -> dict[str, str]:
        names = {}
        for f in self.contained(_find(self.path, "projects-*/projects/*.json")):
            try:
                p = json.loads(f.read_text(encoding="utf-8"))
                names[p["uuid"]] = p.get("name") or "project"
            except (json.JSONDecodeError, KeyError):
                continue
        return names


def _message_text(m: dict) -> str:
    if m.get("text"):
        return m["text"]
    return "\n".join(b.get("text", "") for b in m.get("content") or [] if b.get("type") == "text")


def _frontmatter(text: str) -> tuple[dict, str]:
    meta: dict = {}
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            for line in text[3:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            text = text[end + 4:]
    return meta, text


def _clean_line(line: str) -> str:
    line = re.sub(r"^\s*[-*]\s+", "", line)
    line = re.sub(r"^\[(stated|observed|inferred)\]\s*", "", line)
    line = re.sub(r"\s*\[s:[^\]]*\]\s*$", "", line)
    line = re.sub(r"\s*\(for=[^)]*\)\s*$", "", line)
    line = re.sub(r"\[\[([^\]]+)\]\]", r"\1", line)
    return line.strip()


def _section_pieces(text: str) -> Iterator[tuple[str, str]]:
    """Split '**Heading**' sections; a bulleted section yields one piece per bullet."""
    for block in re.split(r"\n(?=\*\*[^*]+\*\*)", text):
        m = re.match(r"\*\*([^*]+)\*\*\s*(.*)", block.strip(), re.S)
        if not m or not m.group(2).strip():
            continue
        heading, body = m.group(1).strip().rstrip(":").strip(), m.group(2).strip()
        bullets = [b.strip() for b in re.split(r"\n(?=- )", "\n" + body) if b.strip()]
        if len(bullets) > 1 and all(b.startswith("- ") for b in bullets):
            for b in bullets:
                yield heading, b[2:].strip()
        else:
            yield heading, body
