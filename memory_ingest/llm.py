"""Minimal client for any OpenAI-compatible chat completions server
(OpenAI, Ollama, LM Studio, vLLM, llama.cpp, Unsloth, OpenRouter, ...)."""
from __future__ import annotations

import json
import re

from .http import HTTPError, request_json


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(self, base_url: str, api_key: str = "", model: str = "", *, temperature: float = 0.2,
                 max_tokens: int = 8000, timeout: int = 300, json_mode: bool = True):
        if not base_url:
            raise LLMError("No LLM base URL configured (llm.base_url or LLM_BASE_URL)")
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.json_mode = json_mode
        self.prompt_tokens = 0       # running totals from the server's usage reports
        self.completion_tokens = 0
        self.model = model or self.models()[0]

    def models(self) -> list[str]:
        data = request_json("GET", f"{self.base_url}/models", headers=self.headers, timeout=30)
        ids = [m["id"] for m in data.get("data", []) if m.get("id")]
        if not ids:
            raise LLMError(f"{self.base_url}/models returned no models; set llm.model")
        return ids

    def chat(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            reply = request_json("POST", f"{self.base_url}/chat/completions", body, self.headers, self.timeout)
        except HTTPError as e:
            if self.json_mode and e.status in (400, 422):
                self.json_mode = False  # this server does not accept response_format
                return self.chat(system, user)
            raise
        usage = reply.get("usage") or {}
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)
        try:
            return reply["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected reply shape: {str(reply)[:200]}") from e


def parse_memories(text: str) -> list[dict]:
    """Pull the {"memories": [...]} object out of a model reply, tolerating thinking
    blocks, code fences and prose around it."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"```(?:json)?", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("no JSON object in the model reply")
    try:
        obj = json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON in the model reply: {e}") from e
    memories = obj.get("memories") if isinstance(obj, dict) else None
    if not isinstance(memories, list):
        raise LLMError("the model reply has no 'memories' list")
    return [m for m in memories if isinstance(m, dict)]
