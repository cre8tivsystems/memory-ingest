"""Destination adapters. Add a memory store by subclassing Destination and listing it here."""
from __future__ import annotations

from .base import Destination, Similar
from .mcp_memory_service import McpMemoryService

DESTINATIONS: dict[str, type[Destination]] = {McpMemoryService.name: McpMemoryService}


def open_destination(kind: str, url: str, api_key: str = "") -> Destination:
    if kind not in DESTINATIONS:
        raise ValueError(f"unknown destination {kind!r}; choose from {', '.join(DESTINATIONS)}")
    return DESTINATIONS[kind](url=url, api_key=api_key)


__all__ = ["Destination", "Similar", "DESTINATIONS", "open_destination"]
