import base64
import shutil

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from memory_ingest.destinations import open_destination  # noqa: E402
from memory_ingest.web.app import create_app  # noqa: E402

from .conftest import FIXTURES, FakeLLM  # noqa: E402

H = {"X-Requested-With": "memory-ingest"}
NAS = [{"content": "Alex bought a QNAP TS-464 for home backups.", "type": "decision", "tags": ["home-lab"]}]


@pytest.fixture
def env(tmp_path, monkeypatch):
    imports = tmp_path / "imports"
    shutil.copytree(FIXTURES / "claude_export", imports / "claude-2026")
    shutil.copytree(FIXTURES / "chatgpt", imports / "chatgpt")
    (imports / "notes.txt").write_text("not an export")
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "MEMORY_URL", "MEMORY_API_KEY", "MCP_MEMORY_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MEMORY_INGEST_DB", str(tmp_path / "web.db"))
    monkeypatch.setenv("MEMORY_INGEST_IMPORT_DIR", str(imports))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def make_client(llm=None, dest_url=None, **kw):
    def destination(s):
        return open_destination("mcp-memory-service", dest_url, s.destination.api_key)

    app = create_app(
        llm_factory=lambda s: llm or FakeLLM({"Choosing a NAS": NAS}),
        destination_factory=destination if dest_url else None,
        **kw,
    )
    return TestClient(app, base_url="http://localhost:8765"), app


def wait(app):
    app.state.runner.wait(20)


def test_page_and_meta(env):
    c, _ = make_client()
    assert c.get("/").status_code == 200 and "memory-ingest" in c.get("/").text
    assert c.get("/static/app.js").status_code == 200
    m = c.get("/api/meta").json()
    assert "claude-export" in m["sources"] and "pending" in m["statuses"] and "{subject}" in m["default_prompt"]


def test_writes_need_the_csrf_header(env):
    c, _ = make_client()
    assert c.put("/api/settings", json={"extraction.subject": "Alex"}).status_code == 403
    assert c.put("/api/settings", json={"extraction.subject": "Alex"}, headers=H).status_code == 200


def test_token_protects_everything_but_health(env):
    c, _ = make_client(ui_token="s3cret")
    assert c.get("/api/health").status_code == 200
    assert c.get("/").status_code == 401
    assert c.get("/api/meta").status_code == 401
    good = {"Authorization": "Basic " + base64.b64encode(b"me:s3cret").decode()}
    bad = {"Authorization": "Basic " + base64.b64encode(b"me:nope").decode()}
    assert c.get("/api/meta", headers=bad).status_code == 401
    assert c.get("/api/meta", headers=good).status_code == 200


def test_settings_secrets_are_write_only_and_env_wins(env, monkeypatch):
    c, _ = make_client()
    r = c.put(
        "/api/settings",
        headers=H,
        json={
            "llm.base_url": "http://m/v1",
            "llm.api_key": "k-123",
            "extraction.max_memories": "7",
            "extraction.date_prefix": False,
        },
    )
    s = r.json()["settings"]
    assert s["llm.base_url"]["value"] == "http://m/v1"
    assert s["llm.api_key"] == {"value": "", "locked": False, "is_set": True}
    assert s["extraction.max_memories"]["value"] == 7 and s["extraction.date_prefix"]["value"] is False
    assert "k-123" not in c.get("/api/settings").text

    assert c.put("/api/settings", headers=H, json={"nope": 1}).status_code == 400
    assert c.put("/api/settings", headers=H, json={"llm.max_tokens": "lots"}).status_code == 400

    monkeypatch.setenv("LLM_MODEL", "from-env")
    s = c.get("/api/settings").json()["settings"]
    assert s["llm.model"] == {"value": "from-env", "locked": True}
    assert c.put("/api/settings", headers=H, json={"llm.model": "x"}).status_code == 400


