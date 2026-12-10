"""Source adapters. Add a new format by subclassing Source and listing it here."""
from __future__ import annotations

from pathlib import Path

from .base import Source
from .chatgpt_export import ChatGPTExport
from .claude_code import ClaudeCodeSessions
from .claude_export import ClaudeExport
from .inbox import Inbox

# Order matters for auto-detection: most specific first.
SOURCES: list[type[Source]] = [ClaudeExport, ChatGPTExport, Inbox, ClaudeCodeSessions]
BY_NAME = {s.name: s for s in SOURCES}


def open_source(path: str | Path, kind: str = "auto", root: str | Path | None = None) -> Source:
    """`root`, if given, confines every file the source reads to that folder (links that
    point outside it are ignored)."""
    path = Path(path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"{path} does not exist")
    if kind != "auto":
        if kind not in BY_NAME:
            raise ValueError(f"unknown source type {kind!r}; choose from {', '.join(BY_NAME)}")
        return BY_NAME[kind](path, root)
    for cls in SOURCES:
        if cls.detect(path):
            return cls(path, root)
    raise ValueError(f"could not recognise the export format in {path}; pass --source-type")


__all__ = ["Source", "SOURCES", "BY_NAME", "open_source"]
