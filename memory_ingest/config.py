"""Settings: defaults < config file (TOML) < environment variables < command-line flags.

Example memory-ingest.toml:

    db = "./memory-ingest.db"

    [llm]
    base_url = "http://localhost:11434/v1"   # any OpenAI-compatible server
    model = "qwen3:32b"                      # empty: first model the server lists
    # api_key: set LLM_API_KEY instead of writing it here

    [extraction]
    subject = "Alex"                         # whose memories these are
    max_memories = 12                        # per chunk
    chunk_chars = 48000
    overlap_chars = 4000
    date_prefix = true                       # "[2025-06-14] ..." on conversation memories
    prompt_file = ""                         # optional custom prompt

    [destination]
    type = "mcp-memory-service"
    url = "http://localhost:8000"
    dedupe_threshold = 0.95                  # skip if an existing memory is this similar; 0 disables
    # api_key: set MEMORY_API_KEY instead of writing it here
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class LLMSettings:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.2
    max_tokens: int = 8000
    timeout: int = 300
    json_mode: bool = True


@dataclass
class ExtractionSettings:
    subject: str = ""
    max_memories: int = 12
    chunk_chars: int = 48_000
    overlap_chars: int = 4_000
    date_prefix: bool = True
    prompt_file: str = ""
    prompt: str = ""          # prompt text; wins over prompt_file (the web UI edits this)


@dataclass
class DestinationSettings:
    type: str = "mcp-memory-service"
    url: str = "http://localhost:8000"
    api_key: str = ""
    dedupe_threshold: float = 0.95


@dataclass
class ScheduleSettings:
    enabled: bool = False
    time: str = "02:30"       # local time, HH:MM: extract newly arrived sessions daily
    quiet_minutes: int = 60   # leave sessions active within this many minutes for the next run


@dataclass
class Settings:
    db: str = "./memory-ingest.db"
    import_dir: str = ""      # web UI: folder whose contents can be picked as sources
    llm: LLMSettings = field(default_factory=LLMSettings)
    extraction: ExtractionSettings = field(default_factory=ExtractionSettings)
    destination: DestinationSettings = field(default_factory=DestinationSettings)
    schedule: ScheduleSettings = field(default_factory=ScheduleSettings)
    inbox_dir: str = ""       # where uploaded sessions are kept (default: "inbox" next to the database)


ENV = {
    "MEMORY_INGEST_DB": ("db", None),
    "MEMORY_INGEST_IMPORT_DIR": ("import_dir", None),
    "MEMORY_INGEST_INBOX": ("inbox_dir", None),
    "LLM_BASE_URL": ("llm", "base_url"),
    "LLM_API_KEY": ("llm", "api_key"),
    "LLM_MODEL": ("llm", "model"),
    "MEMORY_INGEST_SUBJECT": ("extraction", "subject"),
    "MEMORY_URL": ("destination", "url"),
    "MCP_MEMORY_API_KEY": ("destination", "api_key"),  # the name mcp-memory-service itself uses
    "MEMORY_API_KEY": ("destination", "api_key"),      # listed last so it wins if both are set
}


def _apply(obj, values: dict) -> None:
    known = {f.name: f for f in fields(obj)}
    for k, v in values.items():
        if k not in known:
            raise ValueError(f"unknown setting {k!r} in {type(obj).__name__}")
        current = getattr(obj, k)
        if isinstance(current, (LLMSettings, ExtractionSettings, DestinationSettings, ScheduleSettings)):
            _apply(current, v)
        else:
            setattr(obj, k, type(current)(v) if not isinstance(current, bool) else _bool(v))


def _bool(v) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")


def load_settings(config_path: str | None = None) -> Settings:
    s = Settings()
    path = Path(config_path or os.environ.get("MEMORY_INGEST_CONFIG", "memory-ingest.toml"))
    if path.exists():
        with path.open("rb") as f:
            _apply(s, tomllib.load(f))
    elif config_path:
        raise FileNotFoundError(f"config file {path} not found")
    for env, (section, key) in ENV.items():
        val = os.environ.get(env)
        if val:
            target = s if key is None else getattr(s, section)
            _apply(target, {key or section: val})
    return s


# --------------------------------------------------------------------------- web UI support

#: Settings the web UI may change, by dotted name. Secrets are write-only through the API.
EDITABLE = {
    "llm.base_url": str, "llm.api_key": str, "llm.model": str, "llm.temperature": float,
    "llm.max_tokens": int, "llm.timeout": int,
    "extraction.subject": str, "extraction.max_memories": int, "extraction.chunk_chars": int,
    "extraction.overlap_chars": int, "extraction.date_prefix": bool, "extraction.prompt": str,
    "destination.type": str, "destination.url": str, "destination.api_key": str,
    "destination.dedupe_threshold": float,
    "schedule.enabled": bool, "schedule.time": str, "schedule.quiet_minutes": int,
}
SECRETS = {"llm.api_key", "destination.api_key"}


def env_locked() -> set[str]:
    """Dotted names set by environment variables. The UI shows them read-only."""
    locked = set()
    for env, (section, key) in ENV.items():
        if os.environ.get(env) and key is not None:
            locked.add(f"{section}.{key}")
    return locked


def get_value(s: Settings, dotted: str):
    section, key = dotted.split(".", 1)
    return getattr(getattr(s, section), key)


def set_value(s: Settings, dotted: str, value) -> None:
    section, key = dotted.split(".", 1)
    target = getattr(s, section)
    kind = EDITABLE[dotted]
    setattr(target, key, _bool(value) if kind is bool else kind(value))


def effective_settings(config_path: str | None, saved: dict[str, object]) -> Settings:
    """File and environment, then values saved from the web UI, except where an environment
    variable is set: the environment always wins."""
    s = load_settings(config_path)
    locked = env_locked()
    for k, v in saved.items():
        if k in EDITABLE and k not in locked:
            set_value(s, k, v)
    return s


def settings_problem(s: Settings) -> str | None:
    """Why these settings would make extraction fail, or None if they are usable."""
    from .pipeline.prompts import build_prompt  # here to avoid an import cycle

    x = s.extraction
    if x.chunk_chars < 2000:
        return "Chunk size must be at least 2000 characters"
    if not 0 <= x.overlap_chars < x.chunk_chars:
        return (f"Chunk overlap ({x.overlap_chars}) must be smaller than the chunk size "
                f"({x.chunk_chars})")
    if x.max_memories < 1:
        return "Most memories per model call must be at least 1"
    if not 0 <= s.llm.temperature <= 2:
        return "Temperature must be between 0 and 2"
    if s.llm.max_tokens < 256 or s.llm.timeout < 1:
        return "Max output tokens must be at least 256 and the timeout at least 1 second"
    if not 0 <= s.destination.dedupe_threshold <= 1:
        return "Duplicate threshold must be between 0 and 1"
    if parse_hhmm(s.schedule.time) is None:
        return "Schedule time must be HH:MM, 24-hour, e.g. 02:30"
    if not 0 <= s.schedule.quiet_minutes <= 7 * 24 * 60:
        return "Quiet minutes must be between 0 and 10080 (a week)"
    if x.prompt.strip():
        try:
            build_prompt(x.subject, x.max_memories, prompt=x.prompt)
        except ValueError as e:
            return str(e)
    return None


def parse_hhmm(value: str) -> tuple[int, int] | None:
    try:
        h, m = (int(x) for x in value.strip().split(":"))
    except (ValueError, AttributeError):
        return None
    return (h, m) if 0 <= h <= 23 and 0 <= m <= 59 else None


def inbox_path(s: Settings) -> Path:
    return Path(s.inbox_dir).expanduser() if s.inbox_dir else Path(s.db).expanduser().resolve().parent / "inbox"
