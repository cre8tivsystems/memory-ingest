"""memory-ingest command line.

  memory-ingest check                      test the LLM and memory store connections
  memory-ingest extract PATH [--limit N]   propose memories from an export (resumable)
  memory-ingest list [--status pending]    show the review queue
  memory-ingest export FILE                write the queue to JSONL for review in an editor
  memory-ingest approve --all | IDS...     approve candidates (also: --tag, --origin)
  memory-ingest reject IDS...              reject candidates
  memory-ingest load [--dry-run]           write approved candidates to the memory store
  memory-ingest errors                     conversations that failed and will be retried
  memory-ingest serve                      start the web interface (pip install "memory-ingest[web]")
"""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .config import Settings, load_settings
from .destinations import open_destination
from .jobs import run_extract, run_load
from .llm import LLMClient
from .sources import BY_NAME, open_source
from .store import STATUSES, Store


def _store(s: Settings) -> Store:
    return Store(s.db)


def _destination(s: Settings):
    d = s.destination
    return open_destination(d.type, d.url, d.api_key)


def _print_progress(ev: dict) -> None:
    e = ev["event"]
    if e == "notes" and ev["added"]:
        print(f"saved memories from the export: {ev['added']} candidates")
    elif e == "start" and "total" in ev:
        print(f"conversations: {ev['total']} in export, {ev['todo']} to process"
              + (f" with {ev['model']}" if ev.get("model") and ev["todo"] else ""))
    elif e == "start":
        print(f"{ev['todo']} approved candidates" + (" (dry run)" if ev["dry_run"] else ""))
    elif e == "conversation":
        print(f"[{ev['index']}/{ev['todo']}] {ev['candidates']:2d} candidates  {ev['seconds']:5.1f}s  "
              f"{ev['title'] or '(untitled)'}")
    elif e in ("error", "failed"):
        where = ev.get("title") or f"candidate {ev.get('id')}"
        print(f"[{ev['index']}/{ev['todo']}] FAILED {where}: {ev['error']}", file=sys.stderr)
    elif e == "would_load" and ev["index"] <= 5:
        print(json.dumps({"id": ev["id"], "content": ev["content"], "tags": ev["tags"]}, ensure_ascii=False, indent=2))
    elif e == "loaded" and ev["index"] % 50 == 0:
        print(f"  {ev['index']}/{ev['todo']}")
    elif e == "done":
        print("done: " + ", ".join(f"{k}={v}" for k, v in ev["stats"].items() if k != "errors" and v))


def cmd_check(s: Settings, args) -> int:
    ok = True
    if s.llm.base_url:
        try:
            llm = LLMClient(s.llm.base_url, s.llm.api_key, s.llm.model, timeout=60)
            print(f"LLM: {s.llm.base_url} OK, model {llm.model}")
        except Exception as e:
            ok = False
            print(f"LLM: {s.llm.base_url} FAILED: {e}")
    else:
        print("LLM: not configured (llm.base_url or LLM_BASE_URL)")
    try:
        print(f"Memory store: {_destination(s).check()}")
    except Exception as e:
        ok = False
        print(f"Memory store: {s.destination.url} FAILED: {e}")
    return 0 if ok else 1


def cmd_extract(s: Settings, args) -> int:
    if args.subject:
        s.extraction.subject = args.subject
    if args.model:
        s.llm.model = args.model
    source = open_source(args.path, args.source_type)
    print(f"source: {source.description} at {source.path}")
    store = _store(s)
    try:
        stats = run_extract(s, source, store, limit=args.limit, include_notes=not args.skip_notes,
                            include_conversations=not args.notes_only, auto_approve=args.auto_approve,
                            progress=_print_progress)
    finally:
        store.close()
    if stats.candidates_added:
        print("next: review with `memory-ingest list` or `memory-ingest export review.jsonl`, "
              "then `memory-ingest approve` and `memory-ingest load`")
    return 1 if stats.conversations_failed and not stats.conversations_done else 0


def cmd_list(s: Settings, args) -> int:
    store = _store(s)
    try:
        rows = store.candidates(args.status, args.tag, args.origin, args.limit)
        for r in rows:
            tags = ",".join(json.loads(r["tags"]))
            print(f"{r['id']:>6}  {r['status']:<9} {r['memory_type']:<10} {r['content'][:110]}  [{tags}]")
        counts = store.counts()
    finally:
        store.close()
    print("\n" + "  ".join(f"{k}: {counts.get(k, 0)}" for k in STATUSES))
    return 0


