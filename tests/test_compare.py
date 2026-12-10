import pytest

from memory_ingest import compare as cmp
from memory_ingest.models import Conversation, Message
from memory_ingest.sources import open_source
from memory_ingest.store import Store

from .conftest import FIXTURES, FakeLLM

NAS_A = [
    {"content": "Alex bought a QNAP TS-464 for home backups.", "type": "decision", "tags": ["home-lab"]},
    {"content": "Alex keeps backups on the NAS nightly.", "type": "fact", "tags": ["home-lab"]},
]
NAS_B = [
    {"content": "Alex bought the QNAP TS-464 NAS for home backups.", "type": "decision", "tags": ["nas"]},
    {"content": "Alex considered Synology but chose QNAP for container support.", "type": "decision"},
]


def factory(by_model, fail_model=None):
    """llm_factory that returns a different fake model per variant's llm.model."""
    made = {}

    def make(s):
        if s.llm.model == fail_model:
            raise ConnectionError(f"{fail_model} is offline")
        llm = made.setdefault(s.llm.model, FakeLLM(by_model.get(s.llm.model, {})))
        llm.model = s.llm.model
        return llm

    make.made = made
    return make


def conv(i: int, chars: int, date: str) -> Conversation:
    return Conversation("t", f"c{i}", f"T{i}", f"{date}T00:00:00Z", f"{date}T00:00:00Z", [Message("user", "x" * chars)])


def test_sampling_strategies():
    convs = [conv(i, 2000 if i != 3 else 10, f"2025-01-{i + 1:02d}") for i in range(10)]
    convs[7].messages[0].text = "y" * 9000
    ids = lambda cs: [c.id for c in cs]  # noqa: E731
    assert ids(cmp.choose_sample(convs, 3, "spread")) == ["c0", "c5", "c9"]  # c3 is too short
    assert ids(cmp.choose_sample(convs, 2, "recent")) == ["c8", "c9"]
    assert ids(cmp.choose_sample(convs, 1, "longest")) == ["c7"]
    r1, r2 = cmp.choose_sample(convs, 4, "random", seed=7), cmp.choose_sample(convs, 4, "random", seed=7)
    assert ids(r1) == ids(r2) and "c3" not in ids(r1)
    assert len(cmp.choose_sample(convs, 50, "spread")) == 9
    assert len(cmp.choose_sample(convs, 50, "spread", min_chars=0)) == 10
    with pytest.raises(ValueError):
        cmp.choose_sample(convs, 2, "best")


def test_similarity_ignores_dates_stopwords_and_punctuation():
    assert cmp.words("Runs node.js, v2.1 and C# at home.") == {"runs", "node.js", "v2.1", "c#", "home"}
    a = "[2025-03-01] Alex bought a QNAP TS-464 for home backups."
    assert cmp.similarity(a, "Alex bought the QNAP TS-464 NAS for home backups.") >= cmp.MATCH_THRESHOLD
    assert cmp.similarity(a, "Alex prefers tea in the morning.") < cmp.MATCH_THRESHOLD


def make_experiment(settings, store, variants=None):
    src = open_source(FIXTURES / "claude_export")
    sample = cmp.choose_sample(list(src.conversations()), 5, "spread", min_chars=0)
    variants = variants or [
        {"label": "qwen", "overrides": {"llm.model": "qwen"}},
        {"label": "gemma", "overrides": {"llm.model": "gemma", "extraction.max_memories": 5}},
    ]
    return cmp.create_experiment(store, "test", src, sample, variants, {"strategy": "spread"}, base=settings), src


def test_run_compare_summarize_rate_and_resume(settings):
    store = Store(settings.db)
    exp_id, src = make_experiment(settings, store)
    make = factory({"qwen": {"Choosing a NAS": NAS_A}, "gemma": {"Choosing a NAS": NAS_B}})
    stats = cmp.run_experiment(settings, store, exp_id, src, llm_factory=make)
    assert stats == {"results": 4, "failed": 0, "missing_conversations": 0, "stopped": False}
    assert "At most 5" in make.made["gemma"].systems[0]  # each variant's own settings
    assert "At most 12" in make.made["qwen"].systems[0]
    exp = cmp.get_experiment(store, exp_id)
    by_label = {s["label"]: s for s in exp["summary"]}
    assert by_label["qwen"]["memories"] == 2 and by_label["gemma"]["memories"] == 2
    # The TS-464 purchase is found by both; the rest is unique to one variant.
    assert by_label["qwen"]["unique"] == 1 and by_label["gemma"]["unique"] == 1
    nas = next(c for c in exp["conversations"] if c["title"] == "Choosing a NAS")
    qwen_id = str(exp["variants"][0]["id"])
    res = nas["results"][qwen_id]
    assert [m["unique"] for m in res["memories"]] == [False, True]

    cmp.rate(store, res["id"], 0, "keep")
    cmp.rate(store, res["id"], 1, "drop")
    s = {x["label"]: x for x in cmp.get_experiment(store, exp_id)["summary"]}
    assert s["qwen"]["rated"] == 2 and s["qwen"]["keep_rate"] == 0.5 and s["gemma"]["keep_rate"] is None
    with pytest.raises(ValueError):
        cmp.rate(store, res["id"], 0, "maybe")

    # Nothing left to do: a second run makes no model calls.
    again = factory({})
    assert cmp.run_experiment(settings, store, exp_id, src, llm_factory=again)["results"] == 0
    assert again.made == {}
    store.close()


