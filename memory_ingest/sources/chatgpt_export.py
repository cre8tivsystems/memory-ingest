"""ChatGPT data export (Settings > Data controls > Export data), unzipped.

conversations.json is a list of conversations. Each holds a `mapping` of message nodes
that form a tree (edits and regenerations create branches). Only the branch the user
ended on is kept: walk from `current_node` up through `parent` links.
"""
from __future__ import annotations

import glob
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from ..models import Conversation, Message
from .base import Source


def _iso(ts) -> str:
    if ts in (None, ""):
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def _files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    # Newer exports may split conversations across numbered files.
    found = sorted(Path(p) for p in glob.glob(str(path / "conversations*.json")))
    return found


def _looks_like_chatgpt(f: Path) -> bool:
    try:
        with f.open(encoding="utf-8") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    return '"mapping"' in head and ('"current_node"' in head or '"create_time"' in head)


def _text(message: dict) -> str:
    content = message.get("content") or {}
    if content.get("content_type") not in (None, "text", "multimodal_text"):
        return ""  # code execution output, browsing results, system context, etc.
    parts = []
    for p in content.get("parts") or []:
        if isinstance(p, str):
            parts.append(p)
        elif isinstance(p, dict) and isinstance(p.get("text"), str):
            parts.append(p["text"])
    return "\n".join(parts)


class ChatGPTExport(Source):
    name = "chatgpt-export"
    description = "ChatGPT data export (conversations.json)"

    @classmethod
    def detect(cls, path: Path) -> bool:
        return any(_looks_like_chatgpt(f) for f in _files(path))

    def conversations(self) -> Iterator[Conversation]:
        for f in self.contained(_files(self.path)):
            if not _looks_like_chatgpt(f):
                continue
            for c in json.loads(f.read_text(encoding="utf-8")):
                messages = self._branch(c)
                if not messages:
                    continue
                cid = c.get("conversation_id") or c.get("id") or ""
                yield Conversation(
                    source=self.name,
                    id=cid,
                    title=c.get("title") or "",
                    created_at=_iso(c.get("create_time")),
                    updated_at=_iso(c.get("update_time")) or _iso(c.get("create_time")),
                    messages=messages,
                )

    @staticmethod
    def _branch(c: dict) -> list[Message]:
        mapping = c.get("mapping") or {}
        node_id = c.get("current_node")
        if node_id not in mapping:
            # No pointer to the final node: follow the last child from the root.
            roots = [k for k, v in mapping.items() if not v.get("parent")]
            node_id = roots[0] if roots else None
            while node_id and mapping[node_id].get("children"):
                node_id = mapping[node_id]["children"][-1]
        chain, seen = [], set()
        while node_id and node_id in mapping and node_id not in seen:
            seen.add(node_id)
            chain.append(mapping[node_id])
            node_id = mapping[node_id].get("parent")
        out = []
        for node in reversed(chain):
            msg = node.get("message") or {}
            role = (msg.get("author") or {}).get("role")
            if role not in ("user", "assistant"):
                continue  # system, tool
            if (msg.get("metadata") or {}).get("is_visually_hidden_from_conversation"):
                continue
            text = _text(msg).strip()
            if text:
                out.append(Message(role, text, _iso(msg.get("create_time"))))
        return out
