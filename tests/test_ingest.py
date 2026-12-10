"""Devices, uploads from `memory-ingest push`, the inbox, and the daily schedule."""

import gzip
import json
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from memory_ingest.exchange import FORMAT, from_wire, to_wire  # noqa: E402
from memory_ingest.models import Conversation, Message  # noqa: E402
from memory_ingest.web.app import create_app  # noqa: E402

from .conftest import FakeLLM  # noqa: E402
from .test_web import H, wait  # noqa: E402

LOCAL = "http://localhost:8765"


def session(sid="s1", n=4, updated="2025-06-01T12:05:00Z", project="webapp"):
    msgs = [
        Message("user" if i % 2 == 0 else "assistant", f"turn {i} about NextAuth", f"2025-06-01T12:0{i}:00Z")
        for i in range(n)
    ]
    return to_wire(
        Conversation("claude-code", sid, "Fix login redirect", "2025-06-01T12:00:00Z", updated, msgs, tags=[project]),
        project=project,
    )


def client(llm=None, **kw):
    app = create_app(
        llm_factory=lambda s: llm or FakeLLM({"NextAuth": [{"content": "Blake's web app uses NextAuth."}]}),
        start_scheduler=False,
        **kw,
    )
    return TestClient(app, base_url=LOCAL), app


