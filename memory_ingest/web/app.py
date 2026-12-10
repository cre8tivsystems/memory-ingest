"""The web app: a JSON API under /api and a small static UI.

Security model: meant for one person on a trusted machine or network.
- Binds to 127.0.0.1 by default (`memory-ingest serve`).
- Answers only requests addressed to an allowed host name (localhost by default; add more
  with MEMORY_INGEST_ALLOWED_HOSTS). This stops DNS rebinding: a web page whose own host
  name is pointed at 127.0.0.1 still sends its own name in the Host header, and is refused.
  Requests that change something must also come from an allowed Origin, if they name one.
- Set MEMORY_INGEST_UI_TOKEN to require HTTP Basic auth (any user name, the token as password).
- Every request that changes something must carry `X-Requested-With: memory-ingest`, which
  a cross-site form or image cannot send, so other web pages cannot drive this API.
- Sources can only be picked from inside the import folder.
- API keys are write-only: the API reports whether one is set, never its value.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import threading
import traceback
import zlib
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from .. import compare as cmp
from ..config import (
    EDITABLE,
    SECRETS,
    Settings,
    effective_settings,
    env_locked,
    get_value,
    inbox_path,
    load_settings,
    parse_hhmm,
    set_value,
    settings_problem,
)
from ..destinations import DESTINATIONS, Destination, open_destination
from ..exchange import from_wire
from ..jobs import run_extract, run_load
from ..llm import LLMClient
from ..models import MEMORY_TYPES
from ..pipeline import DEFAULT_PROMPT, model_inputs
from ..pipeline.continuation import message_hashes, parse_time
from ..sources import BY_NAME, open_source
from ..store import STATUSES, Store
from .runner import JobRunner

STATIC = Path(__file__).parent / "static"
CSRF_HEADER = "x-requested-with"
INBOX = "@inbox"
UPLOAD_PATH = "/api/ingest/"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024        # compressed request body
MAX_UPLOAD_EXPANDED = 200 * 1024 * 1024    # after gzip
MAX_CONVERSATIONS_PER_UPLOAD = 500
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _hostname(value: str) -> str:
    """Host name from a Host header or an Origin URL, without port or brackets."""
    value = value.strip().lower()
    if "://" in value:
        value = value.split("://", 1)[1].split("/", 1)[0]
    if value.startswith("["):  # [::1]:8765
        return value[1:value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def _row(r) -> dict:
    d = dict(r)
    d["tags"] = json.loads(d["tags"])
    return d


def create_app(config_path: str | None = None, *,
               llm_factory: Callable[[Settings], LLMClient] | None = None,
               destination_factory: Callable[[Settings], Destination] | None = None,
               ui_token: str | None = None, allowed_hosts: list[str] | None = None,
               start_scheduler: bool = True) -> FastAPI:
    base = load_settings(config_path)
    token = ui_token if ui_token is not None else os.environ.get("MEMORY_INGEST_UI_TOKEN", "")
    if allowed_hosts is None:
        extra = os.environ.get("MEMORY_INGEST_ALLOWED_HOSTS", "")
        allowed_hosts = [h.strip() for h in extra.split(",") if h.strip()]
    hosts = {h.lower() for h in [*LOCAL_HOSTS, *allowed_hosts]}
    runner = JobRunner()
    # Held while starting an extraction and while adopting comparison results, so the two
    # can never both decide that the same conversation still needs memories.
    queue_lock = threading.Lock()

    def make_llm(s: Settings) -> LLMClient:
        e = s.llm
        return LLMClient(e.base_url, e.api_key, e.model, temperature=e.temperature,
                         max_tokens=e.max_tokens, timeout=e.timeout, json_mode=e.json_mode)

    def make_destination(s: Settings) -> Destination:
        return open_destination(s.destination.type, s.destination.url, s.destination.api_key)

    llm_factory = llm_factory or make_llm
    destination_factory = destination_factory or make_destination

    def store() -> Store:
        return Store(base.db)

    def settings() -> Settings:
        st = store()
        try:
            saved = st.saved_settings()
        finally:
            st.close()
        return effective_settings(config_path, saved)

    def import_root(s: Settings) -> Path:
        return Path(s.import_dir or os.getcwd()).expanduser().resolve()

    def inside_root(s: Settings, rel: str) -> Path:
        root = import_root(s)
        path = (root / rel).resolve()
        if path != root and root not in path.parents:
            raise HTTPException(400, "that path is outside the import folder")
        if not path.exists():
            raise HTTPException(404, f"{rel} not found in the import folder")
        return path

    # -------------------------------------------------------------- daily schedule

    def schedule_tick(now: datetime | None = None) -> dict | None:
        """Start the scheduled extraction if it is due: enabled, past today's time, not yet
        run today, and nothing else running (then it is tried again on the next tick).
        Returns the job it started, if any."""
        now = now or datetime.now().astimezone()
        s = settings()
        sched = s.schedule
        hhmm = parse_hhmm(sched.time)
        if not sched.enabled or hhmm is None or (now.hour, now.minute) < hhmm:
            return None
        today = now.date().isoformat()
        st = store()
        try:
            if st.get_meta("schedule.last_run") == today or runner.busy:
                return None
            src = pick_source(s, INBOX)
            if not any(True for _ in src.conversations()):
                st.set_meta("schedule.last_run", today)  # nothing has arrived: done for today
                return None
            quiet_after = (now - timedelta(minutes=sched.quiet_minutes)).astimezone(UTC).isoformat()

            def job(progress, should_stop):
                jst = Store(base.db)
                try:
                    run_extract(s, src, jst, include_notes=False, llm_factory=lambda: llm_factory(s),
                                quiet_after=quiet_after, progress=progress, should_stop=should_stop)
                finally:
                    jst.close()

            with queue_lock:
                started = runner.start("extract", "Scheduled extraction of new sessions", job, scheduled=True)
            st.set_meta("schedule.last_run", today)
            return started
        except RuntimeError:
            return None  # another job started meanwhile; try again on the next tick
        finally:
            st.close()

    stop_scheduler = threading.Event()

    def scheduler_loop():
        while not stop_scheduler.wait(30):
            try:
                schedule_tick()
            except Exception:  # a bad tick must never kill the scheduler
                traceback.print_exc()

    @asynccontextmanager
    async def _lifespan(_app):
        thread = None
        if start_scheduler:
            thread = threading.Thread(target=scheduler_loop, daemon=True, name="scheduler")
            thread.start()
        yield
        stop_scheduler.set()

    def inbox_root(s: Settings) -> Path:
        path = inbox_path(s)
        path.mkdir(parents=True, exist_ok=True)
        return path.resolve()

    def pick_source(s: Settings, rel: str, source_type: str = "auto"):
        """An export inside the import folder, or "@inbox" for sessions sent by devices."""
        if rel == INBOX:
            root = inbox_root(s)
            return open_source(root, "inbox", root=root)
        return open_source(inside_root(s, rel or "."), source_type, root=import_root(s))

    def source_label(s: Settings, path: Path) -> str:
        return INBOX if Path(path).resolve() == inbox_root(s) else str(Path(path).resolve().relative_to(import_root(s)))

    app = FastAPI(title="memory-ingest", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json",
                  lifespan=_lifespan)
    app.state.runner = runner
    app.state.schedule_tick = schedule_tick

    # -------------------------------------------------------------- auth and CSRF guard

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path.startswith(UPLOAD_PATH):
            # Device uploads carry their own bearer token, checked by the endpoint. A browser
            # cannot attach it, so the host, UI-token and CSRF checks below do not apply.
            return await call_next(request)
        if request.url.path != "/api/health":
            host = _hostname(request.headers.get("host", ""))
            if "*" not in hosts and host not in hosts:
                return JSONResponse({"detail": f"host {host!r} is not allowed; add it to "
                                               "MEMORY_INGEST_ALLOWED_HOSTS"}, status_code=421)
            origin = request.headers.get("origin")
            if origin and request.method not in ("GET", "HEAD", "OPTIONS") and \
                    "*" not in hosts and _hostname(origin) not in hosts:
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        if token and request.url.path != "/api/health":
            ok = False
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("basic "):
                try:
                    _, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                    ok = secrets.compare_digest(pw.encode(), token.encode())
                except (binascii.Error, UnicodeDecodeError):
                    ok = False
            if not ok:
                return JSONResponse({"detail": "authentication required"}, status_code=401,
                                    headers={"WWW-Authenticate": 'Basic realm="memory-ingest"'})
        if request.method not in ("GET", "HEAD", "OPTIONS") and \
                request.headers.get(CSRF_HEADER) != "memory-ingest":
            return JSONResponse({"detail": f"missing {CSRF_HEADER} header"}, status_code=403)
        return await call_next(request)

    # -------------------------------------------------------------- basics

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/meta")
    def meta():
        return {"version": __version__, "statuses": STATUSES, "memory_types": MEMORY_TYPES,
                "sources": {k: v.description for k, v in BY_NAME.items()},
                "destinations": {k: v.description for k, v in DESTINATIONS.items()},
                "default_prompt": DEFAULT_PROMPT, "auth": bool(token),
                "strategies": cmp.STRATEGIES, "variant_keys": cmp.VARIANT_KEYS}

    # -------------------------------------------------------------- settings

    @app.get("/api/settings")
    def get_settings():
        s = settings()
        locked = env_locked()
        out = {}
        for k in EDITABLE:
            v = get_value(s, k)
            out[k] = {"value": "" if k in SECRETS else v, "locked": k in locked}
            if k in SECRETS:
                out[k]["is_set"] = bool(v)
        return {"settings": out, "import_dir": str(import_root(s)), "db": str(Path(base.db).resolve())}

    @app.put("/api/settings")
    def put_settings(values: dict = Body(...)):
        """Send only the settings to change. For API keys, "" clears and a missing key keeps."""
        locked = env_locked()
        clean = {}
        for k, v in values.items():
            if k not in EDITABLE:
                raise HTTPException(400, f"unknown setting {k}")
            if k in locked:
                raise HTTPException(400, f"{k} is set by an environment variable")
            try:
                clean[k] = None if v is None else (EDITABLE[k](v) if EDITABLE[k] is not bool else bool(v))
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k}: invalid value {v!r}") from None
        st = store()
        try:
            merged = {**st.saved_settings(), **{k: v for k, v in clean.items() if v is not None}}
            problem = settings_problem(effective_settings(config_path, merged))
            if problem:
                raise HTTPException(400, problem)
            st.save_settings(clean)
        finally:
            st.close()
        return get_settings()

    def unsaved(section: str, body: dict | None) -> Settings:
        """The saved settings with the values currently on screen laid over them, so Test
        connection checks what the user typed. Nothing is saved. Locked (environment) values
        and empty API key fields keep their current value."""
        s = settings()
        locked = env_locked()
        for k, v in (body or {}).items():
            if not k.startswith(section + ".") or k not in EDITABLE or k in locked:
                continue
            if v is None or (k in SECRETS and v == ""):
                continue
            try:
                set_value(s, k, v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k}: invalid value {v!r}") from None
        problem = settings_problem(s)  # the same checks Save applies, before contacting anything
        if problem:
            raise HTTPException(400, problem)
        return s

    @app.post("/api/check/llm")
    def check_llm(body: dict = Body(default={})):
        s = unsaved("llm", body)
        try:
            llm = llm_factory(s)
            models = llm.models() if hasattr(llm, "models") else [llm.model]
        except Exception as e:
            return {"ok": False, "message": str(e)}
        return {"ok": True, "message": f"Connected. Using {llm.model}.", "models": models}

    @app.post("/api/check/destination")
    def check_destination(body: dict = Body(default={})):
        s = unsaved("destination", body)
        try:
            return {"ok": True, "message": destination_factory(s).check()}
        except Exception as e:
            return {"ok": False, "message": str(e)}

    # -------------------------------------------------------------- sources

    @app.get("/api/sources")
    def list_sources():
        s = settings()
        root = import_root(s)
        # Uploaded sessions live outside the import folder, so they stay usable without it.
        entries = [{"path": INBOX, "is_dir": True, "type": "inbox", "label": "Inbox: sessions sent by your devices"}]
        if not root.exists():
            return {"import_dir": str(root), "entries": entries, "error": "the import folder does not exist"}
        candidates = [root] + sorted(p for p in root.iterdir() if not p.name.startswith("."))
        for p in candidates:
            if p.is_file() and p.suffix not in (".json", ".jsonl"):
                continue
            kind = next((name for name, cls in BY_NAME.items() if _safe_detect(cls, p)), None)
            entries.append({"path": "." if p == root else p.name, "is_dir": p.is_dir(), "type": kind})
        return {"import_dir": str(root), "entries": entries}

    @app.get("/api/sources/preview")
    def preview_source(path: str, source_type: str = "auto"):
        s = settings()
        try:
            src = pick_source(s, path, source_type)
            convs = list(src.conversations())
            notes = sum(1 for _ in src.notes())
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e)) from None
        st = store()
        try:
            done = sum(1 for c in convs if st.is_done(c.key))
        finally:
            st.close()
        x = s.extraction
        calls = sum(len(model_inputs(c, x.chunk_chars, x.overlap_chars)) for c in convs)
        return {"type": src.name, "description": src.description, "conversations": len(convs),
                "already_processed": done, "notes": notes, "model_calls": calls,
                "first": min((c.date for c in convs if c.date), default=None),
                "last": max((c.date for c in convs if c.date), default=None)}

    # -------------------------------------------------------------- jobs

    @app.get("/api/jobs/current")
    def current_job():
        return {"job": runner.snapshot(), "busy": runner.busy}

    @app.post("/api/jobs/stop")
    def stop_job():
        return {"stopping": runner.stop()}

    @app.post("/api/jobs/extract")
    def start_extract(body: dict = Body(...)):
        s = settings()
        try:
            src = pick_source(s, body.get("path") or ".", body.get("source_type") or "auto")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        path = src.path
        limit = body.get("limit") or None
        include_conversations = body.get("include_conversations", True)

        def job(progress, should_stop):
            st = Store(base.db)  # this thread's own connection
            try:
                # The model is only contacted if a conversation still needs extracting.
                run_extract(s, src, st, limit=limit, include_notes=body.get("include_notes", True),
                            include_conversations=include_conversations,
                            auto_approve=bool(body.get("auto_approve")), llm_factory=lambda: llm_factory(s),
                            progress=progress, should_stop=should_stop)
            finally:
                st.close()

        label = f"{'Sample' if limit else 'Full'} extraction from {path.name or path}"
        with queue_lock:
            try:
                return {"job": runner.start("extract", label, job)}
            except RuntimeError as e:
                raise HTTPException(409, str(e)) from None

    @app.post("/api/jobs/load")
    def start_load(body: dict = Body(default={})):
        s = settings()
        dest = destination_factory(s)
        dry = bool(body.get("dry_run"))

        def job(progress, should_stop):
            st = Store(base.db)
            try:
                run_load(s, st, dest, dry_run=dry, extra_tags=body.get("tags") or [],
                         progress=progress, should_stop=should_stop)
            finally:
                st.close()

        try:
            return {"job": runner.start("load", "Dry run" if dry else "Load approved memories", job, dry_run=dry)}
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from None

    # -------------------------------------------------------------- review queue

    @app.get("/api/candidates")
    def list_candidates(status: str | None = None, tag: str | None = None, origin: str | None = None,
                        q: str | None = None, offset: int = 0, limit: int = 50):
        limit = max(1, min(limit, 500))
        st = store()
        try:
            rows = st.candidates(status or None, tag or None, origin or None, limit, q or None, offset)
            total = st.count_candidates(status or None, tag or None, origin or None, q or None)
        finally:
            st.close()
        return {"total": total, "offset": offset, "limit": limit, "items": [_row(r) for r in rows]}

    @app.get("/api/candidates/stats")
    def candidate_stats(status: str | None = None):
        st = store()
        try:
            return {"counts": {k: st.counts().get(k, 0) for k in STATUSES},
                    "tags": st.tag_counts(status or None), "errors": len(st.errors())}
        finally:
            st.close()

    def refuse_during_load():
        if runner.running("load", dry_run=False):
            raise HTTPException(409, "memories are being loaded; review changes are paused until it finishes "
                                     "or is stopped")

    @app.patch("/api/candidates/{cid}")
    def edit_candidate(cid: int, body: dict = Body(...)):
        refuse_during_load()
        st = store()
        try:
            if not st.get(cid):
                raise HTTPException(404, "no such candidate")
            if any(k in body for k in ("content", "tags", "memory_type")):
                mtype = body.get("memory_type")
                if mtype and mtype not in MEMORY_TYPES:
                    raise HTTPException(400, f"memory_type must be one of {', '.join(MEMORY_TYPES)}")
                tags = body.get("tags")
                if tags is not None and not (isinstance(tags, list) and all(isinstance(t, str) for t in tags)):
                    raise HTTPException(400, "tags must be a list of strings")
                content = body.get("content")
                if content is not None and len(content.strip()) < 3:
                    raise HTTPException(400, "content is empty")
                try:
                    st.edit(cid, content.strip() if content else None, tags, mtype)
                except ValueError as e:
                    raise HTTPException(409, str(e)) from None
            if "status" in body:
                if body["status"] not in ("pending", "approved", "rejected"):
                    raise HTTPException(400, "status must be pending, approved or rejected")
                if st.get(cid)["status"] == "loaded":
                    raise HTTPException(409, "already loaded into the memory store")
                st.set_status([cid], body["status"])
            return _row(st.get(cid))
        finally:
            st.close()

    @app.post("/api/candidates/bulk")
    def bulk_status(body: dict = Body(...)):
        """Set a status on candidate ids, or on everything matching a filter."""
        refuse_during_load()
        new = body.get("status")
        if new not in ("pending", "approved", "rejected"):
            raise HTTPException(400, "status must be pending, approved or rejected")
        st = store()
        try:
            if body.get("ids"):
                ids = [int(i) for i in body["ids"]]
            else:
                f = body.get("filter") or {}
                if not f:
                    raise HTTPException(400, "give ids or a filter")
                ids = [r["id"] for r in st.candidates(f.get("status"), f.get("tag"), f.get("origin"),
                                                         q=f.get("q"))]
            ids = [i for i in ids if (r := st.get(i)) and r["status"] != "loaded"]
            return {"updated": st.set_status(ids, new)}
        finally:
            st.close()

    # -------------------------------------------------------------- devices and uploads

    @app.get("/api/devices")
    def devices():
        st = store()
        try:
            return {"items": [dict(r) for r in st.devices()]}
        finally:
            st.close()

    @app.post("/api/devices")
    def add_device(body: dict = Body(...)):
        """Create an upload token for a computer. The token is returned only this once."""
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str):
            raise HTTPException(400, "give the device a name")
        name = name.strip()
        st = store()
        try:
            token = st.create_device(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        finally:
            st.close()
        return {"name": name, "token": token}

    @app.delete("/api/devices/{device_id}")
    def revoke_device(device_id: int):
        st = store()
        try:
            if not st.revoke_device(device_id):
                raise HTTPException(404, "no such device, or already revoked")
            return {"revoked": device_id}
        finally:
            st.close()

    def device_from(request: Request):
        auth = request.headers.get("authorization", "")
        st = store()
        try:
            return st.device_for_token(auth[7:].strip() if auth.lower().startswith("bearer ") else "")
        finally:
            st.close()

    def bad_token() -> JSONResponse:
        return JSONResponse({"detail": "unknown or revoked device token"}, status_code=401,
                            headers={"WWW-Authenticate": "Bearer"})

    @app.get(UPLOAD_PATH + "ping")
    def ingest_ping(request: Request):
        """For `memory-ingest agent setup`: is this the server, and is the token good?"""
        device = device_from(request)
        if device is None:
            return bad_token()
        return {"device": device["name"], "server": "memory-ingest", "version": __version__}

    @app.post(UPLOAD_PATH + "conversations")
    async def upload(request: Request):
        """Receive conversations from `memory-ingest push`. Bearer device token; JSON body
        {"conversations": [...]} in the exchange format, optionally gzip-compressed."""
        device = device_from(request)
        if device is None:
            return bad_token()
        if int(request.headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
            return JSONResponse({"detail": "upload too large; send fewer conversations at once"}, status_code=413)
        buf = bytearray()  # grows in place; `bytes +=` would copy the whole body for every chunk
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > MAX_UPLOAD_BYTES:
                return JSONResponse({"detail": "upload too large"}, status_code=413)
        raw = bytes(buf)
        try:
            if request.headers.get("content-encoding", "").lower() == "gzip":
                raw = _gunzip(raw, MAX_UPLOAD_EXPANDED)
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, EOFError, ValueError, UnicodeDecodeError, zlib.error) as e:
            return JSONResponse({"detail": f"could not read the upload: {e}"}, status_code=400)
        items = payload.get("conversations") if isinstance(payload, dict) else None
        if not isinstance(items, list) or len(items) > MAX_CONVERSATIONS_PER_UPLOAD:
            return JSONResponse({"detail": f"send a list of 1-{MAX_CONVERSATIONS_PER_UPLOAD} conversations"},
                                status_code=400)
        # The id makes the folder unique even for names that slug alike ("Work PC", "work-pc").
        folder = inbox_root(settings()) / f"{slug(device['name'])}-{device['id']}"
        accepted, unchanged, rejected = 0, 0, []
        for item in items:
            try:
                conv = from_wire(item, device=slug(device["name"]))
            except ValueError as e:
                rejected.append({"id": str(item.get("id", "?"))[:80] if isinstance(item, dict) else "?",
                                 "reason": str(e)})
                continue
            target = folder / conv.source / _file_name(conv.id)
            if _keep_stored(target, conv):
                unchanged += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps({**item, "device": slug(device["name"])}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(target)  # atomic: a scheduled run never reads half a file
            accepted += 1
        st = store()
        try:
            st.device_seen(device["id"], accepted)
        finally:
            st.close()
        return {"device": device["name"], "accepted": accepted, "unchanged": unchanged, "rejected": rejected}

    @app.get("/api/schedule")
    def schedule_status():
        s = settings()
        st = store()
        try:
            last = st.get_meta("schedule.last_run")
            src = pick_source(s, INBOX)
            convs = list(src.conversations())
            waiting = sum(1 for c in convs if not st.is_done(c.key))
            devices_n = sum(1 for d in st.devices() if not d["revoked_at"])
        finally:
            st.close()
        return {"enabled": s.schedule.enabled, "time": s.schedule.time, "quiet_minutes": s.schedule.quiet_minutes,
                "last_run": last, "inbox": {"path": str(src.path), "conversations": len(convs),
                                            "waiting": waiting, "devices": devices_n}}

    # -------------------------------------------------------------- comparisons

    @app.get("/api/experiments")
    def experiments():
        st = store()
        try:
            return {"items": cmp.list_experiments(st), "strategies": cmp.STRATEGIES}
        finally:
            st.close()

    def start_comparison(exp_id: int, s: Settings, src, label: str):
        def job(progress, should_stop):
            st = Store(base.db)
            try:
                cmp.run_experiment(s, st, exp_id, src, llm_factory=llm_factory,
                                   progress=progress, should_stop=should_stop)
            finally:
                st.close()
        try:
            return runner.start("compare", label, job, experiment_id=exp_id)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from None

    @app.post("/api/experiments")
    def create_experiment(body: dict = Body(...)):
        s = settings()
        if runner.busy:
            raise HTTPException(409, f"a {runner.job['kind']} job is already running")
        try:
            src = pick_source(s, body.get("path") or ".", body.get("source_type") or "auto")
            size = int(body.get("sample_size") or 5)
            if not 1 <= size <= 200:
                raise ValueError("sample size must be between 1 and 200")
            params = {"strategy": body.get("strategy") or "spread", "size": size,
                      "min_chars": int(body.get("min_chars") if body.get("min_chars") is not None else 1000),
                      "seed": int(body.get("seed") or 0)}
            sample = cmp.choose_sample(list(src.conversations()), size, params["strategy"],
                                       min_chars=params["min_chars"], seed=params["seed"])
            variants = body.get("variants") or []
            for v in variants:  # each variant must still produce settings extraction can run with
                problem = settings_problem(cmp.apply_overrides(s, cmp.clean_overrides(v.get("overrides") or {})))
                if problem:
                    raise ValueError(f"variant {v.get('label') or '?'}: {problem}")
            st = store()
            try:
                exp_id = cmp.create_experiment(st, body.get("name") or "", src, sample, variants, params, base=s)
            finally:
                st.close()
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e)) from None
        job = start_comparison(exp_id, s, src, f"Comparison #{exp_id}")
        return {"id": exp_id, "job": job}

    @app.get("/api/experiments/{exp_id}")
    def experiment(exp_id: int):
        st = store()
        try:
            exp = cmp.get_experiment(st, exp_id)
        finally:
            st.close()
        if not exp:
            raise HTTPException(404, "no such comparison")
        exp["running"] = runner.running("compare", experiment_id=exp_id)
        return exp

    @app.post("/api/experiments/{exp_id}/run")
    def rerun_experiment(exp_id: int):
        """Resume a stopped comparison and retry results that failed."""
        s = settings()
        st = store()
        try:
            exp = cmp.get_experiment(st, exp_id)
        finally:
            st.close()
        if not exp:
            raise HTTPException(404, "no such comparison")
        try:
            rel = source_label(s, exp["source_path"])
        except ValueError:
            raise HTTPException(400, "this comparison's export is no longer inside the import folder") from None
        try:
            src = pick_source(s, rel, exp["source_type"])
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e)) from None
        return {"job": start_comparison(exp_id, s, src, f"Comparison #{exp_id}")}

    @app.patch("/api/experiments/{exp_id}/results/{result_id}")
    def rate_memory(exp_id: int, result_id: int, body: dict = Body(...)):
        st = store()
        try:
            return cmp.rate(st, result_id, int(body.get("index", -1)), body.get("rating"), exp_id=exp_id)
        except (KeyError, IndexError):
            raise HTTPException(404, "no such memory") from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        finally:
            st.close()

    @app.post("/api/experiments/{exp_id}/variants/{variant_id}/adopt")
    def adopt_variant(exp_id: int, variant_id: int, body: dict = Body(default={})):
        if runner.running("compare", experiment_id=exp_id):
            raise HTTPException(409, "wait for this comparison to finish or stop it first")
        refuse_during_load()
        with queue_lock:
            if body.get("results") and runner.running("extract"):
                raise HTTPException(409, "an extraction is running; adopt these results when it finishes or "
                                         "is stopped, so the same conversations are not queued twice")
            current = settings()
            st = store()
            try:
                return cmp.adopt(st, exp_id, variant_id, settings=bool(body.get("settings", True)),
                                 results=bool(body.get("results")), locked=env_locked(), current=current)
            except KeyError:
                raise HTTPException(404, "no such variant") from None
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
            finally:
                st.close()

    @app.delete("/api/experiments/{exp_id}")
    def delete_experiment(exp_id: int):
        if runner.running("compare", experiment_id=exp_id):
            raise HTTPException(409, "stop this comparison before deleting it")
        st = store()
        try:
            if not cmp.delete_experiment(st, exp_id):
                raise HTTPException(404, "no such comparison")
            return {"deleted": exp_id}
        finally:
            st.close()

    @app.get("/api/errors")
    def errors():
        st = store()
        try:
            return {"items": [dict(r) for r in st.errors()]}
        finally:
            st.close()

    @app.get("/api/runs")
    def runs():
        st = store()
        try:
            out = []
            for r in st.runs():
                d = dict(r)
                d["stats"] = json.loads(d["stats"]) if d["stats"] else None
                out.append(d)
            return {"items": out}
        finally:
            st.close()

    # -------------------------------------------------------------- UI

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    return app


def slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return out[:60] or "device"


def _file_name(conv_id: str) -> str:
    """A file name for a conversation id: readable, portable (no ':'), and distinct for
    distinct ids thanks to a hash of the exact id ("a:b" and "a_b" differ)."""
    readable = re.sub(r"[^A-Za-z0-9._-]", "_", conv_id)[:80]
    return f"{readable}-{hashlib.sha256(conv_id.encode()).hexdigest()[:12]}.json"


def _keep_stored(target: Path, conv) -> bool:
    """True if the stored copy should stay: it is the same as the one just received, or newer
    (uploads can arrive out of order). Times are compared as times, not as text."""
    if not target.exists():
        return False
    try:
        old = from_wire(json.loads(target.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False  # damaged: replace it
    old_t, new_t = parse_time(old.updated_at), parse_time(conv.updated_at)
    if old_t and new_t and old_t != new_t:
        return old_t > new_t
    return message_hashes(old.messages) == message_hashes(conv.messages)


def _gunzip(data: bytes, limit: int) -> bytes:
    """Decompress, refusing anything that expands past `limit` (a "zip bomb")."""
    d = zlib.decompressobj(wbits=31)
    out = d.decompress(data, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise ValueError("upload expands too far")
    return out + d.flush()


def _safe_detect(cls, path: Path) -> bool:
    try:
        return cls.detect(path)
    except Exception:
        return False
