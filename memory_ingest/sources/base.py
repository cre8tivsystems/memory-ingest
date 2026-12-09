"""Source adapters turn an export on disk into Conversations and Notes."""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from pathlib import Path

from ..models import Conversation, Note


class Source(ABC):
    #: Short identifier used in config, tags and candidate origins.
    name: str = ""
    #: One line shown in the CLI and web UI.
    description: str = ""

    def __init__(self, path: str | Path, root: str | Path | None = None):
        self.path = Path(path)
        #: When set, only files whose real location is inside `root` are read, so a link
        #: inside an allowed folder cannot pull in files from elsewhere.
        self.root = Path(root).resolve() if root else None

    def contained(self, files: list[Path]) -> list[Path]:
        if self.root is None:
            return files
        out = []
        for f in files:
            real = f.resolve()
            if real == self.root or self.root in real.parents:
                out.append(f)
        return out

    @classmethod
    @abstractmethod
    def detect(cls, path: Path) -> bool:
        """True if `path` looks like this source's format."""

    @abstractmethod
    def conversations(self) -> Iterator[Conversation]:
        """Conversations to send through LLM extraction."""

    def notes(self) -> Iterator[Note]:
        """Already-distilled knowledge that skips the LLM. Most sources have none."""
        return iter(())


def slug(s: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:limit]