def test_sources_are_confined_to_the_import_folder(env):
    c, _ = make_client()
    entries = {e["path"]: e["type"] for e in c.get("/api/sources").json()["entries"]}
    assert entries["claude-2026"] == "claude-export" and entries["chatgpt"] == "chatgpt-export"
    assert "notes.txt" not in entries
    assert entries["."] is None  # a folder holding exports is not itself an export
    p = c.get("/api/sources/preview", params={"path": "claude-2026"}).json()
    assert p["conversations"] == 2 and p["notes"] > 0 and p["already_processed"] == 0
    assert c.get("/api/sources/preview", params={"path": "../"}).status_code == 400
    assert c.get("/api/sources/preview", params={"path": "missing"}).status_code == 404
    assert c.post("/api/jobs/extract", headers=H, json={"path": "../.."}).status_code == 400


def test_extract_review_and_load_end_to_end(env, memory_server):
    url, server = memory_server
    c, app = make_client(dest_url=url)
    c.put("/api/settings", headers=H, json={"destination.api_key": "test-key", "extraction.subject": "Alex"})

    job = c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026", "limit": 5}).json()["job"]
    assert job["kind"] == "extract" and job["status"] == "running"
    wait(app)
    cur = c.get("/api/jobs/current").json()
    assert cur["busy"] is False and cur["job"]["status"] == "done"
    assert any("candidates" in line["text"] for line in cur["job"]["log"])

    stats = c.get("/api/candidates/stats").json()
    assert stats["counts"]["pending"] > 1
    assert any(t == "claude-memory" for t, _ in stats["tags"])

    found = c.get("/api/candidates", params={"q": "QNAP TS-464"}).json()
    assert found["total"] == 1
    cid = found["items"][0]["id"]
    assert found["items"][0]["tags"] and found["items"][0]["title"] == "Choosing a NAS"

    r = c.patch(
        f"/api/candidates/{cid}",
        headers=H,
        json={"content": "Alex runs a QNAP TS-464 for backups.", "tags": ["home-lab"], "status": "approved"},
    )
    assert r.json()["status"] == "approved" and r.json()["content"].startswith("Alex runs")
    assert c.patch(f"/api/candidates/{cid}", headers=H, json={"memory_type": "bogus"}).status_code == 400
    assert c.patch(f"/api/candidates/{cid}", headers=H, json={"status": "loaded"}).status_code == 400

    bulk = {"status": "approved", "filter": {"tag": "home-lab", "status": "pending"}}
    n = c.post("/api/candidates/bulk", headers=H, json=bulk).json()
    assert n["updated"] >= 1
    assert c.post("/api/candidates/bulk", headers=H, json={"status": "approved"}).status_code == 400

    c.post("/api/jobs/load", headers=H, json={"dry_run": True})
    wait(app)
    assert server.store == []
    approved = c.get("/api/candidates/stats").json()["counts"]["approved"]

    c.post("/api/jobs/load", headers=H, json={"tags": ["batch-1"]})
    wait(app)
    assert len(server.store) == approved
    assert all("batch-1" in m["tags"] for m in server.store)
    counts = c.get("/api/candidates/stats").json()["counts"]
    assert counts["loaded"] == approved and counts["approved"] == 0
    assert c.patch(f"/api/candidates/{cid}", headers=H, json={"status": "pending"}).status_code == 409

    runs = c.get("/api/runs").json()["items"]
    assert runs and runs[0]["stats"]["conversations_done"] == 2  # limit 5 covers both conversations


def test_one_job_at_a_time_and_stop(env):
    import threading

    gate = threading.Event()

    class SlowLLM(FakeLLM):
        def chat(self, system, user):
            gate.wait(5)
            return super().chat(system, user)

    c, app = make_client(llm=SlowLLM())
    assert c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026"}).status_code == 200
    assert c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026"}).status_code == 409
    assert c.post("/api/jobs/stop", headers=H).json() == {"stopping": True}
    gate.set()
    wait(app)
    assert c.get("/api/jobs/current").json()["job"]["status"] == "stopped"


