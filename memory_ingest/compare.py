"""Compare models and prompts: run several variants over the same sample of conversations
and keep the results apart from the review queue until one is adopted.

A variant is a set of setting overrides on top of the current settings, for example
{"llm.model": "qwen3-32b"} or {"extraction.prompt": "..."}. Results are stored per
variant and conversation, so a stopped comparison resumes where it left off.
"""
from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from typing import Any

from .config import EDITABLE, SECRETS, Settings, get_value, set_value, settings_problem
from .llm import LLMClient
from .models import Candidate, Conversation
from .pipeline import DEFAULT_PROMPT, build_prompt, extract_candidates, transcript
from .pipeline.continuation import message_hashes
from .sources import Source
from .store import Store, now

STRATEGIES = {
    "spread": "evenly spread across the whole history",
    "random": "random (repeatable with the same seed)",
    "recent": "the most recent",
    "longest": "the longest (tests chunking)",
}
#: Settings a variant may override.
VARIANT_KEYS = ("llm.base_url", "llm.api_key", "llm.model", "llm.temperature", "llm.max_tokens",
                "extraction.max_memories", "extraction.prompt", "extraction.chunk_chars",
                "extraction.overlap_chars")
MATCH_THRESHOLD = 0.5  # word-overlap (Jaccard) at which two memories count as saying the same thing

Progress = Callable[[dict], None]


# --------------------------------------------------------------------------- sampling

def choose_sample(convs: list[Conversation], size: int, strategy: str = "spread", *,
                  min_chars: int = 1000, seed: int = 0) -> list[Conversation]:
    """Pick `size` conversations. Very short ones are skipped: every variant would find
    nothing in them, which says little about the variants."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown sampling strategy {strategy!r}; choose from {', '.join(STRATEGIES)}")
    pool = sorted((c for c in convs if len(transcript(c)) >= min_chars), key=lambda c: c.created_at)
    if len(pool) <= size:
        return pool
    if strategy == "recent":
        return pool[-size:]
    if strategy == "longest":
        return sorted(pool, key=lambda c: len(transcript(c)), reverse=True)[:size]
    if strategy == "random":
        return sorted(random.Random(seed).sample(pool, size), key=lambda c: c.created_at)
    step = (len(pool) - 1) / (size - 1) if size > 1 else 0
    return [pool[round(i * step)] for i in range(size)]


# --------------------------------------------------------------------------- persistence

def clean_overrides(overrides: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in (overrides or {}).items():
        if k not in VARIANT_KEYS:
            raise ValueError(f"a variant cannot set {k}; allowed: {', '.join(VARIANT_KEYS)}")
        if v is None or v == "":
            continue  # empty means "same as current settings"
        kind = EDITABLE[k]
        try:
            out[k] = kind(v) if kind is not bool else bool(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k}: invalid value {v!r}") from None
    return out


def snapshot(s: Settings) -> dict[str, Any]:
    """Every setting that shapes extraction, as it is now: stored with a comparison so a
    resumed run uses exactly what the first half used, whatever Settings say by then.
    API keys are left out (they do not change results); the prompt is stored as text, even
    when it comes from a file or the built-in default."""
    snap = {k: get_value(s, k) for k in EDITABLE
            if k.split(".")[0] in ("llm", "extraction") and k not in SECRETS}
    x = s.extraction
    if not (x.prompt or "").strip():
        snap["extraction.prompt"] = (open(x.prompt_file, encoding="utf-8").read() if x.prompt_file
                                     else DEFAULT_PROMPT)
    return snap


def variant_settings(current: Settings, variant: dict) -> Settings:
    """What a variant runs with: the snapshot taken at creation (if any) on top of the
    current settings (for API keys), then the variant's own overrides."""
    s = deepcopy(current)
    for k, v in (variant.get("settings") or {}).items():
        if k in EDITABLE and k not in SECRETS:
            set_value(s, k, v)
    s.extraction.prompt_file = ""  # the snapshot holds the prompt text itself
    return apply_overrides(s, variant["overrides"])


