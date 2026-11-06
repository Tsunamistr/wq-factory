#!/usr/bin/env python3
"""Search the BRAIN forum using the cnhkmcp venv.

Run with /home/ubuntu/.local/share/cnhkmcp/venv/bin/python.
"""

import asyncio
import importlib.util
import json
import pathlib
import sys

SERVER = pathlib.Path(
    "/home/ubuntu/.local/share/cnhkmcp/venv/lib/python3.12/site-packages/cnhkmcp/untracked/platform_functions.py"
)
CREDS = pathlib.Path("/home/ubuntu/.config/opencode/cnhkmcp/credentials.json")


def main() -> int:
    query = sys.argv[1] if len(sys.argv) > 1 else ""
    max_results = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    try:
        credentials = json.loads(CREDS.read_text(encoding="utf-8"))
        spec = importlib.util.spec_from_file_location("wq_forum_platform", SERVER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = asyncio.run(
            module.search_specific_forum_fast(
                query,
                credentials.get("email", ""),
                credentials.get("password", ""),
                max_results=max_results,
            )
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
