"""Tool-calling chat client (Groq, OpenAI-compatible) with retry and optional cache."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Protocol

import httpx


class LLMUnavailable(RuntimeError):
    """The model provider is not configured or cannot be reached."""


class ChatClient(Protocol):
    def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        """Return {"message": assistant_message, "usage": {...}}."""


class GroqChatClient:
    """Calls Groq's chat completions API with function calling."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        cache_dir: str | Path | None = None,
        max_retries: int = 5,
    ) -> None:
        self.api_key = (api_key if api_key is not None else os.getenv("GROQ_API_KEY", "")).strip()
        self.model = model or os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-20b"
        base = (base_url or os.getenv("GROQ_API_BASE", "").strip() or "https://api.groq.com/openai/v1").rstrip("/")
        self.base_url = base if base.endswith("/v1") else base + "/v1"
        cache = cache_dir or os.getenv("NORTHSTAR_ANALYST_LLM_CACHE_DIR", "")
        self.cache_dir = Path(cache) if cache else None
        self.max_retries = max_retries
        self.calls = 0
        self.cache_hits = 0

    def _cache_path(self, payload: dict) -> Path | None:
        if not self.cache_dir:
            return None
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        if not self.api_key:
            raise LLMUnavailable("Analyst AI is not configured. Set GROQ_API_KEY in .env.")
        payload = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": 1500,
            "reasoning_effort": os.getenv("GROQ_REASONING_EFFORT", "low"),
        }
        cached = self._cache_path(payload)
        if cached is not None and cached.exists():
            self.cache_hits += 1
            return json.loads(cached.read_text(encoding="utf-8"))

        started = time.perf_counter()
        delay = 2.0
        last_error = "unknown error"
        for attempt in range(self.max_retries):
            try:
                response = httpx.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                    timeout=60.0,
                )
            except httpx.HTTPError as exc:
                last_error = f"network error: {type(exc).__name__}"
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if response.status_code == 400 and "reasoning_effort" in payload:
                payload.pop("reasoning_effort")  # model does not support it
                continue
            if response.status_code in (429, 500, 502, 503):
                last_error = f"provider returned {response.status_code}"
                wait = float(response.headers.get("retry-after", delay))
                time.sleep(min(max(wait, 1.0), 60.0))
                delay = min(delay * 2, 30)
                continue
            if response.status_code in (401, 403):
                raise LLMUnavailable("The model provider rejected the API key.")
            response.raise_for_status()
            choice = response.json()["choices"][0]
            result = {
                "message": choice["message"],
                "usage": response.json().get("usage", {}),
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
            self.calls += 1
            if cached is not None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_text(json.dumps(result), encoding="utf-8")
            return result
        raise LLMUnavailable(f"Model provider unavailable ({last_error}). Try again shortly.")