def test_failures_are_reported_not_hidden(env):
    c, app = make_client(llm=FakeLLM(fail_on="Choosing a NAS"))
    c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026", "include_notes": False})
    wait(app)
    job = c.get("/api/jobs/current").json()["job"]
    assert job["status"] == "done" and any(line["level"] == "error" for line in job["log"])
    assert c.get("/api/errors").json()["items"][0]["title"] == "Choosing a NAS"


def test_settings_that_would_break_extraction_are_refused(env):
    c, _ = make_client()
    r = c.put("/api/settings", headers=H, json={"extraction.chunk_chars": 3000})  # default overlap is 4000
    assert r.status_code == 400 and "overlap" in r.json()["detail"]
    assert c.get("/api/settings").json()["settings"]["extraction.chunk_chars"]["value"] == 48000  # nothing saved
    assert (
        c.put(
            "/api/settings", headers=H, json={"extraction.chunk_chars": 3000, "extraction.overlap_chars": 500}
        ).status_code
        == 200
    )
    r = c.put("/api/settings", headers=H, json={"extraction.prompt": "Bad {placeholder}"})
    assert r.status_code == 400 and "placeholder" in r.json()["detail"]
    assert c.put("/api/settings", headers=H, json={"destination.dedupe_threshold": 2}).status_code == 400


def test_connection_checks(env, memory_server):
    url, _ = memory_server
    c, _ = make_client(dest_url=url)
    c.put("/api/settings", headers=H, json={"destination.api_key": "wrong"})
    r = c.post("/api/check/destination", headers=H).json()
    assert r["ok"] is False and "API key" in r["message"]
    c.put("/api/settings", headers=H, json={"destination.api_key": "test-key"})
    assert c.post("/api/check/destination", headers=H).json()["ok"] is True
    assert c.post("/api/check/llm", headers=H).json()["ok"] is True


# ---------------------------------------------------------------- review fixes (PR #1)


def test_dns_rebinding_is_refused(env):
    """A page served from evil.example whose DNS is re-pointed at 127.0.0.1 still sends
    Host: evil.example, so it must not be able to read or change anything."""
    app = create_app(llm_factory=lambda s: FakeLLM())
    evil = TestClient(app, base_url="http://evil.example:8765")
    assert evil.get("/api/candidates").status_code == 421
    assert evil.get("/").status_code == 421
    assert evil.put("/api/settings", headers=H, json={"extraction.subject": "x"}).status_code == 421
    assert evil.get("/api/health").status_code == 200  # liveness only, no data

    for base in ("http://localhost:8765", "http://127.0.0.1:8765", "http://[::1]:8765"):
        assert TestClient(app, base_url=base).get("/api/meta").status_code == 200

    local = TestClient(app, base_url="http://localhost:8765")
    evil_origin = {**H, "Origin": "http://evil.example:8765"}
    r = local.put("/api/settings", headers=evil_origin, json={"extraction.subject": "x"})
    assert r.status_code == 403
    assert (
        local.put(
            "/api/settings", headers={**H, "Origin": "http://localhost:8765"}, json={"extraction.subject": "x"}
        ).status_code
        == 200
    )


def test_extra_allowed_hosts(env, monkeypatch):
    monkeypatch.setenv("MEMORY_INGEST_ALLOWED_HOSTS", "nas.lan, memory.example.com")
    app = create_app(llm_factory=lambda s: FakeLLM())
    assert TestClient(app, base_url="http://nas.lan:8765").get("/api/meta").status_code == 200
    assert TestClient(app, base_url="https://memory.example.com").get("/api/meta").status_code == 200
    assert TestClient(app, base_url="http://other.lan:8765").get("/api/meta").status_code == 421


