"""Runs one job at a time in a background thread and keeps its progress for the UI to poll."""
from __future__ import annotations

import threading
import traceback
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import count

JobFn = Callable[[Callable[[dict], None], Callable[[], bool]], object]

_ids = count(1)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def describe(ev: dict) -> str | None:
    """One human-readable log line for a progress event, or None to leave it out of the log."""
    e = ev.get("event")
    if e == "notes":
        return f"Saved memories from the export: {ev['added']} new candidates" if ev["added"] else None
    if e == "variant":
        return f"Variant {ev['label']}" + (f": {ev['model']}" if ev.get("model") else "")
    if e == "variant_failed":
        return f"FAILED variant {ev['label']} could not start: {ev['error']}"
    if e == "compare_result":
        if ev.get("error"):
            return f"FAILED {ev['label']} · {ev['title'] or '(untitled)'}: {ev['error']}"
        return f"{ev['label']} · {ev['candidates']} memories in {ev['seconds']}s: {ev['title'] or '(untitled)'}"
    if e == "start" and "variants" in ev:
        msg = f"{ev['todo']} model runs across {ev['variants']} variants"
        return msg + (f" ({ev['missing']} sampled conversations are no longer in the export)" if ev["missing"] else "")
    if e == "start" and "total" in ev:
        msg = f"{ev['total']} conversations in the export, {ev['todo']} to process"
        return msg + (f" with {ev['model']}" if ev.get("model") and ev["todo"] else "")
    if e == "start":
        dry = " (dry run: nothing will be written)" if ev.get("dry_run") else ""
        return f"{ev['todo']} approved candidates{dry}"
    if e == "conversation":
        more = f" (continued: {ev['new_messages']} new messages)" if ev.get("new_messages") else ""
        return f"{ev['candidates']} candidates in {ev['seconds']}s: {ev['title'] or '(untitled)'}{more}"
    if e == "error":
        return f"FAILED {ev['title'] or '(untitled)'}: {ev['error']} (retried next run)"
    if e == "failed":
        return f"FAILED candidate {ev['id']}: {ev['error']}"
    if e == "already_done":
        return f"Skipped {ev['title'] or '(untitled)'}: already processed elsewhere"
    if e == "skipped":
        return f"Skipped candidate {ev['id']}: no longer approved"
    if e == "changed":
        return f"Candidate {ev['id']} was edited while loading; it stays approved so the edit is sent next time"
    if e == "duplicate":
        return f"Skipped candidate {ev['id']}: already in the memory store"
    return None


class JobRunner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.job: dict | None = None

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self, kind: str, label: str, fn: JobFn, **meta) -> dict:
        with self._lock:
            if self.busy:
                raise RuntimeError(f"a {self.job['kind']} job is already running")
            self._stop.clear()
            self.job = {"id": next(_ids), "kind": kind, "label": label, "status": "running",
                        "started_at": _now(), "finished_at": None, "index": 0, "todo": None,
                        "log": deque(maxlen=300), "stats": None, "error": None, **meta}
            self._thread = threading.Thread(target=self._run, args=(fn,), daemon=True, name=f"job-{kind}")
            self._thread.start()
            return self.snapshot()

    def running(self, kind: str, **meta) -> bool:
        """True while a job of this kind (and matching metadata) is running."""
        return self.busy and self.job["kind"] == kind and all(self.job.get(k) == v for k, v in meta.items())

    def stop(self) -> bool:
        if not self.busy:
            return False
        self._stop.set()
        return True

    def wait(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _progress(self, ev: dict) -> None:
        job = self.job
        if "todo" in ev and ev["event"] != "done":
            job["todo"] = ev["todo"]
        if "index" in ev:
            job["index"] = ev["index"]
        if ev["event"] == "done":
            job["stats"] = ev["stats"]
        line = describe(ev)
        if line:
            job["log"].append({"at": _now(), "text": line, "level": "error" if "FAILED" in line else "info"})

    def _run(self, fn: JobFn) -> None:
        job = self.job
        try:
            fn(self._progress, self._stop.is_set)
            job["status"] = "stopped" if self._stop.is_set() else "done"
        except Exception as e:  # report to the UI instead of dying silently in a thread
            job["status"] = "error"
            job["error"] = str(e) or type(e).__name__
            job["log"].append({"at": _now(), "text": f"Stopped: {job['error']}", "level": "error"})
            traceback.print_exc()
        finally:
            job["finished_at"] = _now()

    def snapshot(self) -> dict | None:
        if not self.job:
            return None
        j = dict(self.job)
        j["log"] = list(j["log"])
        return j
