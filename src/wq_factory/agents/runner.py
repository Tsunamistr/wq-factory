"""Headless OpenCode agent runner.

The deterministic kernel calls OpenCode agents for reasoning tasks. Every
agent is instructed to return a single JSON object; this module extracts it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

from ..config import Config
from ..logging import get_logger
from ..utils.json import dumps

logger = get_logger("agents.runner")

_CODE_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    candidates = [text]
    match = _CODE_FENCE.search(text)
    if match:
        candidates.append(match.group(1).strip())
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


class AgentRunner:
    def __init__(self, config: Config):
        self.config = config
        configured = config.get("agents.opencode_bin")
        self.opencode = str(configured) if configured else (shutil.which("opencode") or "opencode")
        self.model = str(config.get("agents.opencode_model", "opencode-go/deepseek-v4.1-flash"))
        self.timeout = int(config.get("agents.timeout_seconds", 300))

    def available(self) -> bool:
        if not self.opencode:
            return False
        if os.path.isabs(self.opencode):
            return os.path.exists(self.opencode)
        return shutil.which(self.opencode) is not None

    def run(self, agent_name: str, payload: dict[str, Any], *, timeout: int | None = None) -> dict[str, Any] | None:
        if str(self.config.get("agents.backend", "opencode")) == "direct":
            try:
                from .direct import DirectAgentRunner

                result = DirectAgentRunner(self.config).run(agent_name, payload, timeout=timeout)
                if result is not None:
                    return result
                logger.warning("Direct backend returned no JSON for %s", agent_name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Direct backend failed for %s: %s", agent_name, exc)
            if not bool(self.config.get("agents.fallback_to_opencode", True)):
                return None

        if not self.available():
            logger.warning("opencode binary not found; agent %s skipped", agent_name)
            return None
        instruction = (
            "Follow your system prompt. Return ONLY the JSON object, with no markdown or extra text.\n\n"
            "INPUT JSON:\n"
            + dumps(payload)
        )
        command = [
            self.opencode,
            "run",
            "--format",
            "json",
            "--model",
            self.model,
            "--agent",
            agent_name,
            "--title",
            f"wq-{agent_name}",
            instruction,
        ]
        logger.info("Running agent %s", agent_name)
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                cwd=str(self.config.root),
            )
        except subprocess.TimeoutExpired:
            logger.error("Agent %s timed out", agent_name)
            return None
        except OSError as exc:
            logger.error("Agent %s failed to start: %s", agent_name, exc)
            return None

        if completed.returncode != 0:
            logger.warning("Agent %s exited with %s: %s", agent_name, completed.returncode, completed.stderr[-500:])

        texts: list[str] = []
        errors: list[str] = []
        for line in completed.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "text":
                text = (event.get("part") or {}).get("text")
                if text:
                    texts.append(text)
            elif event.get("type") == "error":
                errors.append(str((event.get("error") or {}).get("message") or event))

        parsed = extract_json("\n".join(texts))
        if parsed is None:
            logger.warning("Agent %s returned no parseable JSON. errors=%s stderr=%s", agent_name, errors[:3], completed.stderr[-300:])
            return None
        return parsed