def test_review_changes_are_paused_during_a_real_load(env, memory_server):
    import threading

    url, server = memory_server
    gate, entered = threading.Event(), threading.Event()

    class SlowStore:
        def __init__(self):
            self.inner = open_destination("mcp-memory-service", url, "test-key")

        def check(self):
            return "ok"

        def find_similar(self, content):
            return None

        def store(self, cand, tags):
            entered.set()
            gate.wait(5)
            return self.inner.store(cand, tags)

    app = create_app(llm_factory=lambda s: FakeLLM(), destination_factory=lambda s: SlowStore())
    c = TestClient(app, base_url="http://localhost:8765")
    c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026", "include_conversations": False})
    wait(app)
    ids = [i["id"] for i in c.get("/api/candidates", params={"limit": 3}).json()["items"]]
    c.post("/api/candidates/bulk", headers=H, json={"status": "approved", "ids": ids})

    c.post("/api/jobs/load", headers=H, json={})
    assert entered.wait(5)
    assert c.patch(f"/api/candidates/{ids[2]}", headers=H, json={"status": "rejected"}).status_code == 409
    assert c.patch(f"/api/candidates/{ids[2]}", headers=H, json={"content": "changed text"}).status_code == 409
    assert c.post("/api/candidates/bulk", headers=H, json={"status": "pending", "ids": ids}).status_code == 409
    gate.set()
    wait(app)
    assert c.get("/api/candidates/stats").json()["counts"]["loaded"] == 3
    assert c.patch(f"/api/candidates/{ids[0]}", headers=H, json={"status": "pending"}).status_code == 409  # loaded
    other = c.get("/api/candidates", params={"status": "pending", "limit": 1}).json()["items"][0]["id"]
    assert c.patch(f"/api/candidates/{other}", headers=H, json={"status": "rejected"}).status_code == 200


def test_links_out_of_the_import_folder_are_not_followed(env, tmp_path):
    outside = tmp_path / "private"
    shutil.copytree(FIXTURES / "chatgpt", outside)
    linked = env / "imports" / "linked-chatgpt"
    linked.mkdir()
    (linked / "conversations.json").symlink_to(outside / "conversations.json")
    c, app = make_client()
    p = c.get("/api/sources/preview", params={"path": "linked-chatgpt", "source_type": "chatgpt-export"}).json()
    assert p["conversations"] == 0
    c.post("/api/jobs/extract", headers=H, json={"path": "linked-chatgpt", "source_type": "chatgpt-export"})
    wait(app)
    assert c.get("/api/candidates/stats").json()["counts"]["pending"] == 0
    # A link that stays inside the import folder is fine.
    inside = env / "imports" / "inside-link"
    inside.mkdir()
    (inside / "conversations.json").symlink_to(env / "imports" / "chatgpt" / "conversations.json")
    assert c.get("/api/sources/preview", params={"path": "inside-link"}).json()["conversations"] == 1


def test_offline_model_does_not_block_saved_memories_or_finished_exports(env):
    calls = []

    def offline(s):
        calls.append(1)
        raise ConnectionError("model server is offline")

    app = create_app(llm_factory=offline)
    c = TestClient(app, base_url="http://localhost:8765")
    # Conversations still need the model: saved memories are imported, then the job reports the model error.
    c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026"})
    wait(app)
    job = c.get("/api/jobs/current").json()["job"]
    assert job["status"] == "error" and "offline" in job["error"]
    assert c.get("/api/candidates/stats").json()["counts"]["pending"] > 0

    # Once every conversation is done, a re-run never contacts the model.
    online = create_app(llm_factory=lambda s: FakeLLM())
    oc = TestClient(online, base_url="http://localhost:8765")
    oc.post("/api/jobs/extract", headers=H, json={"path": "claude-2026"})
    wait(online)
    calls.clear()
    c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026"})
    wait(app)
    assert c.get("/api/jobs/current").json()["job"]["status"] == "done" and calls == []


# ---------------------------------------------------------------- comparisons


def per_model_factory(by_model):
    def make(s):
        llm = FakeLLM(by_model.get(s.llm.model, {}))
        llm.model = s.llm.model or "default"
        return llm

    return make