def cmd_export(s: Settings, args) -> int:
    store = _store(s)
    try:
        rows = store.candidates(args.status, args.tag, args.origin)
    finally:
        store.close()
    with open(args.file, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({k: (json.loads(r[k]) if k == "tags" else r[k])
                                for k in ("id", "status", "memory_type", "content", "tags", "origin", "title", "date")},
                               ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} candidates to {args.file}")
    return 0


def _select_ids(store: Store, args, from_status: str) -> list[int]:
    if args.ids:
        return args.ids
    if not (args.all or args.tag or args.origin):
        raise SystemExit("give candidate ids, or --all, --tag or --origin")
    return [r["id"] for r in store.candidates(from_status, args.tag, args.origin)]


def cmd_set_status(status: str):
    def run(s: Settings, args) -> int:
        store = _store(s)
        try:
            ids = _select_ids(store, args, args.from_status)
            n = store.set_status(ids, status)
        finally:
            store.close()
        print(f"{status}: {n}")
        return 0
    return run


def cmd_load(s: Settings, args) -> int:
    store = _store(s)
    try:
        stats = run_load(s, store, _destination(s), dry_run=args.dry_run, extra_tags=args.tag or [],
                         progress=_print_progress)
    except PermissionError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    except ConnectionError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 1 if stats.failed else 0


def cmd_errors(s: Settings, args) -> int:
    store = _store(s)
    try:
        rows = store.errors()
    finally:
        store.close()
    for r in rows:
        print(f"{r['processed_at']}  {r['title'] or r['key']}\n    {r['error']}")
    print(f"{len(rows)} failed; they are retried on the next extract")
    return 0


def cmd_serve(s: Settings, args) -> int:
    try:
        import uvicorn

        from .web.app import create_app
    except ImportError:
        print('The web interface needs extra packages: pip install "memory-ingest[web]"', file=sys.stderr)
        return 1
    import os
    if args.import_dir:
        os.environ["MEMORY_INGEST_IMPORT_DIR"] = args.import_dir
    if args.db:
        os.environ["MEMORY_INGEST_DB"] = args.db
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        if not os.environ.get("MEMORY_INGEST_UI_TOKEN"):
            print("warning: listening beyond this machine without MEMORY_INGEST_UI_TOKEN set; "
                  "anyone who can reach this port can use it", file=sys.stderr)
        if not os.environ.get("MEMORY_INGEST_ALLOWED_HOSTS"):
            print("note: only requests to localhost are answered; to open it by another name, "
                  "set MEMORY_INGEST_ALLOWED_HOSTS", file=sys.stderr)
    print(f"memory-ingest web interface on http://{args.host}:{args.port}")
    if args.reload:
        # Development: restart when the code changes. Uvicorn needs an import string for that,
        # so settings travel through the environment.
        if args.config:
            os.environ["MEMORY_INGEST_CONFIG"] = args.config
        from pathlib import Path
        uvicorn.run("memory_ingest.web.app:create_app", factory=True, host=args.host, port=args.port,
                    reload=True, reload_dirs=[str(Path(__file__).parent)], log_level="info")
    else:
        uvicorn.run(create_app(args.config), host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="memory-ingest", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="TOML config file (default: ./memory-ingest.toml if present)")
    ap.add_argument("--db", help="state database (default: ./memory-ingest.db)")
    ap.add_argument("--version", action="version", version=f"memory-ingest {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="test the LLM and memory store connections").set_defaults(func=cmd_check)

    ex = sub.add_parser("extract", help="propose memories from an export")
    ex.add_argument("path", help="unzipped export folder, conversations.json, or a Claude Code projects folder")
    ex.add_argument("--source-type", default="auto", choices=["auto", *BY_NAME])
    ex.add_argument("--limit", type=int, help="process at most N new conversations")
    ex.add_argument("--subject", help="whose memories these are, e.g. your first name")
    ex.add_argument("--model", help="LLM model id")
    ex.add_argument("--notes-only", action="store_true", help="only import saved memories, no LLM")
    ex.add_argument("--skip-notes", action="store_true", help="skip saved memories")
    ex.add_argument("--auto-approve", action="store_true", help="skip review: mark new candidates approved")
    ex.set_defaults(func=cmd_extract)

    ls = sub.add_parser("list", help="show candidates")
    ls.add_argument("--status", choices=STATUSES)
    ls.add_argument("--tag")
    ls.add_argument("--origin", help="origin prefix, e.g. claude-export:conversation")
    ls.add_argument("--limit", type=int, default=50)
    ls.set_defaults(func=cmd_list)

    exp = sub.add_parser("export", help="write candidates to a JSONL file")
    exp.add_argument("file")
    exp.add_argument("--status", choices=STATUSES)
    exp.add_argument("--tag")
    exp.add_argument("--origin")
    exp.set_defaults(func=cmd_export)

    for name, status, default_from in (("approve", "approved", "pending"), ("reject", "rejected", "pending")):
        p = sub.add_parser(name, help=f"mark candidates {status}")
        p.add_argument("ids", nargs="*", type=int)
        p.add_argument("--all", action="store_true", help=f"every {default_from} candidate (see --from-status)")
        p.add_argument("--tag")
        p.add_argument("--origin")
        p.add_argument("--from-status", default=default_from, choices=STATUSES,
                       help=f"which candidates --all/--tag/--origin select (default {default_from})")
        p.set_defaults(func=cmd_set_status(status))

    ld = sub.add_parser("load", help="write approved candidates to the memory store")
    ld.add_argument("--dry-run", action="store_true")
    ld.add_argument("--tag", action="append", help="extra tag for every memory (repeatable)")
    ld.set_defaults(func=cmd_load)

    sub.add_parser("errors", help="list conversations that failed").set_defaults(func=cmd_errors)

    sv = sub.add_parser("serve", help="start the web interface")
    sv.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 (this machine only)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--import-dir", help="folder whose exports the UI can pick (default: current folder)")
    sv.add_argument("--reload", action="store_true", help="development: restart when the code changes")
    sv.set_defaults(func=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings(args.config)
    if args.db:
        settings.db = args.db
    return args.func(settings, args)


if __name__ == "__main__":
    sys.exit(main())
