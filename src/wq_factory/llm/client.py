"""Minimal OpenAI-compatible LLM client for background agents."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests

from ..logging import get_logger

logger = get_logger("llm.client")

# The gateway enforces a per-account concurrency limit. Two parallel research
# workers plus Explorer/SuperAlpha/curator can easily exceed it, so every POST
# goes through this shared semaphore. A slot is held only for the HTTP call,
# never during the 429 backoff sleep.
_llm_semaphore: threading.Semaphore | None = None
_llm_semaphore_limit = 2


def _request_semaphore(limit: int | None = None) -> threading.Semaphore:
    global _llm_semaphore, _llm_semaphore_limit
    if limit is not None and int(limit) > 0 and int(limit) != _llm_semaphore_limit:
        _llm_semaphore_limit = int(limit)
        _llm_semaphore = threading.Semaphore(_llm_semaphore_limit)
    if _llm_semaphore is None:
        _llm_semaphore = threading.Semaphore(_llm_semaphore_limit)
    return _llm_semaphore


class LLMError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str | None = None):
        self.status = status
        self.body = body
        super().__init__(message)


def load_llm_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path).expanduser()
    if not config_path.exists():
        raise LLMError(f"LLM config not found: {config_path}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not data.get("api_key"):
        raise LLMError(f"LLM config missing api_key: {config_path}")
    return data


class ChatClient:
    def __init__(
        self,
        base_url: str = "https://opencode.ai/inference/go/openai/v1",
        api_key: str = "",
        model: str = "deepseek-v4.1-flash",
        *,
        timeout: float = 120.0,
        max_retries: int = 8,
        max_concurrent: int = 2,
        reasoning_effort: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.reasoning_effort = reasoning_effort
        _request_semaphore(max_concurrent)
        # Reuse one session id so the gateway can route consistently and keep
        # prompt caching / concurrency accounting stable.
        self.session_id = str(uuid.uuid4())

    @classmethod
    def from_config(cls, config) -> "ChatClient":
        data = load_llm_config(config.get("agents.api_key_file", "~/.config/opencode/wq-factory/llm.json"))
        return cls(
            base_url=str(config.get("agents.base_url", data.get("base_url", "https://opencode.ai/inference/go/openai/v1"))),
            api_key=str(data["api_key"]),
            model=str(config.get("agents.model", data.get("model", "deepseek-v4.1-flash"))),
            timeout=float(config.get("agents.timeout_seconds", 120)),
            max_retries=int(config.get("agents.llm_max_retries", 8)),
            max_concurrent=int(config.get("agents.max_concurrent_requests", 2)),
            reasoning_effort=str(config.get("agents.reasoning_effort", "max") or ""),
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.2,
        session_id: str | None = None,
        timeout: float | None = None,
        deadline: float | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        # The base URL is the OpenAI-compatible Go endpoint:
        # https://opencode.ai/inference/go/openai/v1
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if response_format:
            payload["response_format"] = response_format
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        effort = reasoning_effort or self.reasoning_effort
        if effort:
            payload["reasoning_effort"] = effort

        request_timeout = timeout if timeout is not None else self.timeout
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 1:
                    raise LLMError(f"LLM deadline exceeded after {attempt - 1} attempts: {last_error}")
                request_timeout = min(request_timeout, remaining)
            try:
                semaphore = _request_semaphore()
                wait = None
                if deadline is not None:
                    wait = max(1.0, deadline - time.time())
                acquired = semaphore.acquire(timeout=wait) if wait is not None else semaphore.acquire()
                if not acquired:
                    raise LLMError("LLM concurrency slot timeout")
                try:
                    response = requests.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Content-Type": "application/json",
                            "User-Agent": "wq-factory/0.1",
                            "x-opencode-session": session_id or self.session_id,
                        },
                        json=payload,
                        timeout=request_timeout,
                    )
                finally:
                    semaphore.release()
            except requests.RequestException as exc:
                last_error = exc
                if deadline is not None:
                    if deadline - time.time() <= 1:
                        raise LLMError(f"LLM deadline exceeded: {last_error}") from exc
                time.sleep(min(2 ** attempt, 10))
                continue

            if response.status_code == 200:
                return response.json()
            body = response.text[:1000]
            if response.status_code == 429 or 500 <= response.status_code < 600:
                if response.status_code == 429:
                    logger.warning(
                        "LLM 429 body=%s retry_after=%s",
                        body[:240],
                        response.headers.get("Retry-After"),
                    )
                last_error = LLMError(f"LLM HTTP {response.status_code}", response.status_code, body)
                if deadline is not None:
                    if deadline - time.time() <= 1:
                        raise LLMError(f"LLM deadline exceeded: {last_error}") from last_error
                time.sleep(min(2 ** attempt, 30))
                continue
            raise LLMError(
                f"LLM HTTP {response.status_code}: {body}",
                status=response.status_code,
                body=body,
            )
        raise LLMError(f"LLM request failed: {last_error}")