def apply_overrides(base: Settings, overrides: dict[str, Any]) -> Settings:
    s = deepcopy(base)
    for k, v in overrides.items():
        set_value(s, k, v)
    return s


def create_experiment(store: Store, name: str, source: Source, sample: list[Conversation],
                      variants: list[dict], params: dict, base: Settings | None = None) -> int:
    """`base` is the current settings; they are snapshotted with every variant."""
    if len(variants) < 2:
        raise ValueError("a comparison needs at least two variants")
    if not sample:
        raise ValueError("no conversations long enough to sample; lower the minimum length")
    labels = [v.get("label", "").strip() or chr(ord("A") + i) for i, v in enumerate(variants)]
    if len(set(labels)) != len(labels):
        raise ValueError("variant labels must be different")
    cleaned = [clean_overrides(v.get("overrides") or {}) for v in variants]
    snap = json.dumps(snapshot(base)) if base is not None else None
    cur = store.db.execute(
        "INSERT INTO experiments (name, source_path, source_type, sample, params, created_at) VALUES (?,?,?,?,?,?)",
        (name or f"Comparison {now()[:16].replace('T', ' ')}", str(source.path), source.name,
         json.dumps([c.id for c in sample]), json.dumps(params), now()))
    exp_id = cur.lastrowid
    for i, (label, ov) in enumerate(zip(labels, cleaned, strict=True)):
        store.db.execute("INSERT INTO variants (experiment_id, position, label, overrides, settings) "
                         "VALUES (?,?,?,?,?)", (exp_id, i, label, json.dumps(ov), snap))
    store.db.commit()
    return exp_id