def test_stop_resume_and_variant_that_cannot_start(settings):
    store = Store(settings.db)
    exp_id, src = make_experiment(
        settings,
        store,
        [
            {"label": "A", "overrides": {"llm.model": "a"}},
            {"label": "B", "overrides": {"llm.model": "down"}},
        ],
    )
    calls = {"n": 0}

    def stop_after_one():
        calls["n"] += 1
        return calls["n"] > 1

    first = cmp.run_experiment(
        settings, store, exp_id, src, llm_factory=factory({}, "down"), should_stop=stop_after_one
    )
    assert first["stopped"] and first["results"] == 1
    second = cmp.run_experiment(settings, store, exp_id, src, llm_factory=factory({}, "down"))
    assert second["results"] == 1 and second["failed"] == 2  # A finishes; B cannot start
    exp = cmp.get_experiment(store, exp_id)
    b = next(s for s in exp["summary"] if s["label"] == "B")
    assert b["failed"] == 2
    err = next(iter(exp["conversations"]))["results"][str(exp["variants"][1]["id"])]["error"]
    assert "offline" in err
    # Once the model is back, a re-run retries only the failures.
    third = cmp.run_experiment(settings, store, exp_id, src, llm_factory=factory({}))
    assert third["results"] == 2 and third["failed"] == 0
    store.close()


def test_variant_validation(settings):
    store = Store(settings.db)
    with pytest.raises(ValueError, match="at least two"):
        make_experiment(settings, store, [{"label": "only", "overrides": {}}])
    with pytest.raises(ValueError, match="cannot set"):
        make_experiment(settings, store, [{"overrides": {"destination.url": "x"}}, {"overrides": {}}])
    with pytest.raises(ValueError, match="different"):
        make_experiment(settings, store, [{"label": "x"}, {"label": "x"}])
    assert cmp.clean_overrides({"llm.model": "", "llm.temperature": "0.5"}) == {"llm.temperature": 0.5}
    store.close()


def test_api_keys_are_kept_but_never_shown(settings):
    store = Store(settings.db)
    exp_id, _ = make_experiment(
        settings,
        store,
        [
            {"label": "local", "overrides": {"llm.model": "q"}},
            {"label": "cloud", "overrides": {"llm.base_url": "https://api.example/v1", "llm.api_key": "sk-secret-123"}},
        ],
    )
    shown = cmp.get_experiment(store, exp_id)["variants"]
    assert "llm.api_key" not in shown[1]["overrides"] and shown[1]["api_key_set"] is True
    assert "sk-secret-123" not in str(shown)
    assert cmp.get_variants(store, exp_id, redact=False)[1]["overrides"]["llm.api_key"] == "sk-secret-123"
    store.close()


def test_adopt_settings_and_results(settings):
    store = Store(settings.db)
    exp_id, src = make_experiment(settings, store)
    cmp.run_experiment(
        settings,
        store,
        exp_id,
        src,
        llm_factory=factory({"qwen": {"Choosing a NAS": NAS_A}, "gemma": {"Choosing a NAS": NAS_B}}),
    )
    exp = cmp.get_experiment(store, exp_id)
    gemma = exp["variants"][1]
    res = next(c for c in exp["conversations"] if c["title"] == "Choosing a NAS")["results"][str(gemma["id"])]
    cmp.rate(store, res["id"], 1, "drop")

    out = cmp.adopt(store, exp_id, gemma["id"], settings=True, results=True, locked={"llm.model"})
    assert out["settings_saved"] == ["extraction.max_memories"] and out["settings_skipped"] == ["llm.model"]
    assert out["conversations_marked"] == 2 and out["candidates_added"] == 1  # the dropped one stays out
    assert store.saved_settings() == {"extraction.max_memories": 5}
    pending = [r["content"] for r in store.candidates("pending")]
    assert pending == ["[2025-03-01] Alex bought the QNAP TS-464 NAS for home backups."]
    assert all(store.is_done(c.key) for c in src.conversations())  # normal runs skip them now
    # ...and when they continue, only the messages after the adopted ones are extracted.
    assert all(store.messages_done(c.ref) == len(c.messages) for c in src.conversations())

    # Adopting a second variant's results does not queue duplicates for the same conversations.
    again = cmp.adopt(store, exp_id, exp["variants"][0]["id"], settings=False, results=True)
    assert again["candidates_added"] == 0
    store.close()