def new_device(c, name="laptop"):
    r = c.post("/api/devices", headers=H, json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def upload(c, token, convs, *, gz=False, host=None):
    body = json.dumps({"conversations": convs}).encode()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if gz:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    target = TestClient(c.app, base_url=host) if host else c
    return target.post("/api/ingest/conversations", content=body, headers=headers)


def test_exchange_format_round_trip_and_validation():
    w = session()
    conv = from_wire(w, device="laptop")
    assert conv.source == "claude-code" and conv.id == "s1" and len(conv.messages) == 4
    assert conv.tags == ["device-laptop", "webapp"]
    assert from_wire({**w, "updated_at": "2025-06-01T12:05:00"}).updated_at == "2025-06-01T12:05:00"
    for bad, reason in [
        ({**w, "updated_at": "yesterday"}, "ISO 8601"),
        ({**w, "messages": [{"role": "user", "text": "x", "created_at": "12/01/2025"}]}, "ISO 8601"),
        ({**w, "format": "x"}, "not a"),
        ({**w, "id": "../../etc"}, "not allowed"),
        ({**w, "messages": []}, "non-empty"),
        ({**w, "messages": [{"role": "system", "text": "x"}]}, "role"),
        ({**w, "messages": [{"role": "user", "text": "   "}]}, "no message"),
    ]:
        with pytest.raises(ValueError, match=reason):
            from_wire(bad)


def test_devices_tokens_are_shown_once_and_can_be_revoked(env):
    c, _ = client()
    token = new_device(c)
    assert token.startswith("mi_") and len(token) > 30
    listed = c.get("/api/devices").json()["items"]
    assert [d["name"] for d in listed] == ["laptop"] and token not in json.dumps(listed)
    assert c.post("/api/devices", headers=H, json={"name": "laptop"}).status_code == 400  # duplicate
    for bad in ({"name": " "}, {}, {"name": 42}, {"name": None}):
        assert c.post("/api/devices", headers=H, json=bad).status_code == 400, bad
    assert c.post("/api/devices", headers=H, json=["laptop"]).status_code == 422  # not an object
    assert upload(c, token, [session()]).status_code == 200
    assert c.delete(f"/api/devices/{listed[0]['id']}", headers=H).status_code == 200
    assert upload(c, token, [session()]).status_code == 401
    assert new_device(c, "laptop") != token  # the name can be reused after revoking


def test_upload_stores_new_versions_only(env):
    c, _ = client()
    token = new_device(c)
    r = upload(c, token, [session(), session("s2"), {"format": FORMAT, "id": "bad"}])
    assert r.json()["accepted"] == 2 and r.json()["rejected"][0]["id"] == "bad"
    stored = sorted((env / "inbox").glob("*/*/*.json"))
    assert len(stored) == 2 and all(p.parent.as_posix().endswith("laptop-1/claude-code") for p in stored)
    s1 = next(p for p in stored if p.name.startswith("s1-"))
    assert json.loads(s1.read_text())["device"] == "laptop"
    assert upload(c, token, [session()]).json() == {"device": "laptop", "accepted": 0, "unchanged": 1, "rejected": []}
    longer = session(n=6, updated="2025-06-01T12:09:00Z")
    assert upload(c, token, [longer], gz=True).json()["accepted"] == 1
    assert len(json.loads(s1.read_text())["messages"]) == 6
    assert c.get("/api/devices").json()["items"][0]["uploads"] == 3


def test_upload_needs_a_token_but_not_the_browser_checks(env):
    c, _ = client(ui_token="ui-secret")
    # Devices are managed with the UI token...
    basic = {"Authorization": "Basic " + __import__("base64").b64encode(b"x:ui-secret").decode()}
    token = c.post("/api/devices", headers={**H, **basic}, json={"name": "nas"}).json()["token"]
    # ...but uploads need only the device token, from any host name, without the CSRF header.
    assert upload(c, token, [session()], host="http://cre8tiv-0500.lan:8765").status_code == 200
    assert upload(c, "mi_wrong", [session()]).status_code == 401
    assert upload(c, "", [session()]).status_code == 401
    # The device token opens nothing else.
    assert c.get("/api/candidates", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_upload_limits(env):
    c, _ = client()
    token = new_device(c)
    bomb = gzip.compress(b"[" + b" " * (210 * 1024 * 1024) + b"]")
    r = c.post(
        "/api/ingest/conversations",
        content=bomb,
        headers={"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"},
    )
    assert r.status_code == 400 and "expands" in r.json()["detail"]
    assert upload(c, token, [session(f"s{i}") for i in range(501)]).status_code == 400
    r = c.post("/api/ingest/conversations", content=b"not json", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 400


def test_inbox_is_a_source_and_continued_sessions_extract_only_new_turns(env):
    llm = FakeLLM(
        {
            "turn 1": [{"content": "Blake's web app uses NextAuth."}],
            "turn 5": [{"content": "Blake fixed the redirect loop by setting NEXTAUTH_URL."}],
        }
    )
    c, app = client(llm=llm)
    token = new_device(c)
    upload(c, token, [session()])
    entries = c.get("/api/sources").json()["entries"]
    assert entries[0]["path"] == "@inbox" and entries[0]["type"] == "inbox"
    p = c.get("/api/sources/preview", params={"path": "@inbox"}).json()
    assert p["conversations"] == 1 and p["type"] == "inbox"
    c.post("/api/jobs/extract", headers=H, json={"path": "@inbox"})
    wait(app)
    first = c.get("/api/candidates", params={"status": "pending"}).json()["items"]
    assert [i["content"] for i in first] == ["[2025-06-01] Blake's web app uses NextAuth."]
    assert {"device-laptop", "webapp", "claude-code"} <= set(first[0]["tags"])

    upload(c, token, [session(n=6, updated="2025-06-01T12:09:00Z")])
    c.post("/api/jobs/extract", headers=H, json={"path": "@inbox"})
    wait(app)
    assert "turn 0" not in llm.calls[-1] and "[User] turn 4" in llm.calls[-1]
    assert c.get("/api/candidates/stats").json()["counts"]["pending"] == 2


def test_schedule_runs_once_a_day_after_its_time_and_skips_active_sessions(env):
    c, app = client()
    token = new_device(c)
    now = datetime.now().astimezone().replace(hour=3, minute=0, second=0, microsecond=0)
    recent = (now - timedelta(minutes=10)).astimezone().isoformat()
    old = (now - timedelta(hours=5)).astimezone().isoformat()
    upload(c, token, [session("old", updated=old), session("active", updated=recent)])
    tick = app.state.schedule_tick

    assert tick(now) is None  # disabled by default
    assert c.put("/api/settings", headers=H, json={"schedule.time": "25:00"}).status_code == 400
    c.put(
        "/api/settings",
        headers=H,
        json={"schedule.enabled": True, "schedule.time": "02:30", "schedule.quiet_minutes": 60},
    )
    assert tick(now.replace(hour=2, minute=0)) is None  # too early
    job = tick(now)
    assert job and job["kind"] == "extract" and job["scheduled"] is True
    wait(app)
    assert tick(now + timedelta(hours=1)) is None  # once a day
    stats = c.get("/api/schedule").json()
    assert stats["enabled"] and stats["last_run"] == now.date().isoformat()
    assert stats["inbox"] == {"path": stats["inbox"]["path"], "conversations": 2, "waiting": 1, "devices": 1}
    # The active session is picked up the next day.
    assert tick(now + timedelta(days=1)) is not None
    wait(app)
    assert c.get("/api/schedule").json()["inbox"]["waiting"] == 0


def test_schedule_with_an_empty_inbox_does_nothing(env):
    c, app = client()
    c.put("/api/settings", headers=H, json={"schedule.enabled": True, "schedule.time": "00:00"})
    assert app.state.schedule_tick() is None
    assert c.get("/api/schedule").json()["last_run"] is not None


def test_uploads_arriving_out_of_order_keep_the_newest(env):
    c, _ = client()
    token = new_device(c)
    edited = session(n=2, updated="2025-06-01T12:05:00.500Z")  # shorter, but newer: an edit
    upload(c, token, [edited])
    older = session(n=6, updated="2025-06-01T12:05:00Z")  # more messages, but older
    assert upload(c, token, [older]).json()["unchanged"] == 1
    (f,) = (env / "inbox").glob("*/*/*.json")
    assert len(json.loads(f.read_text())["messages"]) == 2
    newer = session(n=4, updated="2025-06-01T12:05:01Z")  # times are parsed, not compared as text
    assert upload(c, token, [newer]).json()["accepted"] == 1
    assert upload(c, token, [newer]).json()["unchanged"] == 1
    same_time = session(n=3, updated="2025-06-01T12:05:01Z")  # same time, other content: the last one wins
    assert upload(c, token, [same_time]).json()["accepted"] == 1


def test_names_that_look_alike_do_not_share_files(env):
    c, _ = client()
    t1, t2 = new_device(c, "Work PC"), new_device(c, "work-pc")
    upload(c, t1, [session("a:b"), session("a_b")])
    upload(c, t2, [session("a:b")])
    files = sorted(p.relative_to(env / "inbox").as_posix() for p in (env / "inbox").glob("*/*/*.json"))
    assert len(files) == 3 and len({f.split("/")[0] for f in files}) == 2
    assert {json.loads((env / "inbox" / f).read_text())["id"] for f in files} == {"a:b", "a_b"}


def test_corrupt_gzip_is_a_bad_request(env):
    c, _ = client()
    token = new_device(c)
    headers = {"Authorization": f"Bearer {token}", "Content-Encoding": "gzip"}
    truncated = gzip.compress(b'{"conversations": []}')[:-12] + b"garbage-bytes"
    for body in (truncated, b"\x1f\x8b\x08\x00not-deflate-data"):
        r = c.post("/api/ingest/conversations", content=body, headers=headers)
        assert r.status_code == 400 and "could not read" in r.json()["detail"]


def test_the_inbox_is_listed_even_without_an_import_folder(env, monkeypatch):
    monkeypatch.setenv("MEMORY_INGEST_IMPORT_DIR", str(env / "missing"))
    c, _ = client()
    r = c.get("/api/sources").json()
    assert r["error"] and [e["path"] for e in r["entries"]] == ["@inbox"]