def list_experiments(store: Store) -> list[dict]:
    rows = store.db.execute(
        "SELECT e.*, (SELECT COUNT(*) FROM variants v WHERE v.experiment_id=e.id) n_variants, "
        "(SELECT COUNT(*) FROM experiment_results r JOIN variants v ON r.variant_id=v.id "
        " WHERE v.experiment_id=e.id) n_results FROM experiments e ORDER BY e.id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["sample"] = json.loads(d["sample"])
        d["params"] = json.loads(d["params"])
        d["expected"] = len(d["sample"]) * d["n_variants"]
        out.append(d)
    return out


def get_variants(store: Store, exp_id: int, *, redact: bool = True) -> list[dict]:
    out = []
    for r in store.db.execute("SELECT * FROM variants WHERE experiment_id=? ORDER BY position", (exp_id,)):
        d = dict(r)
        ov = json.loads(d["overrides"])
        d["settings"] = json.loads(d["settings"]) if d.get("settings") else None
        if redact:
            d["api_key_set"] = bool(ov.get("llm.api_key"))
            ov = {k: v for k, v in ov.items() if k not in SECRETS}
        d["overrides"] = ov
        out.append(d)
    return out


def get_experiment(store: Store, exp_id: int) -> dict | None:
    row = store.db.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
    if not row:
        return None
    exp = dict(row)
    exp["sample"] = json.loads(exp["sample"])
    exp["params"] = json.loads(exp["params"])
    exp["variants"] = get_variants(store, exp_id)
    results: dict[str, dict[int, dict]] = {}
    meta: dict[str, dict] = {}
    for r in store.db.execute(
            "SELECT r.* FROM experiment_results r JOIN variants v ON r.variant_id=v.id WHERE v.experiment_id=?",
            (exp_id,)):
        d = dict(r)
        d["memories"] = json.loads(d["memories"])
        results.setdefault(d["conversation_id"], {})[d["variant_id"]] = d
        meta.setdefault(d["conversation_id"], {"title": d["title"], "date": d["date"], "chars": d["chars"]})
    mark_unique(results, [v["id"] for v in exp["variants"]])
    exp["conversations"] = [
        {"id": cid, **meta.get(cid, {"title": None, "date": None, "chars": None}),
         "results": {str(vid): res for vid, res in results.get(cid, {}).items()}}
        for cid in exp["sample"]]
    exp["summary"] = summarize(exp)
    return exp


def delete_experiment(store: Store, exp_id: int) -> bool:
    n = store.db.execute("DELETE FROM experiments WHERE id=?", (exp_id,)).rowcount
    store.db.commit()
    return n == 1


def rate(store: Store, result_id: int, index: int, rating: str | None, exp_id: int | None = None) -> dict:
    """Mark one memory keep or drop. With `exp_id`, the result must belong to that comparison."""
    if rating not in (None, "keep", "drop"):
        raise ValueError("rating must be keep, drop or null")
    row = store.db.execute(
        "SELECT r.memories FROM experiment_results r JOIN variants v ON r.variant_id = v.id "
        "WHERE r.id=? AND (? IS NULL OR v.experiment_id=?)", (result_id, exp_id, exp_id)).fetchone()
    if not row:
        raise KeyError(result_id)
    mems = json.loads(row["memories"])
    if not 0 <= index < len(mems):
        raise IndexError(index)
    if rating is None:
        mems[index].pop("rating", None)
    else:
        mems[index]["rating"] = rating
    store.db.execute("UPDATE experiment_results SET memories=? WHERE id=?", (json.dumps(mems), result_id))
    store.db.commit()
    return mems[index]


# --------------------------------------------------------------------------- scoring

_STOP = set("a an the and or of to in on for with at by from is are was were be been his her their its "
            "this that these those it as into about over under than then so not no".split())


# Scripts written without spaces between words: Chinese, Japanese kana, Korean, Thai, Lao, Khmer.
_UNSPACED = re.compile("[\u0e00-\u0eff\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf"
                       "\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]+")


def words(text: str) -> set[str]:
    """Comparable units of a memory: words in any script (\\w is Unicode-aware), and for
    scripts without spaces, overlapping character pairs."""
    text = re.sub(r"^\[\d{4}-\d{2}-\d{2}\]\s*", "", text.lower())
    out = set()
    for run in _UNSPACED.findall(text):
        if len(run) == 1:
            out.add(run)
        else:
            out.update(run[i:i + 2] for i in range(len(run) - 1))
    text = _UNSPACED.sub(" ", text)
    for w in re.findall(r"[^\W_][\w.+#'-]*", text):
        w = w.rstrip(".-'")  # "backups." -> "backups"
        if w not in _STOP and len(w) > 1:
            out.add(w)
    return out


def similarity(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def mark_unique(results: dict[str, dict[int, dict]], variant_ids: list[int]) -> None:
    """Flag each memory that no other variant found something similar to, in the same
    conversation. Unique memories are where variants really differ."""
    for per_variant in results.values():
        for vid, res in per_variant.items():
            others = [m["content"] for ov, r in per_variant.items() if ov != vid for m in r["memories"]]
            for m in res["memories"]:
                m["unique"] = not any(similarity(m["content"], o) >= MATCH_THRESHOLD for o in others)


def summarize(exp: dict) -> list[dict]:
    rows = []
    for v in exp["variants"]:
        res = [c["results"].get(str(v["id"])) for c in exp["conversations"]]
        done = [r for r in res if r and not r["error"]]
        mems = [m for r in done for m in r["memories"]]
        rated = [m for m in mems if m.get("rating")]
        kept = sum(1 for m in rated if m["rating"] == "keep")
        secs = [r["seconds"] for r in done if r["seconds"] is not None]
        rows.append({
            "variant_id": v["id"], "label": v["label"],
            "conversations": len(exp["conversations"]), "done": len(done),
            "failed": sum(1 for r in res if r and r["error"]),
            "memories": len(mems),
            "per_conversation": round(len(mems) / len(done), 1) if done else None,
            "unique": sum(1 for m in mems if m.get("unique")),
            "avg_chars": round(sum(len(m["content"]) for m in mems) / len(mems)) if mems else None,
            "seconds": round(sum(secs), 1) if secs else None,
            "avg_seconds": round(sum(secs) / len(secs), 1) if secs else None,
            "prompt_tokens": sum(r["prompt_tokens"] or 0 for r in done),
            "completion_tokens": sum(r["completion_tokens"] or 0 for r in done),
            "rated": len(rated), "kept": kept,
            "keep_rate": round(kept / len(rated), 2) if rated else None,
        })
    return rows


# --------------------------------------------------------------------------- running

def run_experiment(base: Settings, store: Store, exp_id: int, source: Source, *,
                   llm_factory: Callable[[Settings], LLMClient],
                   progress: Progress = lambda e: None, should_stop: Callable[[], bool] = lambda: False,
                   retry_failed: bool = True) -> dict:
    """Run every variant over the sample, skipping results that already exist (and, unless
    `retry_failed` is false, retrying ones that failed)."""
    exp = store.db.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
    if not exp:
        raise KeyError(exp_id)
    sample_ids = json.loads(exp["sample"])
    wanted = set(sample_ids)  # built once: an export can hold thousands of conversations
    convs = {c.id: c for c in source.conversations() if c.id in wanted}
    missing = [cid for cid in sample_ids if cid not in convs]
    variants = get_variants(store, exp_id, redact=False)

    plan = []
    for v in variants:
        have = {r["conversation_id"]: r["error"] for r in store.db.execute(
            "SELECT conversation_id, error FROM experiment_results WHERE variant_id=?", (v["id"],))}
        todo = [cid for cid in sample_ids if cid in convs and (cid not in have or (retry_failed and have[cid]))]
        plan.append((v, todo))
    total = sum(len(t) for _, t in plan)
    progress({"event": "start", "todo": total, "variants": len(variants), "missing": len(missing)})

    i = 0
    stats = {"results": 0, "failed": 0, "missing_conversations": len(missing), "stopped": False}
    for v, todo in plan:
        if not todo:
            continue
        s = variant_settings(base, v)
        x = s.extraction
        try:
            system = build_prompt(x.subject, x.max_memories, x.prompt_file or None, x.prompt or None)
            llm = llm_factory(s)
        except Exception as e:
            # This variant cannot run at all (bad prompt, model unreachable): record it on every
            # conversation so the comparison shows why, and move on to the next variant.
            for cid in todo:
                i += 1
                _save(store, v["id"], convs[cid], [], f"variant could not start: {e}", None, 0, 0)
                stats["failed"] += 1
            progress({"event": "variant_failed", "index": i, "todo": total, "label": v["label"], "error": str(e)})
            continue
        progress({"event": "variant", "label": v["label"], "model": getattr(llm, "model", None)})
        for cid in todo:
            if should_stop():
                stats["stopped"] = True
                progress({"event": "done", "stats": stats})
                return stats
            i += 1
            conv = convs[cid]
            p0, c0 = getattr(llm, "prompt_tokens", 0), getattr(llm, "completion_tokens", 0)
            started = time.time()
            try:
                cands = extract_candidates(conv, llm, system, chunk_chars=x.chunk_chars,
                                           overlap_chars=x.overlap_chars, date_prefix=x.date_prefix)
                error = None
            except Exception as e:
                cands, error = [], str(e) or type(e).__name__
            secs = round(time.time() - started, 2)
            _save(store, v["id"], conv, cands, error, secs,
                  getattr(llm, "prompt_tokens", 0) - p0, getattr(llm, "completion_tokens", 0) - c0)
            stats["failed" if error else "results"] += 1
            progress({"event": "compare_result", "index": i, "todo": total, "label": v["label"],
                      "title": conv.title, "candidates": len(cands), "seconds": secs, "error": error})
    progress({"event": "done", "stats": stats})
    return stats


def _save(store: Store, variant_id: int, conv: Conversation, cands: list[Candidate], error: str | None,
          seconds: float | None, prompt_tokens: int, completion_tokens: int) -> None:
    store.db.execute(
        "INSERT INTO experiment_results (variant_id, conversation_id, conversation_key, conversation_ref, "
        "message_hashes, title, date, chars, memories, error, seconds, prompt_tokens, completion_tokens, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(variant_id, conversation_id) DO UPDATE SET memories=excluded.memories, error=excluded.error, "
        "seconds=excluded.seconds, prompt_tokens=excluded.prompt_tokens, completion_tokens=excluded.completion_tokens, "
        "conversation_key=excluded.conversation_key, conversation_ref=excluded.conversation_ref, "
        "message_hashes=excluded.message_hashes, created_at=excluded.created_at",
        (variant_id, conv.id, conv.key, conv.ref, json.dumps(message_hashes(conv.messages)), conv.title, conv.date,
         len(transcript(conv)),
         json.dumps([asdict(c) for c in cands]), error, seconds, prompt_tokens, completion_tokens, now()))
    store.db.commit()


# --------------------------------------------------------------------------- adopting a winner

def adopt(store: Store, exp_id: int, variant_id: int, *, settings: bool = True, results: bool = False,
          locked: set[str] | None = None, current: Settings | None = None) -> dict:
    """Make a variant the default. `settings` saves its overrides as the current settings
    (except ones set by environment variables); `results` moves its memories into the review
    queue and marks those conversations processed, so they are not extracted again."""
    v = store.db.execute("SELECT * FROM variants WHERE id=? AND experiment_id=?", (variant_id, exp_id)).fetchone()
    if not v:
        raise KeyError(variant_id)
    out = {"settings_saved": [], "settings_skipped": [], "candidates_added": 0, "conversations_marked": 0}
    if settings:
        ov = json.loads(v["overrides"])
        save = {k: val for k, val in ov.items() if k not in (locked or set())}
        out["settings_skipped"] = sorted(set(ov) - set(save))
        if current is not None:
            # These overrides were checked against the settings of the day the comparison was
            # made. Check them again against today's, so adopting cannot leave extraction broken.
            problem = settings_problem(apply_overrides(current, save))
            if problem:
                raise ValueError(f"adopting {v['label']} would leave settings that cannot work: {problem}. "
                                 "Change Settings first, or run a new comparison.")
        store.save_settings(save)
        out["settings_saved"] = sorted(k for k in save if k not in SECRETS) + (
            ["(API key)"] if any(k in SECRETS for k in save) else [])
    if results:
        exp = store.db.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone()
        run_id = store.start_run(exp["source_path"], exp["source_type"], f"comparison: {v['label']}")
        for r in store.db.execute("SELECT * FROM experiment_results WHERE variant_id=? AND error IS NULL",
                                  (variant_id,)).fetchall():
            if store.is_done(r["conversation_key"]):
                continue  # already extracted in a normal run; don't queue a second copy
            mems = json.loads(r["memories"])
            keep = [m for m in mems if m.get("rating") != "drop"]
            cands = [Candidate(**{k: m[k] for k in ("content", "memory_type", "tags", "origin", "title", "date")})
                     for m in keep]
            n = store.add_candidates(cands, run_id, r["conversation_key"])
            store.mark(r["conversation_key"], run_id, r["title"], "done", n)
            if r["conversation_ref"] and r["message_hashes"]:
                old = store.done_hashes(r["conversation_ref"]) or []
                new = json.loads(r["message_hashes"])
                if len(new) >= len(old):  # don't step back to an older version of it
                    store.set_done(r["conversation_ref"], new)
            out["candidates_added"] += n
            out["conversations_marked"] += 1
        store.finish_run(run_id, {"candidates_added": out["candidates_added"],
                                  "conversations_done": out["conversations_marked"], "from_comparison": exp_id})
    store.db.execute("UPDATE variants SET adopted_at=? WHERE id=?", (now(), variant_id))
    store.db.commit()
    return out


# --------------------------------------------------------------------------- command line support

#: Short names accepted in `--variant key=value,...` on the command line.
CLI_KEYS = {"model": "llm.model", "base_url": "llm.base_url", "url": "llm.base_url",
            "temperature": "llm.temperature", "max_tokens": "llm.max_tokens",
            "max_memories": "extraction.max_memories", "chunk_chars": "extraction.chunk_chars",
            "overlap_chars": "extraction.overlap_chars"}


def parse_variant(spec: str) -> dict:
    """`label=qwen,model=qwen3-32b,prompt_file=p.txt,api_key_env=OPENAI_API_KEY` -> variant.
    API keys are read from the named environment variable so they never sit on the command line."""
    import os
    from pathlib import Path

    label, overrides = "", {}
    for part in filter(None, (p.strip() for p in spec.split(","))):
        if "=" not in part:
            raise ValueError(f"variant setting {part!r} is not key=value")
        k, v = (x.strip() for x in part.split("=", 1))
        if k == "label":
            label = v
        elif k == "prompt_file":
            overrides["extraction.prompt"] = Path(v).read_text(encoding="utf-8")
        elif k == "api_key_env":
            if not os.environ.get(v):
                raise ValueError(f"environment variable {v} is not set")
            overrides["llm.api_key"] = os.environ[v]
        elif k in CLI_KEYS:
            overrides[CLI_KEYS[k]] = v
        else:
            raise ValueError(f"unknown variant setting {k!r}; use label, prompt_file, api_key_env or "
                             + ", ".join(CLI_KEYS))
    return {"label": label, "overrides": overrides}


def markdown_report(exp: dict) -> str:
    lines = [f"# {exp['name']}", "",
             f"{len(exp['sample'])} conversations from `{exp['source_path']}`, "
             f"{STRATEGIES.get(exp['params'].get('strategy'), '')}.", "",
             "| Variant | Memories | Per conversation | Only here | Avg length | Seconds | Tokens in / out "
             "| Failed | Keep rate |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for s in exp["summary"]:
        keep = f"{round(s['keep_rate'] * 100)}% of {s['rated']}" if s["keep_rate"] is not None else "–"
        lines.append(f"| {s['label']} | {s['memories']} | {s['per_conversation'] or '–'} | {s['unique']} | "
                     f"{s['avg_chars'] or '–'} | {s['seconds'] or '–'} | {s['prompt_tokens']} / "
                     f"{s['completion_tokens']} | {s['failed']} | {keep} |")
    lines += ["", "Variants:", ""]
    for v in exp["variants"]:
        ov = ", ".join(f"{k}={'(custom prompt)' if k == 'extraction.prompt' else v2}"
                       for k, v2 in v["overrides"].items())
        key = " + own API key" if v.get("api_key_set") else ""
        lines.append(f"- **{v['label']}**: {ov or 'current settings'}{key}")
    for c in exp["conversations"]:
        lines += ["", f"## {c['title'] or c['id']} ({c['date'] or 'no date'})"]
        for v in exp["variants"]:
            r = c["results"].get(str(v["id"]))
            lines.append(f"\n**{v['label']}**" + (f" ({r['seconds']}s)" if r and r.get("seconds") else ""))
            if not r:
                lines.append("- not run")
            elif r["error"]:
                lines.append(f"- error: {r['error']}")
            elif not r["memories"]:
                lines.append("- (no memories)")
            for m in (r or {}).get("memories") or []:
                lines.append(f"- {m['content']}{' *(only here)*' if m.get('unique') else ''}")
    return "\n".join(lines) + "\n"
