"""Conversations sent by `memory-ingest push` from other computers, as stored by the server:
<inbox>/<device folder>/<source>/<file>.json, one conversation per file in the exchange
format, with the name of the device that sent it in "device"."""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from ..exchange import FORMAT, from_wire
from ..models import Conversation
from .base import Source


def _files(path: Path) -> list[Path]:
    if path.is_file():
        return [path] if path.suffix == ".json" else []
    return sorted(path.glob("*/*/*.json"))


class Inbox(Source):
    name = "inbox"
    description = "Sessions sent by your devices (memory-ingest push)"

    @classmethod
    def detect(cls, path: Path) -> bool:
        for f in _files(path)[:3]:
            try:
                with f.open(encoding="utf-8") as fh:
                    if FORMAT in fh.read(300):
                        return True
            except OSError:
                continue
        return False

    def conversations(self) -> Iterator[Conversation]:
        for f in self.contained(_files(self.path)):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                device = d.get("device") if isinstance(d, dict) and isinstance(d.get("device"), str) else ""
                yield from_wire(d, device=device or f.parent.parent.name)
            except (OSError, ValueError):
                continue  # a damaged file must not stop the run; it was validated on arrival
