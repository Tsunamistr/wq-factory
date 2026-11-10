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
from .schedule import LLMSchedule

logger = get_logger("llm.client")

class DynamicLimiter:
    """A semaphore whose limit can be changed while threads are waiting."""

    def __init__(self, limit: int = 2):
        self._limit = max(1, int(limit))
        self._active = 0
        self._research_waiting = 0
        self._cond = threading.Condition()

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    def set_limit(self, limit: int) -> int:
        with self._cond:
            self._limit = max(1, int(limit))
            self._cond.notify_all()
            return self._limit

    def acquire(self, timeout: float | None = None, priority: int = 0) -> bool:
        """Acquire a slot.

        priority=0 is a research agent and is served before auxiliary agents
        (priority=1) whenever both are waiting.
        """
        with self._cond:
            if priority <= 0:
                self._research_waiting += 1
            try:
                deadline = None if timeout is None else time.time() + timeout
                while self._active >= self._limit or (
                    priority > 0 and self._research_waiting > 0
                ):
                    if deadline is None:
                        self._cond.wait()
                    else:
                        remaining = deadline - time.time()
                        if remaining <= 0:
                            return False
                        self._cond.wait(remaining)
                self._active += 1
                return True
            finally:
                if priority <= 0:
                    self._research_waiting = max(0, self._research_waiting - 1)

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify()


_llm_limiter = DynamicLimiter(2)
_llm_limiter_lock = threading.Lock()
_llm_limiter_initialized = False
_429_events: list[float] = []
_429_lock = threading.Lock()


def _request_limiter(limit: int | None = None) -> DynamicLimiter:
    global _llm_limiter_initialized
    with _llm_limiter_lock:
        if limit is not None and int(limit) > 0 and not _llm_limiter_initialized:
            _llm_limiter.set_limit(int(limit))
            _llm_limiter_initialized = True
        return _llm_limiter


def initialize_concurrency(limit: int) -> int:
    global _llm_limiter_initialized
    with _llm_limiter_lock:
        _llm_limiter.set_limit(limit)
        _llm_limiter_initialized = True
        return _llm_limiter.limit


def set_concurrency_limit(limit: int) -> int:
    return _llm_limiter.set_limit(limit)


def current_concurrency_limit() -> int:
    return _llm_limiter.limit


def record_429() -> None:
    with _429_lock:
        _429_events.append(time.time())
        if len(_429_events) > 5000:
            del _429_events[:1000]


def recent_429(window_seconds: float) -> int:
    cutoff = time.time() - max(1.0, float(window_seconds))
    with _429_lock:
        return sum(1 for timestamp in _429_events if timestamp >= cutoff)


def last_429_at() -> float | None:
    with _429_lock:
        return _429_events[-1] if _429_events else None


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
        self.schedule: LLMSchedule | None = None
        _request_limiter(max_concurrent)
        # Reuse one session id so the gateway can route consistently and keep
        # prompt caching / concurrency accounting stable.
        self.session_id = str(uuid.uuid4())

    @classmethod
    def from_config(cls, config) -> "ChatClient":
        data = load_llm_config(config.get("agents.api_key_file", "~/.config/opencode/wq-factory/llm.json"))
        client = cls(
            base_url=str(config.get("agents.base_url", data.get("base_url", "https://opencode.ai/inference/go/openai/v1"))),
            api_key=str(data["api_key"]),
            model=str(config.get("agents.model", data.get("model", "deepseek-v4.1-flash"))),
            timeout=float(config.get("agents.timeout_seconds", 120)),
            max_retries=int(config.get("agents.llm_max_retries", 8)),
            max_concurrent=int(config.get("agents.max_concurrent_requests", 2)),
            reasoning_effort=str(config.get("agents.reasoning_effort", "max") or ""),
        )
        client.schedule = LLMSchedule(config)
        return client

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
        priority: int = 0,
    ) -> dict[str, Any]:
        # DeepSeek peak pricing: skip agent calls during expensive windows.
        if self.schedule is not None and not self.schedule.allowed():
            raise LLMError("LLM peak pricing pause; retry in the off-peak window")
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
                semaphore = _request_limiter()
                wait = None
                if deadline is not None:
                    wait = max(1.0, deadline - time.time())
                acquired = (
                    semaphore.acquire(timeout=wait, priority=priority)
                    if wait is not None
                    else semaphore.acquire(priority=priority)
                )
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
                    record_429()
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
