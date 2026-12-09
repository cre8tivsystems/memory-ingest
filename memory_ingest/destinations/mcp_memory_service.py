"""mcp-memory-service (https://github.com/doobidoo/mcp-memory-service) over its REST API."""
from __future__ import annotations

from ..http import HTTPError, request_json
from ..models import Candidate
from .base import Destination, Similar


class McpMemoryService(Destination):
    name = "mcp-memory-service"
    description = "doobidoo/mcp-memory-service REST API"

    def __init__(self, url: str = "http://localhost:8000", api_key: str = "", timeout: int = 60):
        self.url = url.rstrip("/")
        self.headers = {"X-API-Key": api_key} if api_key else {}
        self.timeout = timeout

    def check(self) -> str:
        health = request_json("GET", f"{self.url}/api/health", timeout=15)
        # /api/health is unauthenticated; an authenticated call proves the key works.
        try:
            request_json("POST", f"{self.url}/api/search", {"query": "memory-ingest connection test",
                                                            "n_results": 1}, self.headers, 30)
        except HTTPError as e:
            if e.status in (401, 403):
                raise PermissionError("the memory service rejected the API key") from None
            raise
        return f"{self.url} reachable ({health.get('status', 'ok')}), API key accepted"

    def store(self, candidate: Candidate, extra_tags: list[str]) -> str:
        body = {
            "content": candidate.content,
            "tags": sorted(set(candidate.tags + extra_tags)),
            "memory_type": candidate.memory_type,
            "metadata": {k: v for k, v in {"origin": candidate.origin, "title": candidate.title,
                                           "date": candidate.date, "ingested_by": "memory-ingest"}.items() if v},
        }
        try:
            res = request_json("POST", f"{self.url}/api/memories", body, self.headers, self.timeout)
        except HTTPError as e:
            if e.status in (401, 403):
                raise PermissionError("the memory service rejected the API key") from None
            raise
        if res.get("success") is False and "duplicate" not in str(res.get("message", "")).lower():
            raise RuntimeError(res.get("message") or "the memory service refused the memory")
        return str(res.get("content_hash") or (res.get("memory") or {}).get("content_hash") or "")

    def find_similar(self, content: str) -> Similar | None:
        try:
            res = request_json("POST", f"{self.url}/api/search", {"query": content, "n_results": 1},
                               self.headers, self.timeout)
        except HTTPError as e:
            if e.status in (401, 403):
                raise PermissionError("the memory service rejected the API key") from None
            raise
        results = res.get("results") or []
        if not results:
            return None
        top = results[0]
        memory = top.get("memory")
        text = memory.get("content", "") if isinstance(memory, dict) else str(memory or "")
        score = top.get("similarity_score", top.get("relevance_score", 0)) or 0
        return Similar(score=float(score), content=text)