def test_comparison_api_end_to_end(env):
    a = [{"content": "Alex bought a QNAP TS-464 for home backups.", "type": "decision", "tags": ["home-lab"]}]
    b = [
        {"content": "Alex bought the QNAP TS-464 NAS for backups at home.", "type": "decision"},
        {"content": "Alex runs Docker containers on the NAS.", "type": "fact"},
    ]
    app = create_app(
        llm_factory=per_model_factory({"model-a": {"Choosing a NAS": a}, "model-b": {"Choosing a NAS": b}})
    )
    c = TestClient(app, base_url="http://localhost:8765")
    body = {
        "name": "A vs B",
        "path": "claude-2026",
        "sample_size": 5,
        "strategy": "spread",
        "min_chars": 0,
        "variants": [
            {"label": "A", "overrides": {"llm.model": "model-a"}},
            {
                "label": "B",
                "overrides": {"llm.model": "model-b", "llm.api_key": "sk-b-secret", "extraction.max_memories": 4},
            },
        ],
    }
    r = c.post("/api/experiments", headers=H, json=body)
    assert r.status_code == 200, r.text
    exp_id = r.json()["id"]
    wait(app)

    exp = c.get(f"/api/experiments/{exp_id}").json()
    assert exp["name"] == "A vs B" and len(exp["conversations"]) == 2 and exp["running"] is False
    s = {x["label"]: x for x in exp["summary"]}
    assert s["A"]["memories"] == 1 and s["B"]["memories"] == 2 and s["B"]["unique"] == 1
    assert "sk-b-secret" not in c.get(f"/api/experiments/{exp_id}").text
    assert exp["variants"][1]["api_key_set"] is True
    assert c.get("/api/candidates/stats").json()["counts"]["pending"] == 0  # nothing reached the review queue

    listed = c.get("/api/experiments").json()["items"][0]
    assert listed["id"] == exp_id and listed["n_results"] == listed["expected"] == 4

    nas = next(x for x in exp["conversations"] if x["title"] == "Choosing a NAS")
    rid = nas["results"][str(exp["variants"][1]["id"])]["id"]
    assert (
        c.patch(f"/api/experiments/{exp_id}/results/{rid}", headers=H, json={"index": 1, "rating": "drop"}).status_code
        == 200
    )
    assert (
        c.patch(f"/api/experiments/{exp_id}/results/{rid}", headers=H, json={"index": 9, "rating": "keep"}).status_code
        == 404
    )
    assert (
        c.patch(f"/api/experiments/{exp_id}/results/{rid}", headers=H, json={"index": 0, "rating": "meh"}).status_code
        == 400
    )

    vb = exp["variants"][1]["id"]
    out = c.post(
        f"/api/experiments/{exp_id}/variants/{vb}/adopt", headers=H, json={"settings": True, "results": True}
    ).json()
    assert out["candidates_added"] == 1 and "(API key)" in out["settings_saved"]
    sets = c.get("/api/settings").json()["settings"]
    assert sets["llm.model"]["value"] == "model-b" and sets["llm.api_key"]["is_set"] is True
    assert sets["extraction.max_memories"]["value"] == 4
    assert c.get("/api/candidates/stats").json()["counts"]["pending"] == 1
    # The adopted conversations count as processed: a normal run has nothing left in them.
    p = c.get("/api/sources/preview", params={"path": "claude-2026"}).json()
    assert p["already_processed"] == 2

    assert c.delete(f"/api/experiments/{exp_id}", headers=H).status_code == 200
    assert c.get(f"/api/experiments/{exp_id}").status_code == 404


