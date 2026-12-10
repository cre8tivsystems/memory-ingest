from __future__ import annotations

import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from memory_ingest.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"


class FakeLLM:
    """Stands in for LLMClient. `replies` maps a substring of the model input to the
    memories returned; inputs matching nothing get an empty list."""

    model = "fake-model"

    def __init__(self, replies: dict[str, list[dict]] | None = None, fail_on: str | None = None):
        self.replies = replies or {}
        self.fail_on = fail_on
        self.calls: list[str] = []
        self.systems: list[str] = []

    def chat(self, system: str, user: str) -> str:
        self.calls.append(user)
        self.systems.append(system)
        if self.fail_on and self.fail_on in user:
            raise RuntimeError("model fell over")
        for needle, memories in self.replies.items():
            if needle in user:
                return "<think>reasoning</think>```json\n" + json.dumps({"memories": memories}) + "\n```"
        return '{"memories": []}'


@pytest.fixture
def env(tmp_path, monkeypatch):
    imports = tmp_path / "imports"
    shutil.copytree(FIXTURES / "claude_export", imports / "claude-2026")
    shutil.copytree(FIXTURES / "chatgpt", imports / "chatgpt")
    (imports / "notes.txt").write_text("not an export")
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "MEMORY_URL", "MEMORY_API_KEY", "MCP_MEMORY_API_KEY",
                "MEMORY_INGEST_INBOX", "MEMORY_INGEST_UI_TOKEN", "MEMORY_INGEST_ALLOWED_HOSTS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MEMORY_INGEST_DB", str(tmp_path / "web.db"))
    monkeypatch.setenv("MEMORY_INGEST_IMPORT_DIR", str(imports))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def settings(tmp_path) -> Settings:
    s = Settings()
    s.db = str(tmp_path / "state.db")
    s.extraction.subject = "Alex"
    return s


class _MemoryServer(BaseHTTPRequestHandler):
    """A minimal mcp-memory-service: /api/health, /api/memories, /api/search."""

    store: list[dict] = []
    api_key = "test-key"

    def log_message(self, *args):  # keep test output quiet
        pass

    def _reply(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/health":
            return self._reply(200, {"status": "healthy"})
        self._reply(404, {"detail": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if self.headers.get("X-API-Key") != self.api_key:
            return self._reply(401, {"detail": "invalid API key"})
        if self.path == "/api/memories":
            self.store.append(body)
            return self._reply(200, {"success": True, "content_hash": f"h{len(self.store)}"})
        if self.path == "/api/search":
            q = body["query"].lower()
            for m in self.store:
                if m["content"].lower() == q:
                    hit = {"memory": {"content": m["content"]}, "similarity_score": 1.0}
                    return self._reply(200, {"results": [hit]})
            return self._reply(200, {"results": []})
        self._reply(404, {"detail": "not found"})


@pytest.fixture
def memory_server():
    _MemoryServer.store = []
    server = HTTPServer(("127.0.0.1", 0), _MemoryServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", _MemoryServer
    server.shutdown()
