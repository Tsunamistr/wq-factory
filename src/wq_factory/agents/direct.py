"""Direct LLM agent runner with a minimal per-agent tool allowlist."""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..llm.client import ChatClient, LLMError
from ..utils.json import dumps
from ..utils.time import utc_now_iso
from .runner import extract_json
from .state import cleanup_pid_states
from .tools import execute_tool, tools_for_agent

logger = get_logger("agents.direct")

RESEARCH_AGENTS = {"wq-scout", "wq-hypothesis", "wq-engineer", "wq-python-engineer"}


def _system_prompt(config: Config, agent_name: str) -> str:
    path = config.root / ".opencode" / "agents" / f"{agent_name}.md"
    if not path.exists():
        return f"You are {agent_name}. Return only JSON."
    text = path.read_text(encoding="utf-8")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2].strip()
    return text.strip()


class DirectAgentRunner:
    def __init__(self, config: Config):
        self.config = config
        self.client = ChatClient.from_config(config)
        # 0 means no round cap: the agent works until it answers, the wall
        # clock budget expires, or a repeated-tool loop is detected.
        self.max_steps = int(config.get("agents.max_steps", 0))
        self.loop_repeat_limit = int(config.get("agents.loop_repeat_limit", 3))
        self.reasoning_overrides = config.get("agents.reasoning_effort_overrides") or {}
        self.max_tool_calls_default = int(config.get("agents.max_tool_calls", 16))
        self.max_tool_calls_overrides = config.get("agents.max_tool_calls_overrides") or {}
        thread_name = threading.current_thread().name.replace(" ", "_")
        self.state_path = (
            config.data_dir / f"agent_state-{os.getpid()}-{thread_name}.json"
        )
        if not getattr(DirectAgentRunner, "_cleanup_registered", False):
            atexit.register(cleanup_pid_states, os.getpid(), config.data_dir)
            DirectAgentRunner._cleanup_registered = True

    # --- heartbeat ----------------------------------------------------------

    def _write_state(self, **fields: Any) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(dumps(fields), encoding="utf-8")
        except Exception:  # noqa: BLE001
            logger.debug("Could not write agent state", exc_info=True)

    def _clear_state(self, agent_name: str | None = None) -> None:
        try:
            self._write_state(
                agent=agent_name,
                status="idle",
                started_at=None,
                updated_at=utc_now_iso(),
                deadline_at=None,
                steps=0,
                tool_calls=0,
                last_tool="",
                repeat_count=0,
                max_steps=self.max_steps,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Could not clear agent state", exc_info=True)

    # --- run ----------------------------------------------------------------

    def run(self, agent_name: str, payload: dict[str, Any], *, timeout: int | None = None) -> dict[str, Any] | None:
        system = _system_prompt(self.config, agent_name)
        tools = tools_for_agent(agent_name)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": "Return ONLY the JSON object. INPUT JSON:\n" + dumps(payload),
            },
        ]
        priority = 0 if agent_name in RESEARCH_AGENTS else 1
        effort = str(
            self.reasoning_overrides.get(
                agent_name, self.config.get("agents.reasoning_effort", "max")
            )
            or ""
        )
        max_tool_calls = int(
            self.max_tool_calls_overrides.get(
                agent_name, self.max_tool_calls_default
            )
        )
        started = time.time()
        budget = float(timeout or self.config.get("agents.timeout_seconds", 600))
        deadline = started + budget
        max_tokens = int(self.config.get("agents.max_tokens", 32768))
        repaired = False
        force_final = False
        forced_notice = False
        steps = 0
        tool_calls_total = 0
        signatures: dict[str, int] = {}
        last_tool = ""
        max_repeat = 0
        started_iso = utc_now_iso()
        deadline_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(deadline))

        self._write_state(
            agent=agent_name,
            status="running",
            started_at=started_iso,
            updated_at=started_iso,
            deadline_at=deadline_iso,
            steps=0,
            tool_calls=0,
            last_tool="",
            repeat_count=0,
            max_steps=self.max_steps,
        )
        try:
            while True:
                steps += 1
                if self.max_steps > 0 and steps >= self.max_steps:
                    force_final = True
                if force_final and tools and not forced_notice:
                    forced_notice = True
                    messages.append(
                        {
                            "role": "user",
                            "content": "Stop calling tools. Return ONLY the final JSON object now.",
                        }
                    )
                if deadline - time.time() <= 1:
                    logger.warning("Direct agent %s deadline exceeded at step %s", agent_name, steps)
                    return None
                try:
                    response = self.client.chat(
                        messages,
                        tools=None if force_final else (tools or None),
                        response_format={"type": "json_object"} if (not tools or force_final) else None,
                        max_tokens=max_tokens,
                        deadline=deadline,
                        reasoning_effort=effort or None,
                        priority=priority,
                    )
                except LLMError as exc:
                    logger.warning("Direct LLM failed for %s: %s", agent_name, exc)
                    return None

                choice = (response.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                finish_reason = choice.get("finish_reason")
                tool_calls = message.get("tool_calls") or []
                if tool_calls:
                    if force_final:
                        logger.warning("Direct agent %s still requested tools after final step", agent_name)
                        return None
                    messages.append(message)
                    loop_detected = False
                    for call in tool_calls:
                        function = call.get("function") or {}
                        name = function.get("name") or ""
                        try:
                            arguments = json.loads(function.get("arguments") or "{}")
                        except ValueError:
                            arguments = {}
                        signature = name + ":" + dumps(arguments)
                        signatures[signature] = signatures.get(signature, 0) + 1
                        max_repeat = max(max_repeat, signatures[signature])
                        last_tool = name
                        tool_calls_total += 1
                        if max_tool_calls > 0 and tool_calls_total >= max_tool_calls:
                            force_final = True
                        if signatures[signature] >= self.loop_repeat_limit:
                            loop_detected = True
                        try:
                            result = execute_tool(self.config, name, arguments)
                        except Exception as exc:  # noqa: BLE001
                            result = {"error": str(exc)}
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call.get("id"),
                                "content": dumps(result)[:12000],
                            }
                        )
                    self._write_state(
                        agent=agent_name,
                        status="running",
                        started_at=started_iso,
                        updated_at=utc_now_iso(),
                        deadline_at=deadline_iso,
                        steps=steps,
                        tool_calls=tool_calls_total,
                        last_tool=last_tool,
                        repeat_count=max_repeat,
                        max_steps=self.max_steps,
                    )
                    if loop_detected:
                        logger.warning(
                            "Direct agent %s repeated tool %s %s times; forcing final answer",
                            agent_name,
                            last_tool,
                            max_repeat,
                        )
                        force_final = True
                        forced_notice = True
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "You are repeating the same tool call. Do not call any tool again. "
                                    "Use the information you already have and return ONLY the final JSON object."
                                ),
                            }
                        )
                    if deadline - time.time() <= 1:
                        logger.warning("Direct agent %s deadline exceeded during tool calls", agent_name)
                        return None
                    continue

                content = message.get("content") or ""
                parsed = extract_json(content)
                if parsed is not None:
                    usage = response.get("usage") or {}
                    logger.info(
                        "Direct agent %s ok in %.1fs (%s steps, %s tool calls, tokens in=%s out=%s)",
                        agent_name,
                        time.time() - started,
                        steps,
                        tool_calls_total,
                        usage.get("prompt_tokens"),
                        usage.get("completion_tokens"),
                    )
                    return parsed
                logger.warning(
                    "Direct agent %s returned non-JSON (finish=%s, chars=%s, usage=%s): %s",
                    agent_name,
                    finish_reason,
                    len(content),
                    response.get("usage"),
                    content[:300],
                )
                if not repaired and deadline - time.time() > 5:
                    # One repair attempt: truncated or malformed output is common
                    # when the model writes long rationales for many variants.
                    repaired = True
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous output was not valid JSON (it was likely truncated). "
                                "Return ONLY a complete, compact JSON object. Keep rationales short and "
                                "include fewer variants if needed."
                            ),
                        }
                    )
                    continue
                return None
        finally:
            self._clear_state(agent_name)