def test_token_usage_is_counted(settings, monkeypatch):
    from memory_ingest import llm as llm_mod

    replies = iter(
        [
            {
                "choices": [{"message": {"content": '{"memories": []}'}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            }
        ]
        * 10
    )
    monkeypatch.setattr(llm_mod, "request_json", lambda *a, **k: next(replies))
    client = llm_mod.LLMClient("http://x/v1", model="m")
    client.chat("s", "u")
    client.chat("s", "u")
    assert (client.prompt_tokens, client.completion_tokens) == (240, 60)


def test_cli_compare_with_report(tmp_path, monkeypatch, capsys):
    from memory_ingest import cli, jobs

    monkeypatch.setattr(
        jobs, "_default_llm", factory({"qwen": {"Choosing a NAS": NAS_A}, "gemma": {"Choosing a NAS": NAS_B}})
    )
    monkeypatch.setenv("CLOUD_KEY", "sk-from-env")
    prompt = tmp_path / "p.txt"
    prompt.write_text("Remember things about {subject}, at most {max_memories}.")
    db, report = str(tmp_path / "c.db"), tmp_path / "report.md"
    code = cli.main(
        [
            "--db",
            db,
            "compare",
            str(FIXTURES / "claude_export"),
            "--min-chars",
            "0",
            "--name",
            "cli test",
            "--variant",
            "label=qwen,model=qwen",
            "--variant",
            f"label=gemma,model=gemma,prompt_file={prompt},api_key_env=CLOUD_KEY",
            "--report",
            str(report),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0 and "qwen" in out and "gemma" in out
    md = report.read_text()
    assert md.startswith("# cli test") and "Alex considered Synology" in md and "*(only here)*" in md
    assert "sk-from-env" not in md and "own API key" in md
    assert cli.main(["--db", db, "compare", "--list"]) == 0
    assert "cli test" in capsys.readouterr().out
    assert cli.main(["--db", db, "compare", "--show", "1"]) == 0


def test_cli_variant_parsing(monkeypatch):
    assert cmp.parse_variant("label=x, model=m, temperature=0.4") == {
        "label": "x",
        "overrides": {"llm.model": "m", "llm.temperature": "0.4"},
    }
    with pytest.raises(ValueError, match="unknown"):
        cmp.parse_variant("colour=blue")
    with pytest.raises(ValueError, match="not set"):
        cmp.parse_variant("api_key_env=SURELY_NOT_SET_123")


# ---------------------------------------------------------------- review fixes (PR #2)


def test_resume_uses_the_settings_the_comparison_started_with(settings):
    store = Store(settings.db)
    settings.extraction.prompt = 'Prompt ONE for {subject}, at most {max_memories}. Reply {{"memories": []}}'
    exp_id, src = make_experiment(settings, store)
    calls = {"n": 0}

    def stop_after_one():
        calls["n"] += 1
        return calls["n"] > 1

    first = factory({})
    cmp.run_experiment(settings, store, exp_id, src, llm_factory=first, should_stop=stop_after_one)
    # Settings change between the stop and the resume...
    settings.extraction.prompt = "Prompt TWO for {subject}, at most {max_memories}."
    settings.extraction.max_memories = 3
    second = factory({})
    cmp.run_experiment(settings, store, exp_id, src, llm_factory=second)
    systems = [s for llm in (*first.made.values(), *second.made.values()) for s in llm.systems]
    assert len(systems) == 4
    # ...but every result, before and after, used the settings of the day it was created.
    assert all("Prompt ONE" in s for s in systems)
    by_model = {m: [s for f in (first, second) if m in f.made for s in f.made[m].systems] for m in ("qwen", "gemma")}
    assert by_model["qwen"] and all("at most 12" in s for s in by_model["qwen"])  # the snapshot's 12, not 3
    assert by_model["gemma"] and all("at most 5" in s for s in by_model["gemma"])  # its own override still wins
    store.close()


def test_builtin_prompt_is_snapshotted_as_text(settings):
    snap = cmp.snapshot(settings)
    assert snap["extraction.prompt"] == cmp.DEFAULT_PROMPT and "llm.api_key" not in snap
    assert snap["extraction.subject"] == "Alex"


def test_old_databases_gain_the_snapshot_column(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE variants (id INTEGER PRIMARY KEY, experiment_id INTEGER, position INTEGER, "
        "label TEXT, overrides TEXT, adopted_at TEXT)"
    )
    con.commit()
    con.close()
    store = Store(db)
    assert "settings" in {r["name"] for r in store.db.execute("PRAGMA table_info(variants)")}
    store.close()


def test_old_databases_gain_the_result_hash_columns(tmp_path):
    import sqlite3

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE experiment_results (id INTEGER PRIMARY KEY, variant_id INTEGER, conversation_id TEXT, "
                "conversation_key TEXT NOT NULL, memories TEXT)")
    con.commit()
    con.close()
    store = Store(db)
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(experiment_results)")}
    assert {"conversation_ref", "message_hashes"} <= cols
    store.close()


def test_adopting_checks_the_settings_it_would_leave(settings):
    store = Store(settings.db)
    exp_id, src = make_experiment(
        settings,
        store,
        [
            {"label": "big-overlap", "overrides": {"extraction.overlap_chars": 8000}},
            {"label": "B", "overrides": {"llm.model": "b"}},
        ],
    )
    vid = cmp.get_variants(store, exp_id)[0]["id"]
    settings.extraction.chunk_chars, settings.extraction.overlap_chars = 6000, 4000  # Settings changed since
    with pytest.raises(ValueError, match="overlap"):
        cmp.adopt(store, exp_id, vid, settings=True, current=settings)
    assert store.saved_settings() == {}  # nothing half-saved
    settings.extraction.chunk_chars = 48_000
    assert cmp.adopt(store, exp_id, vid, settings=True, current=settings)["settings_saved"] == [
        "extraction.overlap_chars"
    ]
    store.close()


def test_extraction_skips_conversations_finished_while_it_ran(settings):
    """If another path (adopting a comparison) finishes a conversation while the model is
    working on it, the extraction keeps the other path's memories instead of adding its own."""
    from memory_ingest.jobs import run_extract

    store = Store(settings.db)
    other = Store(settings.db)
    src = open_source(FIXTURES / "claude_export")
    conv = next(c for c in src.conversations() if c.title == "Choosing a NAS")

    class Interrupted(FakeLLM):
        def chat(self, system, user):
            if "Choosing a NAS" in user:
                other.mark(conv.key, 0, conv.title, "done", 3)  # adopted meanwhile
            return super().chat(system, user)

    events = []
    stats = run_extract(
        settings, src, store, llm=Interrupted({"Choosing a NAS": NAS_A}), include_notes=False, progress=events.append
    )
    assert stats.candidates_added == 0
    assert any(e["event"] == "already_done" and e["title"] == "Choosing a NAS" for e in events)
    other.close()
    store.close()


def test_similarity_handles_any_language():
    zh = "布莱克购买了一台QNAP NAS用于家庭备份。"
    assert cmp.similarity(zh, zh) == 1.0
    assert cmp.similarity(zh, "布莱克购买了QNAP NAS做家庭备份。") >= cmp.MATCH_THRESHOLD
    assert cmp.similarity(zh, "布莱克喜欢早上喝茶。") < cmp.MATCH_THRESHOLD
    ru = "Блейк купил QNAP для резервных копий."
    assert cmp.similarity(ru, "Блейк купил QNAP для резервных копий дома.") >= cmp.MATCH_THRESHOLD
    assert "блейк" in cmp.words(ru)
    assert cmp.similarity("Café crème", "café crème!") == 1.0


def test_cli_show_works_after_the_export_is_gone(tmp_path, monkeypatch, capsys):
    import shutil

    from memory_ingest import cli, jobs

    export = tmp_path / "export"
    shutil.copytree(FIXTURES / "claude_export", export)
    monkeypatch.setattr(jobs, "_default_llm", factory({"a": {"Choosing a NAS": NAS_A}}))
    db = str(tmp_path / "c.db")
    assert (
        cli.main(
            [
                "--db",
                db,
                "compare",
                str(export),
                "--min-chars",
                "0",
                "--variant",
                "label=a,model=a",
                "--variant",
                "label=b,model=b",
            ]
        )
        == 0
    )
    shutil.rmtree(export)
    report = tmp_path / "r.md"
    assert cli.main(["--db", db, "compare", "--show", "1", "--report", str(report)]) == 0
    assert "Alex bought a QNAP TS-464" in report.read_text()
    assert cli.main(["--db", db, "compare", "--resume", "1"]) == 2  # resuming does need the export
