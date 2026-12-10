"""The push agent: sends this computer's Claude Code sessions to a memory-ingest server.

    memory-ingest agent setup --url http://server:8765 --token mi_...   once per computer
    memory-ingest push                                                  send what changed
    memory-ingest push --all                                            send every session

`agent setup` adds a Claude Code SessionEnd hook that runs `memory-ingest push --hook`. The
hook starts a push in the background and returns at once: Claude Code gives SessionEnd hooks
about a second and a half, and closing a session should never wait on the network.

A push sends every session file changed since the last push, so a session whose hook never
ran (a crash, a closed terminal) goes with the next one. Only the text of your messages and
Claude's replies is sent, with anything that looks like a credential replaced by
[redacted]; tool calls, tool output and files stay on this computer. Uploads that cannot be
delivered wait in a queue and are sent first next time.

Files live in the agent folder (`agent_home()`): agent.toml (server and token), state.json
(what was sent), queue/ (undelivered uploads), agent.log.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .exchange import to_wire
from .models import Conversation
from .pipeline.filters import redact
from .sources.claude_code import ClaudeCodeSessions, _session_files

BATCH_CONVERSATIONS = 50           # the server takes up to 500 per upload
BATCH_BYTES = 16 * 1024 * 1024     # uncompressed JSON per upload; the server allows 200 MB expanded
QUEUE_LIMIT_BYTES = 200 * 1024 * 1024
LOCK_STALE_SECONDS = 30 * 60
SCAN_SKEW_SECONDS = 120            # files written just before the last scan started are looked at again
HOOK_MARKER = "memory_ingest push --hook"
TIMEOUT = 30


# --------------------------------------------------------------------------- places and config

def agent_home() -> Path:
    if os.environ.get("MEMORY_INGEST_AGENT_HOME"):
        return Path(os.environ["MEMORY_INGEST_AGENT_HOME"]).expanduser()
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "memory-ingest"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "memory-ingest"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "memory-ingest"


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


@dataclass
class AgentConfig:
    url: str = ""
    token: str = ""
    projects_dir: str = ""                                # default: ~/.claude/projects
    exclude_projects: list[str] = field(default_factory=list)  # project folder names to never send
    headers: dict[str, str] = field(default_factory=dict)      # e.g. Cloudflare Access service token

    @property
    def projects(self) -> Path:
        return Path(self.projects_dir).expanduser() if self.projects_dir else claude_home() / "projects"


def config_path(home: Path | None = None) -> Path:
    return (home or agent_home()) / "agent.toml"


def load_config(home: Path | None = None) -> AgentConfig:
    p = config_path(home)
    cfg = AgentConfig()
    if p.exists():
        with p.open("rb") as f:
            data = tomllib.load(f)
        cfg = AgentConfig(
            url=str(data.get("url", "")), token=str(data.get("token", "")),
            projects_dir=str(data.get("projects_dir", "")),
            exclude_projects=[str(x) for x in data.get("exclude_projects", [])],
            headers={str(k): str(v) for k, v in (data.get("headers") or {}).items()},
        )
    # The environment wins, so a token need not be written to disk at all.
    cfg.url = os.environ.get("MEMORY_INGEST_URL", cfg.url).rstrip("/")
    cfg.token = os.environ.get("MEMORY_INGEST_TOKEN", cfg.token)
    return cfg


def _toml_str(v: str) -> str:
    return json.dumps(v, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def save_config(cfg: AgentConfig, home: Path | None = None) -> Path:
    p = config_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# memory-ingest push agent. Written by `memory-ingest agent setup`; safe to edit.",
        f"url = {_toml_str(cfg.url)}",
        f"token = {_toml_str(cfg.token)}",
        f"projects_dir = {_toml_str(cfg.projects_dir)}   # empty: ~/.claude/projects",
        "exclude_projects = [" + ", ".join(_toml_str(x) for x in cfg.exclude_projects) + "]"
        "   # project folder names never to send",
        "",
        "[headers]   # extra HTTP headers, e.g. CF-Access-Client-Id / CF-Access-Client-Secret",
        *(f"{_toml_str(k)} = {_toml_str(v)}" for k, v in cfg.headers.items()),
        "",
    ]
    tmp = p.with_suffix(".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, 0o600)  # it holds the token
    tmp.replace(p)
    return p


# --------------------------------------------------------------------------- state

def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def fingerprint(conv: Conversation) -> str:
    """Changes whenever what would be sent changes."""
    h = hashlib.sha256()
    for m in conv.messages:
        h.update(f"{m.role}\0{m.text}\0".encode())
    return f"{conv.updated_at}|{len(conv.messages)}|{h.hexdigest()[:16]}"


class Log:
    """agent.log, kept short. The hook runs with nobody watching, so this is where problems show."""

    def __init__(self, home: Path, echo: Callable[[str], None] | None = None, keep: int = 500):
        self.path, self.echo, self.keep = home / "agent.log", echo, keep

    def __call__(self, msg: str, echo: bool = True) -> None:
        if self.echo and echo:
            self.echo(msg)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []
            lines.append(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}")
            self.path.write_text("\n".join(lines[-self.keep:]) + "\n", encoding="utf-8")
        except OSError:
            pass


class Lock:
    """One push at a time. A push that finds the lock taken asks the running one to scan again."""

    def __init__(self, home: Path):
        self.path, self.again = home / "push.lock", home / "push.again"
        self.held = False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.path.exists() and time.time() - self.path.stat().st_mtime > LOCK_STALE_SECONDS:
                self.path.unlink()  # left by a push that was killed
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self.again.touch()
            return False
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        self.held = True
        return True

    def take_again(self) -> bool:
        try:
            self.again.unlink()
            return True
        except FileNotFoundError:
            return False

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


# --------------------------------------------------------------------------- talking to the server

class ServerError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status


def _request(cfg: AgentConfig, method: str, path: str, body: bytes | None = None,
             headers: dict | None = None, timeout: int = TIMEOUT) -> dict:
    req = urllib.request.Request(cfg.url + path, data=body, method=method)
    req.add_header("Authorization", f"Bearer {cfg.token}")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", f"memory-ingest-agent/{__version__}")
    for k, v in {**cfg.headers, **(headers or {})}.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(text).get("detail", text)
        except ValueError:
            detail = text[:200] or e.reason
        raise ServerError(e.code, str(detail)) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ConnectionError(f"cannot reach {cfg.url}: {getattr(e, 'reason', e)}") from None
    try:
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        # Something answered, but not memory-ingest: a login page of a proxy, for example.
        raise ServerError(200, "the answer was not JSON; is this the memory-ingest address?") from None


def ping(cfg: AgentConfig) -> dict:
    return _request(cfg, "GET", "/api/ingest/ping")


def send_payload(cfg: AgentConfig, gz: bytes) -> dict:
    return _request(cfg, "POST", "/api/ingest/conversations", gz,
                    {"Content-Type": "application/json", "Content-Encoding": "gzip"}, timeout=120)


# --------------------------------------------------------------------------- finding sessions

def changed_files(projects: Path, since: float | None) -> list[Path]:
    if not projects.is_dir():
        return []
    files = _session_files(projects)
    if since is None:
        return files
    out = []
    for f in files:
        try:
            if f.stat().st_mtime >= since - SCAN_SKEW_SECONDS:
                out.append(f)
        except OSError:
            continue
    return out


def read_session(f: Path) -> Conversation | None:
    try:
        convs = list(ClaudeCodeSessions(f).conversations())
    except (OSError, ValueError):
        return None
    return convs[0] if convs else None


def prepare(conv: Conversation) -> dict:
    """What leaves this computer: text only, credentials redacted."""
    clean = replace(conv, title=redact(conv.title),
                    messages=[replace(m, text=redact(m.text)) for m in conv.messages])
    return to_wire(clean, project=conv.tags[0] if conv.tags else "")


def batches(items: Iterable[tuple[str, str, dict]]) -> Iterable[list[tuple[str, str, dict]]]:
    batch, size = [], 0
    for item in items:
        n = len(json.dumps(item[2], ensure_ascii=False).encode())
        if batch and (len(batch) >= BATCH_CONVERSATIONS or size + n > BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += n
    if batch:
        yield batch


def _encode(convs: list[dict]) -> bytes:
    return gzip.compress(json.dumps({"conversations": convs}, ensure_ascii=False).encode("utf-8"))


# --------------------------------------------------------------------------- push

@dataclass
class PushResult:
    looked_at: int = 0
    sent: int = 0          # accepted by the server
    unchanged: int = 0     # the server already had them
    rejected: int = 0
    queued: int = 0        # waiting for the server to be reachable
    flushed: int = 0       # queued earlier, delivered now
    skipped_lock: bool = False
    error: str = ""


class Queue:
    def __init__(self, home: Path):
        self.dir = home / "queue"

    def files(self) -> list[Path]:
        return sorted(self.dir.glob("*.json.gz")) if self.dir.exists() else []

    def size(self) -> int:
        return sum(f.stat().st_size for f in self.files())

    def put(self, gz: bytes, log: Log) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns()}.json.gz"
        (self.dir / name).write_bytes(gz)
        files = self.files()
        while files and self.size() > QUEUE_LIMIT_BYTES:
            log(f"queue over {QUEUE_LIMIT_BYTES // 2**20} MB: dropping the oldest upload {files[0].name}")
            files.pop(0).unlink(missing_ok=True)


def push(cfg: AgentConfig, *, home: Path | None = None, everything: bool = False, dry_run: bool = False,
         echo: Callable[[str], None] | None = None) -> PushResult:
    home = home or agent_home()
    log = Log(home, echo)
    res = PushResult()
    if not cfg.url or not cfg.token:
        res.error = "not set up: run `memory-ingest agent setup --url ... --token ...`"
        log(res.error)
        return res
    lock = Lock(home)
    if not dry_run and not lock.acquire():
        res.skipped_lock = True  # the running push will look again before it finishes
        return res
    try:
        reachable = True if dry_run else _flush_queue(cfg, home, log, res)
        while True:
            _push_once(cfg, home, log, res, everything=everything, dry_run=dry_run, reachable=reachable)
            everything = False
            if dry_run or not lock.take_again():
                break
    finally:
        lock.release()
    if not dry_run and (res.sent or res.queued or res.rejected or res.flushed or res.error):
        log(f"push: {res.sent} sent, {res.unchanged} already there, {res.rejected} rejected, "
            f"{res.queued} queued, {res.flushed} delivered from the queue", echo=False)  # the CLI says it itself
    return res


def _flush_queue(cfg: AgentConfig, home: Path, log: Log, res: PushResult) -> bool:
    """Send queued uploads, oldest first. False if the server cannot be reached."""
    for f in Queue(home).files():
        try:
            out = send_payload(cfg, f.read_bytes())
        except ConnectionError as e:
            res.error = str(e)
            return False
        except ServerError as e:
            if e.status in (401, 403):
                res.error = f"the server refused the token ({e}); queued uploads are kept"
                log(res.error)
                return False
            log(f"queued upload {f.name} refused ({e}); dropping it")
            f.unlink(missing_ok=True)
            continue
        res.flushed += out.get("accepted", 0) + out.get("unchanged", 0)
        f.unlink(missing_ok=True)
    return True


def _push_once(cfg: AgentConfig, home: Path, log: Log, res: PushResult, *, everything: bool,
               dry_run: bool, reachable: bool) -> None:
    state_path = home / "state.json"
    state = _load_json(state_path, {})
    sent: dict[str, str] = state.get("sent", {})
    started = time.time()
    files = changed_files(cfg.projects, None if everything else state.get("last_scan"))
    excluded = {x.lower() for x in cfg.exclude_projects}

    todo = []
    for f in files:
        conv = read_session(f)
        if conv is None:
            continue
        res.looked_at += 1
        if conv.tags and conv.tags[0] in excluded:
            continue
        fp = fingerprint(conv)
        if sent.get(conv.ref) == fp:
            continue
        todo.append((conv.ref, fp, prepare(conv)))

    if dry_run:
        for ref, _, wire in todo:
            if log.echo:
                log.echo(f"would send {ref}  {wire['title'][:60]!r}  ({len(wire['messages'])} messages)")
        res.sent = len(todo)
        return

    queue = Queue(home)
    retry = False  # a batch the server refused: look at these files again next time
    for batch in batches(todo):
        gz = _encode([w for _, _, w in batch])
        if reachable:
            try:
                out = send_payload(cfg, gz)
            except ConnectionError as e:
                reachable, res.error = False, str(e)
            except ServerError as e:
                if e.status in (401, 403):
                    res.error = f"the server refused the token ({e})"
                    log(res.error)
                    reachable = False  # keep them queued until the token is fixed
                else:
                    log(f"upload refused ({e}); will try these sessions again next time")
                    retry = True
                    continue
            else:
                res.sent += out.get("accepted", 0)
                res.unchanged += out.get("unchanged", 0)
                bad = {r.get("id") for r in out.get("rejected", [])}
                for r in out.get("rejected", []):
                    log(f"server rejected session {r.get('id')}: {r.get('reason')}")
                res.rejected += len(bad)
                for ref, fp, _ in batch:
                    sent[ref] = fp  # rejected too: sending the same thing again would not help
                continue
        queue.put(gz, log)
        res.queued += len(batch)
        for ref, fp, _ in batch:
            sent[ref] = fp  # the queue delivers it

    state.update(sent=sent, last_push=datetime.now(UTC).isoformat(timespec="seconds"))
    if not retry:
        state["last_scan"] = started
    _save_json(state_path, state)


# --------------------------------------------------------------------------- the hook

def hook_command() -> str:
    """The command the SessionEnd hook runs: this Python, so it works whatever PATH the hook gets."""
    exe = Path(sys.executable).as_posix()
    return f'"{exe}" -m memory_ingest push --hook'


def run_hook(stdin_text: str = "") -> None:
    """Called by Claude Code when a session ends. Start a push in the background and return:
    never fail, never wait."""
    try:
        home = agent_home()
        try:
            info = json.loads(stdin_text) if stdin_text.strip() else {}
        except ValueError:
            info = {}
        Log(home)(f"session ended ({info.get('reason', '?')}): {info.get('session_id', '?')}")
        cmd = [sys.executable, "-m", "memory_ingest", "push", "--quiet"]
        kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "close_fds": True}
        if os.name == "nt":
            kw["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_NO_WINDOW)
        else:
            kw["start_new_session"] = True  # outlives Claude Code closing
        subprocess.Popen(cmd, **kw)
    except Exception as e:  # noqa: BLE001 - a hook must not break the session it ends
        try:
            Log(agent_home())(f"hook could not start a push: {e}")
        except Exception:  # noqa: BLE001
            pass


def settings_file() -> Path:
    return claude_home() / "settings.json"


def _is_ours(h: dict) -> bool:
    return isinstance(h, dict) and HOOK_MARKER in str(h.get("command", ""))


def install_hook(path: Path | None = None) -> str:
    """Add the SessionEnd hook to Claude Code's user settings, keeping everything else.
    Returns what happened. Running it again replaces our hook rather than adding a second."""
    path = path or settings_file()
    data = _load_json(path, None) if path.exists() else {}
    if data is None or not isinstance(data, dict):
        raise ValueError(f"{path} is not valid JSON; fix it or add the hook by hand (see the README)")
    backup = path.with_name(path.name + ".memory-ingest.bak")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault("SessionEnd", [])
    if not isinstance(hooks, dict) or not isinstance(groups, list):
        raise ValueError(f"unexpected hooks layout in {path}; add the hook by hand (see the README)")
    ours = {"type": "command", "command": hook_command(), "timeout": 10}
    replaced = False
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            for i, h in enumerate(g["hooks"]):
                if _is_ours(h):
                    g["hooks"][i], replaced = ours, True
    if not replaced:
        groups.append({"hooks": [ours]})
    _save_json(path, data)
    return "updated" if replaced else "added"


def uninstall_hook(path: Path | None = None) -> bool:
    path = path or settings_file()
    data = _load_json(path, None)
    if not isinstance(data, dict):
        return False
    groups = (data.get("hooks") or {}).get("SessionEnd")
    if not isinstance(groups, list):
        return False
    removed = False
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            keep = [h for h in g["hooks"] if not _is_ours(h)]
            removed |= len(keep) != len(g["hooks"])
            g["hooks"] = keep
    data["hooks"]["SessionEnd"] = [g for g in groups if not (isinstance(g, dict) and g.get("hooks") == [])]
    if not data["hooks"]["SessionEnd"]:
        del data["hooks"]["SessionEnd"]
    if not data["hooks"]:
        del data["hooks"]
    if removed:
        _save_json(path, data)
    return removed


def hook_installed(path: Path | None = None) -> bool:
    data = _load_json(path or settings_file(), {})
    groups = (data.get("hooks") or {}).get("SessionEnd") if isinstance(data, dict) else None
    return any(_is_ours(h) for g in groups or [] if isinstance(g, dict) for h in g.get("hooks") or [])


def status(cfg: AgentConfig, home: Path | None = None) -> dict:
    home = home or agent_home()
    state = _load_json(home / "state.json", {})
    q = Queue(home)
    out = {
        "config": str(config_path(home)),
        "url": cfg.url or "(not set)",
        "token": (cfg.token[:6] + "…") if cfg.token else "(not set)",
        "projects": str(cfg.projects),
        "hook": "installed" if hook_installed() else "not installed",
        "sessions_sent": len(state.get("sent", {})),
        "last_push": state.get("last_push", "never"),
        "queued_uploads": len(q.files()),
    }
    if cfg.url and cfg.token:
        try:
            out["server"] = f"reachable, this computer is {ping(cfg).get('device')!r}"
        except (ConnectionError, ServerError) as e:
            out["server"] = f"problem: {e}"
    return out