def test_comparison_validation_and_resume(env):
    app = create_app(llm_factory=per_model_factory({}))
    c = TestClient(app, base_url="http://localhost:8765")
    base = {"path": "claude-2026", "min_chars": 0}
    one = c.post("/api/experiments", headers=H, json={**base, "variants": [{"label": "A"}]})
    assert one.status_code == 400 and "two" in one.json()["detail"]
    bad = c.post(
        "/api/experiments",
        headers=H,
        json={**base, "variants": [{"label": "A", "overrides": {"extraction.prompt": "oops {nope}"}}, {"label": "B"}]},
    )
    assert bad.status_code == 400 and "variant A" in bad.json()["detail"]
    forbidden = c.post(
        "/api/experiments",
        headers=H,
        json={**base, "variants": [{"label": "A", "overrides": {"destination.url": "http://x"}}, {"label": "B"}]},
    )
    assert forbidden.status_code == 400
    empty = c.post(
        "/api/experiments",
        headers=H,
        json={**base, "min_chars": 10_000_000, "variants": [{"label": "A"}, {"label": "B"}]},
    )
    assert empty.status_code == 400 and "long enough" in empty.json()["detail"]
    outside = c.post(
        "/api/experiments", headers=H, json={**base, "path": "..", "variants": [{"label": "A"}, {"label": "B"}]}
    )
    assert outside.status_code == 400

    ok = c.post("/api/experiments", headers=H, json={**base, "variants": [{"label": "A"}, {"label": "B"}]})
    wait(app)
    exp_id = ok.json()["id"]
    assert c.post(f"/api/experiments/{exp_id}/run", headers=H).status_code == 200  # resume is allowed
    wait(app)
    assert c.post("/api/experiments/999/run", headers=H).status_code == 404


def test_adopting_results_waits_for_a_running_extraction(env):
    import threading

    gate, entered = threading.Event(), threading.Event()

    def make(s):
        class Slow(FakeLLM):
            def chat(self, system, user):
                entered.set()
                gate.wait(5)
                return super().chat(system, user)

        llm = Slow({})
        llm.model = s.llm.model or "m"
        return llm

    app = create_app(llm_factory=make)
    c = TestClient(app, base_url="http://localhost:8765")
    gate.set()
    r = c.post(
        "/api/experiments",
        headers=H,
        json={
            "path": "claude-2026",
            "min_chars": 0,
            "variants": [
                {"label": "A", "overrides": {"llm.model": "a"}},
                {"label": "B", "overrides": {"llm.model": "b"}},
            ],
        },
    )
    exp_id = r.json()["id"]
    wait(app)
    vid = c.get(f"/api/experiments/{exp_id}").json()["variants"][0]["id"]

    gate.clear()
    entered.clear()
    c.post("/api/jobs/extract", headers=H, json={"path": "claude-2026", "include_notes": False})
    assert entered.wait(5)
    blocked = c.post(f"/api/experiments/{exp_id}/variants/{vid}/adopt", headers=H, json={"results": True})
    assert blocked.status_code == 409 and "extraction is running" in blocked.json()["detail"]
    settings_only = c.post(
        f"/api/experiments/{exp_id}/variants/{vid}/adopt", headers=H, json={"settings": True, "results": False}
    )
    assert settings_only.status_code == 200
    gate.set()
    wait(app)


def test_adopt_reports_settings_that_would_break(env):
    app = create_app(llm_factory=per_model_factory({}))
    c = TestClient(app, base_url="http://localhost:8765")
    r = c.post(
        "/api/experiments",
        headers=H,
        json={
            "path": "claude-2026",
            "min_chars": 0,
            "variants": [{"label": "A", "overrides": {"extraction.overlap_chars": 8000}}, {"label": "B"}],
        },
    )
    exp_id = r.json()["id"]
    wait(app)
    vid = c.get(f"/api/experiments/{exp_id}").json()["variants"][0]["id"]
    c.put("/api/settings", headers=H, json={"extraction.chunk_chars": 6000, "extraction.overlap_chars": 1000})
    r = c.post(f"/api/experiments/{exp_id}/variants/{vid}/adopt", headers=H, json={"settings": True})
    assert r.status_code == 400 and "overlap" in r.json()["detail"]
    assert c.get("/api/settings").json()["settings"]["extraction.overlap_chars"]["value"] == 1000


