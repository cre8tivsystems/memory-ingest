import json

import pytest

from memory_ingest.cli import main
from memory_ingest.destinations import open_destination
from memory_ingest.jobs import run_extract, run_load
from memory_ingest.sources import open_source
from memory_ingest.store import Store

from .conftest import FIXTURES, FakeLLM

NAS = [{"content": "Alex bought a QNAP TS-464 for home backups.", "type": "decision", "tags": ["home-lab"]}]


def test_extract_is_resumable_and_retries_failures(settings):
    settings.extraction.chunk_chars, settings.extraction.overlap_chars = 10_000, 1_000
    store = Store(settings.db)
    source = open_source(FIXTURES / "claude_export")

    llm = FakeLLM({"Choosing a NAS": NAS}, fail_on="Long planning chat")
    stats = run_extract(settings, source, store, llm=llm)
    assert stats.notes > 0
    assert stats.conversations_total == 2
    assert stats.conversations_done == 1 and stats.conversations_failed == 1
    assert len(store.errors()) == 1
    pending = [r["content"] for r in store.candidates("pending")]
    assert "[2025-03-01] Alex bought a QNAP TS-464 for home backups." in pending

    # Second run: notes and the finished conversation are skipped; the failure is retried.
    llm2 = FakeLLM()
    stats2 = run_extract(settings, source, store, llm=llm2)
    assert stats2.notes == 0 and stats2.conversations_done == 1
    assert all("Long planning chat" in c for c in llm2.calls)
    assert len(llm2.calls) > 1  # the long chat was chunked
    assert store.errors() == []
    store.close()


def test_limit_and_auto_approve(settings):
    store = Store(settings.db)
    stats = run_extract(settings, open_source(FIXTURES / "claude_export"), store,
                        llm=FakeLLM({"Choosing a NAS": NAS}), limit=1, include_notes=False, auto_approve=True)
    assert stats.conversations_done == 1
    assert store.counts() == {"approved": 1}
    store.close()


def test_load_sends_approved_only_skips_duplicates_and_is_idempotent(settings, memory_server):
    url, server = memory_server
    settings.destination.url, settings.destination.api_key = url, "test-key"
    store = Store(settings.db)
    run_extract(settings, open_source(FIXTURES / "claude_export"), store, llm=FakeLLM({"Choosing a NAS": NAS}))
    ids = [r["id"] for r in store.candidates("pending")]
    store.set_status(ids[:3], "approved")
    store.set_status(ids[3:4], "rejected")
    dest = open_destination(settings.destination.type, url, "test-key")

    dry = run_load(settings, store, dest, dry_run=True)
    assert dry.would_load == 3 and server.store == []

    # One approved memory is already in the store: it should be marked duplicate.
    first = store.candidates("approved")[0]
    server.store.append({"content": first["content"]})
    stats = run_load(settings, store, dest, extra_tags=["import-2026"])
    assert stats.loaded == 2 and stats.duplicates == 1 and stats.failed == 0
    sent = server.store[1:]
    assert all({"memory-ingest", "import-2026"} <= set(m["tags"]) for m in sent)
    assert all(m["metadata"]["ingested_by"] == "memory-ingest" for m in sent)
    assert store.counts() == {"loaded": 2, "duplicate": 1, "rejected": 1, "pending": len(ids) - 4}

    again = run_load(settings, store, dest)
    assert again.loaded == 0 and len(server.store) == 3
    store.close()


def test_wrong_api_key_stops_the_load(settings, memory_server):
    url, _ = memory_server
    store = Store(settings.db)
    run_extract(settings, open_source(FIXTURES / "claude_export"), store, include_conversations=False)
    store.set_status([r["id"] for r in store.candidates("pending")], "approved")
    with pytest.raises(PermissionError):
        run_load(settings, store, open_destination("mcp-memory-service", url, "wrong"))
    assert "loaded" not in store.counts() and "failed" not in store.counts()
    store.close()


def test_destination_check(memory_server):
    url, _ = memory_server
    assert "API key accepted" in open_destination("mcp-memory-service", url, "test-key").check()
    with pytest.raises(PermissionError):
        open_destination("mcp-memory-service", url, "nope").check()


def test_edit_rehashes_and_refuses_duplicates(settings):
    store = Store(settings.db)
    run_extract(settings, open_source(FIXTURES / "claude_export"), store, include_conversations=False)
    a, b = store.candidates("pending")[:2]
    store.edit(a["id"], content="Alex edited this memory.", tags=["x"])
    row = store.candidates(tag="x")[0]
    assert row["content"] == "Alex edited this memory." and row["hash"] != a["hash"]
    with pytest.raises(ValueError):
        store.edit(b["id"], content="Alex edited this memory.")
    store.close()


def test_cli_end_to_end_without_llm(tmp_path, memory_server, capsys, monkeypatch):
    url, server = memory_server
    db = str(tmp_path / "cli.db")
    monkeypatch.setenv("MEMORY_URL", url)
    monkeypatch.setenv("MEMORY_API_KEY", "test-key")
    monkeypatch.chdir(tmp_path)

    assert main(["--db", db, "extract", str(FIXTURES / "claude_export"), "--notes-only"]) == 0
    assert main(["--db", db, "approve", "--tag", "home-lab"]) == 0
    out = tmp_path / "review.jsonl"
    assert main(["--db", db, "export", str(out), "--status", "approved"]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows and all("home-lab" in r["tags"] for r in rows)
    assert main(["--db", db, "load"]) == 0
    assert len(server.store) == len(rows)
    assert main(["--db", db, "list", "--status", "loaded"]) == 0
    assert "loaded: %d" % len(rows) in capsys.readouterr().out


def test_load_rereads_rows_and_keeps_mid_load_edits(settings, memory_server):
    """A candidate rejected or edited after the load started is not written from a stale copy."""
    url, server = memory_server
    store = Store(settings.db)
    run_extract(settings, open_source(FIXTURES / "claude_export"), store, include_conversations=False)
    a, b, c = [r["id"] for r in store.candidates("pending")[:3]]
    store.set_status([a, b, c], "approved")
    inner = open_destination("mcp-memory-service", url, "test-key")
    other = Store(settings.db)  # a second connection, like the web app's

    class Meddler:
        def check(self):
            return "ok"

        def find_similar(self, content):
            return None

        def store(self, cand, tags):
            if cand.content == store.get(a)["content"]:
                other.set_status([b], "rejected")                # rejected before its turn
                other.edit(a, content="Edited while it was being written.")  # edited mid-write
            return inner.store(cand, tags)

    stats = run_load(settings, store, Meddler())
    assert stats.loaded == 2  # a (old text) and c; b skipped
    assert store.get(b)["status"] == "rejected"
    assert store.get(c)["status"] == "loaded"
    assert store.get(a)["status"] == "approved"  # stays approved so the edit goes next time
    run_load(settings, store, inner)
    assert server.store[-1]["content"] == "Edited while it was being written."
    assert store.get(a)["status"] == "loaded"
    other.close()
    store.close()


def test_symlinked_files_outside_root_are_ignored(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "conversations.json").write_text((FIXTURES / "chatgpt" / "conversations.json").read_text())
    root = tmp_path / "root"
    (root / "export").mkdir(parents=True)
    (root / "export" / "conversations.json").symlink_to(outside / "conversations.json")
    assert len(list(open_source(root / "export", "chatgpt-export").conversations())) == 1
    assert list(open_source(root / "export", "chatgpt-export", root=root).conversations()) == []
