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


@dataclass
class DestinationSettings:
    type: str = "mcp-memory-service"
    url: str = "http://localhost:8000"
    api_key: str = ""
    dedupe_threshold: float = 0.95


@dataclass
class Settings:
    db: str = "./memory-ingest.db"
    llm: LLMSettings = field(default_factory=LLMSettings)
    extraction: ExtractionSettings = field(default_factory=ExtractionSettings)
    destination: DestinationSettings = field(default_factory=DestinationSettings)


ENV = {
    "MEMORY_INGEST_DB": ("db", None),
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
        if isinstance(current, (LLMSettings, ExtractionSettings, DestinationSettings)):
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