def test_ratings_are_scoped_to_their_comparison(env):
    app = create_app(
        llm_factory=per_model_factory({"a": {"Choosing a NAS": [{"content": "Alex bought a NAS for backups."}]}})
    )
    c = TestClient(app, base_url="http://localhost:8765")
    variants = [{"label": "A", "overrides": {"llm.model": "a"}}, {"label": "B", "overrides": {"llm.model": "b"}}]
    first = c.post("/api/experiments", headers=H, json={"path": "claude-2026", "min_chars": 0, "variants": variants})
    wait(app)
    second = c.post("/api/experiments", headers=H, json={"path": "claude-2026", "min_chars": 0, "variants": variants})
    wait(app)
    one, two = first.json()["id"], second.json()["id"]
    exp = c.get(f"/api/experiments/{one}").json()
    nas = next(x for x in exp["conversations"] if x["title"] == "Choosing a NAS")
    rid = nas["results"][str(exp["variants"][0]["id"])]["id"]
    # Under the other comparison's URL the result does not exist...
    r = c.patch(f"/api/experiments/{two}/results/{rid}", headers=H, json={"index": 0, "rating": "keep"})
    assert r.status_code == 404
    unchanged = c.get(f"/api/experiments/{one}").json()
    mem = next(x for x in unchanged["conversations"] if x["title"] == "Choosing a NAS")["results"][
        str(exp["variants"][0]["id"])
    ]["memories"][0]
    assert "rating" not in mem
    # ...and under its own it does.
    r = c.patch(f"/api/experiments/{one}/results/{rid}", headers=H, json={"index": 0, "rating": "keep"})
    assert r.status_code == 200 and r.json()["rating"] == "keep"


def test_connection_checks_use_the_values_on_screen(env, memory_server):
    """Test connection checks what is typed, without saving it."""
    url, _ = memory_server
    seen = []

    def llm_factory(s):
        seen.append((s.llm.base_url, s.llm.model, s.llm.api_key))
        llm = FakeLLM()
        llm.model = s.llm.model or "first"
        return llm

    app = create_app(
        llm_factory=llm_factory,
        destination_factory=lambda s: open_destination("mcp-memory-service", s.destination.url, s.destination.api_key),
    )
    c = TestClient(app, base_url="http://localhost:8765")
    c.put(
        "/api/settings",
        headers=H,
        json={
            "llm.base_url": "http://saved/v1",
            "llm.api_key": "saved-key",
            "destination.url": url,
            "destination.api_key": "wrong",
        },
    )

    # Unsaved values are tested; an empty key field means "use the saved key".
    r = c.post(
        "/api/check/llm", headers=H, json={"llm.base_url": "http://typed/v1", "llm.model": "m2", "llm.api_key": ""}
    ).json()
    assert r["ok"] and seen[-1] == ("http://typed/v1", "m2", "saved-key")
    assert c.post("/api/check/destination", headers=H, json={"destination.api_key": "test-key"}).json()["ok"]
    # Nothing was saved by testing.
    s = c.get("/api/settings").json()["settings"]
    assert s["llm.base_url"]["value"] == "http://saved/v1" and s["llm.model"]["value"] == ""
    assert c.post("/api/check/destination", headers=H).json()["ok"] is False  # saved key is still wrong
    # Other sections and bad values are not accepted through the check.
    c.post("/api/check/llm", headers=H, json={"destination.url": "http://elsewhere"})
    assert c.get("/api/settings").json()["settings"]["destination.url"]["value"] == url
    assert c.post("/api/check/llm", headers=H, json={"llm.temperature": "hot"}).status_code == 400


def test_connection_checks_respect_environment_locks(env, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://from-env/v1")
    seen = []
    app = create_app(llm_factory=lambda s: (seen.append(s.llm.base_url), FakeLLM())[1])
    c = TestClient(app, base_url="http://localhost:8765")
    c.post("/api/check/llm", headers=H, json={"llm.base_url": "http://typed/v1"})
    assert seen[-1] == "http://from-env/v1"


def test_connection_checks_refuse_values_save_would_refuse(env):
    called = []
    app = create_app(llm_factory=lambda s: (called.append(1), FakeLLM())[1])
    c = TestClient(app, base_url="http://localhost:8765")
    r = c.post("/api/check/llm", headers=H, json={"llm.temperature": 5})
    assert r.status_code == 400 and "Temperature" in r.json()["detail"]
    assert called == []  # refused before contacting the model
