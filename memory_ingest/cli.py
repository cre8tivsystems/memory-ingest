"""memory-ingest command line.

  memory-ingest check                      test the LLM and memory store connections
  memory-ingest extract PATH [--limit N]   propose memories from an export (resumable)
  memory-ingest list [--status pending]    show the review queue
  memory-ingest export FILE                write the queue to JSONL for review in an editor
  memory-ingest approve --all | IDS...     approve candidates (also: --tag, --origin)
  memory-ingest reject IDS...              reject candidates
  memory-ingest load [--dry-run]           write approved candidates to the memory store
  memory-ingest errors                     conversations that failed and will be retried
  memory-ingest compare PATH --variant ... compare models or prompts on a sample of conversations
  memory-ingest serve                      start the web interface (pip install "memory-ingest[web]")

On each computer whose Claude Code sessions should reach a memory-ingest server:
  memory-ingest agent setup --url URL --token TOKEN   save the server, add the Claude Code hook
  memory-ingest push [--all] [--dry-run]              send sessions that changed (--all: every one)
  memory-ingest agent status | uninstall              check, or remove the hook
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


def cmd_compare(s: Settings, args) -> int:
    from . import compare as cmp
    from .jobs import _default_llm

    store = _store(s)
    try:
        if args.list:
            for e in cmp.list_experiments(store):
                print(f"{e['id']:>4}  {e['created_at'][:16]}  {e['n_results']}/{e['expected']}  {e['name']}")
            return 0
        if args.resume or args.show:
            exp_id = args.resume or args.show
            exp = cmp.get_experiment(store, exp_id)
            if not exp:
                print(f"no comparison {exp_id}", file=sys.stderr)
                return 1
            # --show works from saved results alone, even after the export is moved or deleted.
            source = open_source(exp["source_path"], exp["source_type"]) if args.resume else None
        else:
            if not args.path or len(args.variant or []) < 2:
                print("give an export PATH and at least two --variant options (or --resume/--show/--list)",
                      file=sys.stderr)
                return 2
            source = open_source(args.path, args.source_type)
            variants = [cmp.parse_variant(v) for v in args.variant]
            sample = cmp.choose_sample(list(source.conversations()), args.sample, args.strategy,
                                       min_chars=args.min_chars, seed=args.seed)
            exp_id = cmp.create_experiment(store, args.name or "", source, sample, variants,
                                           {"strategy": args.strategy, "size": args.sample,
                                            "min_chars": args.min_chars, "seed": args.seed}, base=s)
            print(f"comparison {exp_id}: {len(sample)} conversations, {len(variants)} variants")
        if not args.show:
            def progress(ev):
                if ev["event"] == "variant":
                    print(f"variant {ev['label']}" + (f" ({ev['model']})" if ev.get("model") else ""))
                elif ev["event"] == "variant_failed":
                    print(f"variant {ev['label']} could not start: {ev['error']}", file=sys.stderr)
                elif ev["event"] == "compare_result":
                    status = (f"FAILED: {ev['error']}" if ev["error"]
                              else f"{ev['candidates']:2d} memories {ev['seconds']:6.1f}s")
                    print(f"  [{ev['index']}/{ev['todo']}] {status}  {ev['title'] or '(untitled)'}")
            cmp.run_experiment(s, store, exp_id, source, llm_factory=_default_llm, progress=progress)
        exp = cmp.get_experiment(store, exp_id)
    except (ValueError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        store.close()
    print()
    print(f"{'variant':<14}{'memories':>9}{'per conv':>9}{'only here':>10}{'avg chars':>10}{'seconds':>9}{'failed':>8}")
    for r in exp["summary"]:
        print(f"{r['label'][:13]:<14}{r['memories']:>9}{r['per_conversation'] or '-':>9}{r['unique']:>10}"
              f"{r['avg_chars'] or '-':>10}{r['seconds'] or '-':>9}{r['failed']:>8}")
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(cmp.markdown_report(exp))
        print(f"\nside-by-side report written to {args.report}")
    print(f"\nopen it in the web interface under Compare, or: memory-ingest compare --show {exp_id} --report r.md")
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


def cmd_push(args) -> int:
    from . import agent

    if args.hook:
        agent.run_hook(sys.stdin.read() if not sys.stdin.isatty() else "")
        return 0  # a hook never fails the session it ends
    echo = None if args.quiet else print
    res = agent.push(agent.load_config(), everything=args.all, dry_run=args.dry_run, echo=echo)
    if args.quiet:
        return 0
    if res.skipped_lock:
        print("another push is running; it will pick up these changes")
    elif args.dry_run:
        print(f"{res.sent} of {res.looked_at} session{'' if res.looked_at == 1 else 's'} would be sent")
    elif not res.error or res.sent or res.queued:
        n = res.looked_at
        print(f"{n} session{'' if n == 1 else 's'} looked at: {res.sent} sent, {res.unchanged} already on the "
              f"server, {res.rejected} rejected, {res.queued} queued"
              + (f", {res.flushed} delivered from the queue" if res.flushed else ""))
    if res.error:
        print(res.error, file=sys.stderr)
        return 1
    return 0


def cmd_agent(args) -> int:
    from . import agent

    if args.action == "setup":
        cfg = agent.load_config()
        previous = cfg.url
        cfg.url = (args.url or cfg.url).rstrip("/")
        cfg.token = args.token or cfg.token
        if args.projects:
            cfg.projects_dir = args.projects
        for h in args.header or []:
            name, sep, value = h.partition(":")
            if not sep or not name.strip():
                print(f"--header needs Name: value, got {h!r}", file=sys.stderr)
                return 2
            cfg.headers[name.strip()] = value.strip()
        if not cfg.url or not cfg.token:
            print("give --url and --token (Settings > Devices on the server makes a token)", file=sys.stderr)
            return 2
        try:
            who = agent.ping(cfg)
        except (ConnectionError, agent.ServerError) as e:
            print(f"cannot use the server: {e}", file=sys.stderr)
            print("nothing was saved. Check the address (localhost only works on the server itself) "
                  "and the token.", file=sys.stderr)
            return 1
        path = agent.save_config(cfg)
        print(f"connected: the server knows this computer as {who.get('device')!r}; settings saved to {path}")
        if previous and previous.lower() != cfg.url.lower():
            print(f"this is a different server from before ({previous}): the next push sends it every session")
        if not args.no_hook:
            try:
                what = agent.install_hook()
            except ValueError as e:
                print(f"hook not installed: {e}", file=sys.stderr)
                return 1
            print(f"Claude Code hook {what} in {agent.settings_file()}: sessions are sent when they end")
        print("to send the sessions already on this computer: memory-ingest push --all")
        return 0
    if args.action == "status":
        for k, v in agent.status(agent.load_config()).items():
            print(f"{k:15} {v}")
        return 0
    if args.action == "uninstall":
        removed = agent.uninstall_hook()
        print("Claude Code hook removed" if removed else "no memory-ingest hook was installed")
        print(f"settings and queue are kept in {agent.agent_home()}; delete that folder to remove them too")
        return 0
    return 2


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

    cp = sub.add_parser("compare", help="compare models or prompts on a sample of conversations",
                        description="Run variants over the same conversations. A variant is comma-separated "
                                    "settings: label=, model=, base_url=, temperature=, max_memories=, "
                                    "prompt_file=, api_key_env= (the NAME of an environment variable).",
                        epilog="example: memory-ingest compare ~/exports/claude --sample 5 "
                               "--variant label=qwen,model=qwen3-32b --variant label=gemma,model=gemma-3-27b")
    cp.add_argument("path", nargs="?", help="export to sample from")
    cp.add_argument("--variant", action="append", help="one variant; repeat for each (at least two)")
    cp.add_argument("--sample", type=int, default=5, help="number of conversations (default 5)")
    cp.add_argument("--strategy", default="spread", choices=["spread", "random", "recent", "longest"])
    cp.add_argument("--min-chars", type=int, default=1000, help="skip shorter conversations (default 1000)")
    cp.add_argument("--seed", type=int, default=0, help="for --strategy random")
    cp.add_argument("--source-type", default="auto", choices=["auto", *BY_NAME])
    cp.add_argument("--name")
    cp.add_argument("--report", help="write a side-by-side Markdown report to this file")
    cp.add_argument("--resume", type=int, metavar="ID", help="finish a stopped comparison and retry failures")
    cp.add_argument("--show", type=int, metavar="ID", help="print a finished comparison's summary")
    cp.add_argument("--list", action="store_true", help="list comparisons")
    cp.set_defaults(func=cmd_compare)

    sv = sub.add_parser("serve", help="start the web interface")
    sv.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 (this machine only)")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--import-dir", help="folder whose exports the UI can pick (default: current folder)")
    sv.add_argument("--reload", action="store_true", help="development: restart when the code changes")
    sv.set_defaults(func=cmd_serve)

    pu = sub.add_parser("push", help="send this computer's Claude Code sessions to a memory-ingest server")
    pu.add_argument("--all", action="store_true", help="look at every session, not only those changed since "
                                                       "the last push (sessions already sent are skipped)")
    pu.add_argument("--dry-run", action="store_true", help="list what would be sent; send nothing")
    pu.add_argument("--quiet", action="store_true", help="print nothing (problems go to the agent log)")
    pu.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)  # run by the Claude Code hook
    pu.set_defaults(func=cmd_push, agent=True)

    ag = sub.add_parser("agent", help="set up this computer to send its sessions (see push)")
    ag.add_argument("action", choices=["setup", "status", "uninstall"])
    ag.add_argument("--url", help="the memory-ingest server, e.g. http://192.168.1.20:8765")
    ag.add_argument("--token", help="a device token from Settings > Devices on the server")
    ag.add_argument("--header", action="append", help='extra HTTP header, "Name: value" (repeatable), '
                                                      "e.g. a Cloudflare Access service token")
    ag.add_argument("--projects", help="Claude Code projects folder (default ~/.claude/projects)")
    ag.add_argument("--no-hook", action="store_true", help="don't add the Claude Code SessionEnd hook")
    ag.set_defaults(func=cmd_agent, agent=True)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "agent", False):
        # The agent has its own settings, and the hook runs in whatever folder a session was in,
        # where a memory-ingest.toml (or a broken one) is not ours to read.
        return args.func(args)
    settings = load_settings(args.config)
    if args.db:
        settings.db = args.db
    return args.func(settings, args)


if __name__ == "__main__":
    sys.exit(main())
