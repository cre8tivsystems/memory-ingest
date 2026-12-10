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
    for bad, reason in [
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
    assert c.post("/api/devices", headers=H, json={"name": " "}).status_code == 400
    assert upload(c, token, [session()]).status_code == 200
    assert c.delete(f"/api/devices/{listed[0]['id']}", headers=H).status_code == 200
    assert upload(c, token, [session()]).status_code == 401
    assert new_device(c, "laptop") != token  # the name can be reused after revoking


def test_upload_stores_new_versions_only(env):
    c, _ = client()
    token = new_device(c)
    r = upload(c, token, [session(), session("s2"), {"format": FORMAT, "id": "bad"}])
    assert r.json()["accepted"] == 2 and r.json()["rejected"][0]["id"] == "bad"
    stored = list((env / "inbox").glob("*/*/*.json"))
    assert sorted(p.relative_to(env / "inbox").as_posix() for p in stored) == [
        "laptop/claude-code/s1.json",
        "laptop/claude-code/s2.json",
    ]
    assert upload(c, token, [session()]).json() == {"device": "laptop", "accepted": 0, "unchanged": 1, "rejected": []}
    longer = session(n=6, updated="2025-06-01T12:09:00Z")
    assert upload(c, token, [longer], gz=True).json()["accepted"] == 1
    assert len(json.loads((env / "inbox/laptop/claude-code/s1.json").read_text())["messages"]) == 6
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
