"""The push agent, end to end against the real server app (its HTTP calls are routed into a
TestClient), plus the Claude Code hook installer."""

import gzip
import json
import os
import shutil

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from memory_ingest import agent  # noqa: E402
from memory_ingest.cli import main  # noqa: E402
from memory_ingest.web.app import create_app  # noqa: E402

from .conftest import FIXTURES  # noqa: E402
from .test_web import H  # noqa: E402

SESSION = FIXTURES / "claude_code" / "-home-alex-src-webapp" / "s1.jsonl"


def line(kind, text, ts, cwd="/home/alex/src/notes", **extra):
    return json.dumps(
        {
            "type": kind,
            "sessionId": "x",
            "cwd": cwd,
            "timestamp": ts,
            "message": {"role": kind, "content": text},
            **extra,
        }
    )


@pytest.fixture
def world(env, tmp_path, monkeypatch):
    """A server with one device, and a computer with two Claude Code sessions."""
    home, claude = tmp_path / "agent-home", tmp_path / "claude"
    projects = claude / "projects"
    shutil.copytree(FIXTURES / "claude_code", projects)
    (projects / "-home-alex-src-notes").mkdir()
    (projects / "-home-alex-src-notes" / "s2.jsonl").write_text(
        line("user", "Remember: deploys go out on Thursdays.", "2025-06-02T09:00:00Z")
        + "\n"
        + line("assistant", "Noted, Thursday deploys.", "2025-06-02T09:00:05Z")
        + "\n"
    )
    monkeypatch.setenv("MEMORY_INGEST_AGENT_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    for var in ("MEMORY_INGEST_URL", "MEMORY_INGEST_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    app = create_app(start_scheduler=False)
    client = TestClient(app, base_url="http://localhost:8765")
    token = client.post("/api/devices", headers=H, json={"name": "laptop"}).json()["token"]
    server = {"up": True, "calls": 0}

    def fake_request(cfg, method, path, body=None, headers=None, timeout=30):
        if not server["up"]:
            raise ConnectionError("cannot reach the server: connection refused")
        server["calls"] += 1
        h = {"Authorization": f"Bearer {cfg.token}", **cfg.headers, **(headers or {})}
        r = client.request(method, path, content=body, headers=h)
        if r.status_code >= 400:
            raise agent.ServerError(r.status_code, r.json().get("detail", ""))
        return r.json()

    monkeypatch.setattr(agent, "_request", fake_request)
    cfg = agent.AgentConfig(url="http://server:8765", token=token)
    return {
        "home": home,
        "projects": projects,
        "client": client,
        "token": token,
        "server": server,
        "cfg": cfg,
        "inbox": env / "inbox",
        "claude": claude,
    }


def inbox_ids(world):
    return sorted(json.loads(p.read_text())["id"] for p in world["inbox"].glob("*/*/*.json"))


def test_push_sends_changed_sessions_once(world):
    cfg, home = world["cfg"], world["home"]
    res = agent.push(cfg, home=home)
    assert (res.sent, res.queued, res.error) == (2, 0, "")
    assert inbox_ids(world) == ["s1", "s2"]
    stored = json.loads(next(world["inbox"].glob("*/*/s1-*.json")).read_text())
    assert stored["project"] == "webapp" and all("file contents" not in m["text"] for m in stored["messages"])

    calls = world["server"]["calls"]
    again = agent.push(cfg, home=home)
    assert again.sent == 0 and world["server"]["calls"] == calls  # nothing changed: nothing sent

    s2 = world["projects"] / "-home-alex-src-notes" / "s2.jsonl"
    with s2.open("a") as f:
        f.write(line("user", "Also: freeze on Fridays.", "2025-06-02T09:10:00Z") + "\n")
    os.utime(s2)
    third = agent.push(cfg, home=home)
    assert third.sent == 1
    assert len(json.loads(next(world["inbox"].glob("*/*/s2-*.json")).read_text())["messages"]) == 3


def test_credentials_are_redacted_before_sending(world):
    s3 = world["projects"] / "-home-alex-src-notes" / "s3.jsonl"
    s3.write_text(line("user", "the key is sk-ant-abcdefghijklmnopqrstuvwxyz, keep it safe", "2025-06-03T09:00:00Z"))
    agent.push(world["cfg"], home=world["home"])
    text = json.loads(next(world["inbox"].glob("*/*/s3-*.json")).read_text())["messages"][0]["text"]
    assert text == "the key is [redacted], keep it safe"


def test_excluded_projects_and_dry_run(world):
    cfg = world["cfg"]
    cfg.exclude_projects = ["Notes"]
    out = []
    res = agent.push(cfg, home=world["home"], dry_run=True, echo=out.append)
    assert res.sent == 1 and res.looked_at == 2 and any("claude-code:s1" in o for o in out)
    assert inbox_ids(world) == [] and world["server"]["calls"] == 0  # a dry run sends nothing
    agent.push(cfg, home=world["home"])
    assert inbox_ids(world) == ["s1"]


def test_offline_uploads_wait_in_the_queue(world):
    cfg, home = world["cfg"], world["home"]
    world["server"]["up"] = False
    res = agent.push(cfg, home=home)
    assert res.queued == 2 and res.sent == 0 and "cannot reach" in res.error
    assert len(agent.Queue(home).files()) == 1
    world["server"]["up"] = True
    res = agent.push(cfg, home=home)
    assert res.flushed == 2 and res.sent == 0 and agent.Queue(home).files() == []
    assert inbox_ids(world) == ["s1", "s2"]


def test_a_revoked_token_keeps_everything_queued(world):
    cfg, home, client = world["cfg"], world["home"], world["client"]
    dev = client.get("/api/devices").json()["items"][0]
    client.delete(f"/api/devices/{dev['id']}", headers=H)
    res = agent.push(cfg, home=home)
    assert res.queued == 2 and "refused the token" in res.error
    res = agent.push(cfg, home=home)  # still refused: the queue is kept, not dropped
    assert len(agent.Queue(home).files()) == 1 and res.flushed == 0
    assert "refused the token" in (home / "agent.log").read_text()


def test_sessions_the_server_rejects_are_not_resent(world, monkeypatch):
    original = agent.prepare

    def broken(conv):
        w = original(conv)
        if conv.id == "s2":
            w["messages"][0]["role"] = "system"  # the server rejects this one
        return w

    monkeypatch.setattr(agent, "prepare", broken)
    res = agent.push(world["cfg"], home=world["home"])
    assert res.sent == 1 and res.rejected == 1
    assert "server rejected session s2" in (world["home"] / "agent.log").read_text()
    assert agent.push(world["cfg"], home=world["home"], everything=True).rejected == 0


def test_a_second_push_waits_for_the_running_one(world):
    home = world["home"]
    lock = agent.Lock(home)
    assert lock.acquire()
    res = agent.push(world["cfg"], home=home)
    assert res.skipped_lock and (home / "push.again").exists()
    lock.release()
    # The running push sees the flag and looks again before finishing.
    lock2 = agent.Lock(home)
    assert lock2.acquire() and lock2.take_again() and not lock2.take_again()
    lock2.release()


def test_a_stale_lock_is_taken_over(world):
    home = world["home"]
    home.mkdir(parents=True, exist_ok=True)
    (home / "push.lock").write_text("12345")
    old = 0
    os.utime(home / "push.lock", (old, old))
    assert agent.push(world["cfg"], home=home).sent == 2


def test_not_set_up(world, tmp_path):
    res = agent.push(agent.AgentConfig(), home=tmp_path / "nowhere")
    assert "not set up" in res.error


def test_config_round_trip_and_environment(world, monkeypatch):
    cfg = agent.AgentConfig(
        url="http://nas:8765",
        token='mi_"quoted\\',
        exclude_projects=["secret-client"],
        headers={"CF-Access-Client-Id": "abc.access"},
    )
    path = agent.save_config(cfg)
    assert path == world["home"] / "agent.toml"
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600
    back = agent.load_config()
    assert (back.url, back.token, back.exclude_projects, back.headers) == (
        cfg.url,
        cfg.token,
        cfg.exclude_projects,
        cfg.headers,
    )
    monkeypatch.setenv("MEMORY_INGEST_TOKEN", "mi_from_env")
    assert agent.load_config().token == "mi_from_env"


def test_install_hook_keeps_other_settings_and_is_idempotent(world):
    settings = world["claude"] / "settings.json"
    other = {"type": "command", "command": "echo bye"}
    settings.write_text(
        json.dumps({"model": "opus", "hooks": {"SessionEnd": [{"hooks": [other]}], "Stop": [{"hooks": [other]}]}})
    )
    assert agent.install_hook() == "added"
    assert agent.install_hook() == "updated"
    data = json.loads(settings.read_text())
    assert data["model"] == "opus" and data["hooks"]["Stop"] == [{"hooks": [other]}]
    commands = [h["command"] for g in data["hooks"]["SessionEnd"] for h in g["hooks"]]
    assert commands.count("echo bye") == 1 and sum(agent.HOOK_MARKER in c for c in commands) == 1
    ours = next(h for g in data["hooks"]["SessionEnd"] for h in g["hooks"] if agent.HOOK_MARKER in h["command"])
    assert ours["timeout"] == 10 and ours["command"].startswith('"')
    assert (world["claude"] / "settings.json.memory-ingest.bak").exists()
    assert agent.hook_installed()

    assert agent.uninstall_hook()
    data = json.loads(settings.read_text())
    assert data["hooks"]["SessionEnd"] == [{"hooks": [other]}] and not agent.hook_installed()
    assert not agent.uninstall_hook()


def test_install_hook_into_missing_or_broken_settings(world):
    settings = world["claude"] / "settings.json"
    assert agent.install_hook() == "added"
    assert agent.hook_installed()
    agent.uninstall_hook()
    assert json.loads(settings.read_text()) == {}
    settings.write_text("{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        agent.install_hook()


def test_the_hook_starts_a_background_push_and_never_fails(world, monkeypatch):
    started = []
    monkeypatch.setattr(agent.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    agent.run_hook(json.dumps({"session_id": "abc", "reason": "prompt_input_exit"}))
    ((cmd, kw),) = started
    assert cmd[-2:] == ["push", "--quiet"] and kw["stdin"] is agent.subprocess.DEVNULL
    assert "abc" in (world["home"] / "agent.log").read_text()

    def boom(*a, **k):
        raise OSError("no such python")

    monkeypatch.setattr(agent.subprocess, "Popen", boom)
    agent.run_hook("not json")  # no exception
    assert "could not start a push" in (world["home"] / "agent.log").read_text()


def test_cli_setup_push_status(world, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MEMORY_INGEST_CONFIG", str(tmp_path / "server.toml"))  # the test server's, not ours
    monkeypatch.chdir(tmp_path)
    (tmp_path / "memory-ingest.toml").write_text("this is [not valid")  # not the agent's to read
    url, token = "http://server:8765", world["token"]
    assert main(["agent", "setup", "--url", url, "--token", "mi_wrong"]) == 1
    assert "nothing was saved" in capsys.readouterr().err and not agent.config_path().exists()

    assert main(["agent", "setup", "--url", url + "/", "--token", token, "--header", "X-Test: 1"]) == 0
    out = capsys.readouterr().out
    assert "'laptop'" in out and "hook added" in out
    cfg = agent.load_config()
    assert cfg.url == url and cfg.headers == {"X-Test": "1"} and agent.hook_installed()

    assert main(["push", "--dry-run"]) == 0
    assert "2 of 2 sessions would be sent" in capsys.readouterr().out
    assert main(["push"]) == 0
    assert "2 sent" in capsys.readouterr().out
    assert main(["push", "--quiet"]) == 0 and capsys.readouterr().out == ""
    assert main(["agent", "status"]) == 0
    out = capsys.readouterr().out
    assert "installed" in out and "'laptop'" in out and token not in out
    assert main(["agent", "uninstall"]) == 0 and not agent.hook_installed()


def test_ping_needs_a_device_token(world):
    c = world["client"]
    assert c.get("/api/ingest/ping").status_code == 401
    r = c.get("/api/ingest/ping", headers={"Authorization": f"Bearer {world['token']}"})
    assert r.json()["device"] == "laptop"


def test_batches_respect_count_and_size(monkeypatch):
    monkeypatch.setattr(agent, "BATCH_CONVERSATIONS", 3)
    items = [(f"r{i}", "fp", {"x": "y" * 10}) for i in range(7)]
    assert [len(b) for b in agent.batches(items)] == [3, 3, 1]
    monkeypatch.setattr(agent, "BATCH_BYTES", 30)
    assert [len(b) for b in agent.batches(items)] == [1] * 7  # each one alone still goes
    assert json.loads(gzip.decompress(agent._encode([{"a": 1}]))) == {"conversations": [{"a": 1}]}


def test_the_real_hook_returns_at_once_and_the_push_runs_behind_it(world, tmp_path):
    """No mocks: the command Claude Code runs, with a server that cannot be reached."""
    import subprocess
    import sys
    import time

    agent.save_config(agent.AgentConfig(url="http://127.0.0.1:9", token="mi_x"))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    t0 = time.monotonic()
    r = subprocess.run(
        [sys.executable, "-m", "memory_ingest", "push", "--hook"],
        cwd=tmp_path,
        env=env,
        input=json.dumps({"session_id": "s1", "reason": "other"}),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r.returncode == 0 and r.stdout == "" and time.monotonic() - t0 < 5
    queue = agent.Queue(world["home"])
    for _ in range(100):  # the background push queues the uploads it could not deliver
        if queue.files() and not (world["home"] / "push.lock").exists():
            break
        time.sleep(0.1)
    assert len(queue.files()) == 1
    log = (world["home"] / "agent.log").read_text()
    assert "session ended (other): s1" in log and "2 queued" in log


def fail_with(world, monkeypatch, status, times=1):
    """Make the next `times` uploads fail with HTTP `status`."""
    real = agent._request
    left = {"n": times}

    def flaky(cfg, method, path, body=None, headers=None, timeout=30):
        if path.endswith("/conversations") and left["n"] > 0:
            left["n"] -= 1
            raise agent.ServerError(status, "simulated")
        return real(cfg, method, path, body, headers, timeout)

    monkeypatch.setattr(agent, "_request", flaky)


def test_a_server_error_keeps_uploads_queued(world, monkeypatch):
    cfg, home = world["cfg"], world["home"]
    fail_with(world, monkeypatch, 503, times=2)  # the live upload, then the first flush
    res = agent.push(cfg, home=home)
    assert res.queued == 2 and "could not take uploads" in res.error
    res = agent.push(cfg, home=home)
    assert res.flushed == 0 and len(agent.Queue(home).files()) == 1  # still 503: kept, not dropped
    res = agent.push(cfg, home=home)
    assert res.flushed == 2 and agent.Queue(home).files() == []
    assert inbox_ids(world) == ["s1", "s2"]


def test_a_queued_upload_refused_for_good_is_rebuilt_from_the_files(world, monkeypatch):
    cfg, home = world["cfg"], world["home"]
    world["server"]["up"] = False
    agent.push(cfg, home=home)  # queued
    world["server"]["up"] = True
    fail_with(world, monkeypatch, 400)
    res = agent.push(cfg, home=home)
    assert agent.Queue(home).files() == [] and "sent again from the files" in (home / "agent.log").read_text()
    assert res.sent == 2 and inbox_ids(world) == ["s1", "s2"]  # same push: sent again, not lost


def test_a_new_server_gets_every_session(world, capsys):
    cfg, home = world["cfg"], world["home"]
    agent.push(cfg, home=home)
    assert agent.push(cfg, home=home).sent == 0
    shutil.rmtree(world["inbox"])  # as if it were another server
    cfg.url = "http://other-server:8765"
    res = agent.push(cfg, home=home)
    assert res.sent == 2 and inbox_ids(world) == ["s1", "s2"]
    assert "new server" in (home / "agent.log").read_text()


def test_queued_sessions_follow_the_current_exclusions(world):
    cfg, home = world["cfg"], world["home"]
    world["server"]["up"] = False
    agent.push(cfg, home=home)
    world["server"]["up"] = True
    cfg.exclude_projects = ["notes"]  # decided while offline
    res = agent.push(cfg, home=home)
    assert res.flushed == 1 and inbox_ids(world) == ["s1"]
    assert "excluded projects" in (home / "agent.log").read_text()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_agent_files_are_private(world):
    cfg, home = world["cfg"], world["home"]
    old = os.umask(0o022)
    try:
        agent.save_config(cfg)
        world["server"]["up"] = False
        agent.push(cfg, home=home)
    finally:
        os.umask(old)
    assert (home.stat().st_mode & 0o777) == 0o700
    files = [home / "agent.toml", home / "state.json", home / "agent.log", *agent.Queue(home).files()]
    assert all((f.stat().st_mode & 0o777) == 0o600 for f in files), [oct(f.stat().st_mode) for f in files]
    assert (home / "queue").stat().st_mode & 0o777 == 0o700
    assert not list(home.rglob("*.tmp"))


def test_the_lock_follows_its_owner(world):
    import subprocess
    import sys
    import time

    home = world["home"]
    home.mkdir(parents=True, exist_ok=True)
    dead = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    (home / "push.lock").write_text(f"{dead.stdout.strip()} abc")
    assert agent.push(world["cfg"], home=home).sent == 2  # its owner is gone: taken over at once

    first = agent.Lock(home)
    assert first.acquire()
    assert not agent.Lock(home).acquire()  # alive and fresh: respected
    old = time.time() - agent.LOCK_STALE_SECONDS - 60
    os.utime(home / "push.lock", (old, old))
    first.heartbeat()  # a running push keeps it fresh
    assert not agent.Lock(home).acquire()
    os.utime(home / "push.lock", (old, old))  # alive but silent for too long: taken over
    second = agent.Lock(home)
    assert second.acquire()
    first.release()  # the first push must not remove the second one's lock
    assert (home / "push.lock").exists() and second.mine()
    second.release()
    assert not (home / "push.lock").exists()
