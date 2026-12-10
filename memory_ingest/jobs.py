"""The two jobs, written once and shared by the CLI and (later) the web app.

Both report progress through a callback and stop early when `should_stop()` is true, so a
caller can show live progress and offer a cancel button.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .config import Settings
from .destinations import Destination
from .llm import LLMClient
from .pipeline import build_prompt, extract_candidates
from .pipeline.continuation import message_hashes, messages_already_done, new_part, parse_time
from .sources import Source
from .store import Store, row_to_candidate

Progress = Callable[[dict], None]


def _noop(_: dict) -> None:
    pass


def _never() -> bool:
    return False


@dataclass
class ExtractStats:
    notes: int = 0
    conversations_total: int = 0
    conversations_done: int = 0
    conversations_failed: int = 0
    conversations_unchanged: int = 0  # newer version but no new messages
    candidates_added: int = 0
    stopped: bool = False
    errors: list[str] = field(default_factory=list)


def run_extract(settings: Settings, source: Source, store: Store, *, limit: int | None = None,
                include_notes: bool = True, include_conversations: bool = True,
                auto_approve: bool = False, llm: LLMClient | None = None,
                llm_factory: Callable[[], LLMClient] | None = None, quiet_after: str | None = None,
                progress: Progress = _noop, should_stop: Callable[[], bool] = _never) -> ExtractStats:
    """`llm` or `llm_factory` supplies the model; the factory is only called if some
    conversation still needs extracting, so an offline model does not block importing
    saved memories or re-running a finished export.

    A conversation that continued after it was processed has only its new messages
    extracted. `quiet_after` (ISO time) leaves out conversations active after that moment,
    for example sessions that may still be in progress."""
    stats = ExtractStats()
    status = "approved" if auto_approve else "pending"
    x = settings.extraction
    system = build_prompt(x.subject, x.max_memories, x.prompt_file or None, x.prompt or None)  # fail fast
    todo: list = []  # (conversation as found, the part of it still to extract)
    unchanged = []
    if include_conversations:
        convs = sorted(source.conversations(), key=lambda c: c.created_at)
        if quiet_after:
            cutoff = parse_time(quiet_after)
            convs = [c for c in convs if (t := parse_time(c.updated_at)) is None or cutoff is None or t <= cutoff]
        stats.conversations_total = len(convs)
        for c in convs:
            if store.is_done(c.key):
                continue
            done = messages_already_done(c, store.done_hashes(c.ref), store.last_done_version(c.ref))
            part = new_part(c, done)
            if part is None:
                unchanged.append(c)
            else:
                todo.append((c, part))
        if limit:
            todo = todo[:limit]
    run_id = store.start_run(str(source.path), source.name, llm.model if llm else None)
    for c in unchanged:  # a newer version with no new messages (e.g. only renamed): nothing to extract
        store.mark(c.key, run_id, c.title, "done", 0)
        store.set_done(c.ref, message_hashes(c.messages))
        stats.conversations_unchanged += 1

    if include_notes:
        for note in source.notes():
            if store.is_done(note.key):
                continue
            n = store.add_candidates([note.candidate], run_id, note.key, status)
            store.mark(note.key, run_id, note.candidate.origin, "done", n)
            stats.notes += n
            stats.candidates_added += n
        progress({"event": "notes", "added": stats.notes})

    if todo and llm is None:
        try:
            llm = llm_factory() if llm_factory else _default_llm(settings)
        except Exception:
            store.finish_run(run_id, stats.__dict__)
            raise
        store.db.execute("UPDATE runs SET model=? WHERE id=?", (llm.model, run_id))
        store.db.commit()
    progress({"event": "start", "todo": len(todo), "total": stats.conversations_total,
              "model": llm.model if llm else None})
    for i, (conv, part) in enumerate(todo, 1):
        if should_stop():
            stats.stopped = True
            break
        if store.is_done(conv.key):
            # Finished since this run started, e.g. by adopting a comparison's results.
            progress({"event": "already_done", "index": i, "todo": len(todo), "title": conv.title})
            continue
        started = time.time()
        try:
            cands = extract_candidates(part, llm, system, chunk_chars=x.chunk_chars,
                                       overlap_chars=x.overlap_chars, date_prefix=x.date_prefix)
        except Exception as e:  # one bad conversation must not stop the run; it is retried next time
            store.mark(conv.key, run_id, conv.title, "error", 0, repr(e))
            stats.conversations_failed += 1
            stats.errors.append(f"{conv.title}: {e}")
            progress({"event": "error", "index": i, "todo": len(todo), "title": conv.title, "error": str(e)})
            continue
        if store.is_done(conv.key):
            # Another path finished this conversation while the model was working: keep theirs
            # rather than queueing a second, differently worded set of memories.
            progress({"event": "already_done", "index": i, "todo": len(todo), "title": conv.title})
            continue
        n = store.add_candidates(cands, run_id, conv.key, status)
        store.mark(conv.key, run_id, conv.title, "done", n)
        store.set_done(conv.ref, message_hashes(conv.messages))
        stats.conversations_done += 1
        stats.candidates_added += n
        progress({"event": "conversation", "index": i, "todo": len(todo), "title": conv.title,
                  "candidates": n, "seconds": round(time.time() - started, 1),
                  "new_messages": len(part.messages) - part.context if part.context else None})

    store.finish_run(run_id, stats.__dict__)
    progress({"event": "done", "stats": stats.__dict__})
    return stats


def _default_llm(settings: Settings) -> LLMClient:
    e = settings.llm
    return LLMClient(e.base_url, e.api_key, e.model, temperature=e.temperature,
                     max_tokens=e.max_tokens, timeout=e.timeout, json_mode=e.json_mode)


@dataclass
class LoadStats:
    loaded: int = 0
    duplicates: int = 0
    failed: int = 0
    would_load: int = 0
    stopped: bool = False


def run_load(settings: Settings, store: Store, destination: Destination, *, dry_run: bool = False,
             extra_tags: list[str] | None = None, progress: Progress = _noop,
             should_stop: Callable[[], bool] = _never) -> LoadStats:
    """Write every approved candidate to the destination."""
    stats = LoadStats()
    extra = list(extra_tags or []) + ["memory-ingest"]
    threshold = settings.destination.dedupe_threshold
    ids = [r["id"] for r in store.candidates(status="approved")]
    progress({"event": "start", "todo": len(ids), "dry_run": dry_run})
    for i, cid in enumerate(ids, 1):
        if should_stop():
            stats.stopped = True
            break
        # Re-read just before writing: the candidate may have been edited, rejected or sent
        # back to review since the load started.
        row = store.get(cid)
        if row is None or row["status"] != "approved":
            progress({"event": "skipped", "index": i, "todo": len(ids), "id": cid})
            continue
        cand = row_to_candidate(row)
        tags = extra + ([f"date:{cand.date[:7]}"] if cand.date else [])
        if dry_run:
            stats.would_load += 1
            progress({"event": "would_load", "index": i, "todo": len(ids), "id": row["id"],
                      "content": cand.content, "tags": sorted(set(cand.tags + tags))})
            continue
        try:
            if threshold > 0:
                similar = destination.find_similar(cand.content)
                if similar and similar.score >= threshold:
                    note = f"{similar.score:.2f} similar to: {similar.content[:200]}"
                    store.set_status([row["id"]], "duplicate", note)
                    stats.duplicates += 1
                    progress({"event": "duplicate", "index": i, "todo": len(ids), "id": row["id"]})
                    continue
            dest_id = destination.store(cand, tags)
        except PermissionError:
            raise  # wrong API key: every other memory would fail the same way
        except ConnectionError:
            raise  # store unreachable: stop rather than mark everything failed
        except Exception as e:
            store.set_status([row["id"]], "failed", str(e)[:500])
            stats.failed += 1
            progress({"event": "failed", "index": i, "todo": len(ids), "id": row["id"], "error": str(e)})
            continue
        if not store.mark_loaded(row["id"], row["hash"], dest_id):
            # Edited while this memory was being written: the store has the old text. Leave
            # it approved, so the next load sends the edited text.
            progress({"event": "changed", "index": i, "todo": len(ids), "id": row["id"]})
        stats.loaded += 1
        progress({"event": "loaded", "index": i, "todo": len(ids), "id": row["id"]})
    progress({"event": "done", "stats": stats.__dict__})
    return stats
