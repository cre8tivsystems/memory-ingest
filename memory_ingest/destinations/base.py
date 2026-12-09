"""Destination adapters write approved candidates into a memory store."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..models import Candidate


@dataclass
class Similar:
    score: float      # 0..1, higher is more similar
    content: str


class Destination(ABC):
    name: str = ""
    description: str = ""

    @abstractmethod
    def check(self) -> str:
        """Verify the store is reachable and the credentials work. Return a short status
        line; raise on failure."""

    @abstractmethod
    def store(self, candidate: Candidate, extra_tags: list[str]) -> str:
        """Write one memory. Return the store's id for it."""

    def find_similar(self, content: str) -> Similar | None:
        """The closest existing memory, if the store can search. Used to skip
        near-duplicates. Stores that cannot search return None."""
        return None
