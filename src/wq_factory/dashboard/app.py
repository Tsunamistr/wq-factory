"""Small read-only HTTP dashboard for wq-factory.

Run with::

    .venv/bin/python -m wq_factory.dashboard.app

The server binds to 127.0.0.1:8787 by default and never opens a writable
database connection.
"""

from __future__ import annotations

import argparse
import json
import logging
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from jinja2 import Environment, FileSystemLoader, select_autoescape

from wq_factory.config import Config, load_config
from wq_factory.utils.time import DEFAULT_TZ, utc_now

from . import queries

LOGGER = logging.getLogger("wq.dashboard")
BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------------------
# tiny TTL cache


class TTLCache:
    def __init__(self) -> None:
        self._values: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def get(self, key: str, ttl: float, factory: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            item = self._values.get(key)
            if item is not None and now - item[0] < ttl:
                return item[1]
            event = self._inflight.get(key)
            owner = event is None
            if owner:
                event = threading.Event()
                self._inflight[key] = event
        if not owner:
            # Another request is already building this payload; wait for it
            # instead of starting a second expensive query in parallel.
            event.wait(timeout=120)
            with self._lock:
                item = self._values.get(key)
                if item is not None:
                    return item[1]
            return factory()
        try:
            value = factory()
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            event.set()
        with self._lock:
            self._values[key] = (time.monotonic(), value)
        return value

    def invalidate(self, prefix: str = "") -> None:
        with self._lock:
            for key in [key for key in self._values if key.startswith(prefix)]:
                self._values.pop(key, None)


# ---------------------------------------------------------------------------
# payload builders


def _cst(value: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return queries.cst(value, fmt)


def build_health(config: Config, cache: TTLCache) -> dict[str, Any]:
    return cache.get("health", 30.0, lambda: queries.latest_issues(config))


def build_summary(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        health = build_health(config, cache)
        with queries.connect_ro(config.db_path) as conn:
            pipeline = queries.pipeline_counts(conn)
            quota = queries.quota_latest(conn)
            last_sim_row = conn.execute(
                "SELECT MAX(created_at) AS t FROM jobs WHERE job_type LIKE 'SIMULATE%'"
            ).fetchone()
            last_sim_at = last_sim_row["t"] if last_sim_row else None
            super_total = queries.superalpha_daily_count(conn, config)

        counts = {"A": 0, "B": 0, "total": 0}
        cycle: dict[str, Any] = {}
        try:
            from wq_factory.policies import quota as quota_policy
            from wq_factory.policies.submission import daily_counts

            counts = daily_counts(config)
            cycle = quota_policy.status(config)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("submission cycle lookup failed: %s", exc)

        facts = health.get("facts") or {}
        issues = health.get("issues") or []
        health_status = str(health.get("status") or "unknown")
        historical = sum(1 for issue in issues if issue.get("historical"))
        current = len(issues) - historical
        last_sim_dt = None
        if last_sim_at:
            last_sim_dt = datetime.fromisoformat(str(last_sim_at).replace("Z", "+00:00"))

        tick_age = facts.get("tick_age_seconds")
        if tick_age is None:
            state_path = config.data_dir / "scheduler_state.json"
            if state_path.exists():
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    parsed = datetime.fromisoformat(
                        str(state.get("last_tick_at", "")).replace("Z", "+00:00")
                    )
                    tick_age = max(0, int((utc_now() - parsed).total_seconds()))
                except (ValueError, OSError):
                    tick_age = None

        now_local = utc_now().astimezone(DEFAULT_TZ)
        return {
            "generated_at_cst": now_local.strftime("%Y-%m-%d %H:%M:%S"),
            "generated_at_utc": utc_now().astimezone(timezone.utc).isoformat(timespec="seconds"),
            "header": {
                "service_active": bool(facts.get("service_active")),
                "health_status": health_status,
                "issue_count": len(issues),
                "current_issue_count": current,
                "historical_issue_count": historical,
                "tick_age_seconds": tick_age,
                "paused": bool(facts.get("paused")),
                "quota": quota,
                "submissions": {
                    "total": counts.get("total", 0) + super_total,
                    "alpha_total": counts.get("total", 0),
                    "super_total": super_total,
                    "A": counts.get("A", 0),
                    "B": counts.get("B", 0),
                    "daily_min": int(config.get("submission.daily_min", 1)),
                    "daily_max": int(config.get("submission.daily_max", 4))
                    + int(config.get("superalpha.daily_max", 1)),
                    "alpha_daily_max": int(config.get("submission.daily_max", 4)),
                    "super_daily_max": int(config.get("superalpha.daily_max", 1)),
                },
                "cycle_end_cst": _cst(cycle.get("cycle_end"), "%m-%d %H:%M"),
                "cutoff_at_cst": _cst(cycle.get("cutoff_at"), "%m-%d %H:%M"),
                "seconds_to_reset": cycle.get("seconds_to_reset"),
            },
            "pipeline": pipeline,
            "last_sim": {
                "at_utc": last_sim_at,
                "at_cst": _cst(last_sim_at, "%m-%d %H:%M:%S"),
                "age_seconds": (
                    max(0, int((utc_now() - last_sim_dt).total_seconds()))
                    if last_sim_dt
                    else None
                ),
            },
        }

    return cache.get("summary", 5.0, factory)


def build_timeseries(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        with queries.connect_ro(config.db_path) as conn:
            return queries.timeseries(
                conn,
                platform_429_path=config.data_dir / "platform_429.json",
            )

    return cache.get("timeseries", 15.0, factory)


def build_research(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        with queries.connect_ro(config.db_path) as conn:
            return queries.research(conn)

    return cache.get("research", 10.0, factory)


def build_superalpha(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        with queries.connect_ro(config.db_path) as conn:
            return queries.superalpha(conn)

    return cache.get("superalpha", 10.0, factory)


def build_alpha(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        with queries.connect_ro(config.db_path) as conn:
            return queries.alpha_panel(conn)

    return cache.get("alpha", 10.0, factory)


def build_submission(config: Config, cache: TTLCache) -> dict[str, Any]:
    def factory() -> dict[str, Any]:
        with queries.connect_ro(config.db_path) as conn:
            return queries.submission(conn, config)

    return cache.get("submission", 10.0, factory)


def build_logs(config: Config, cache: TTLCache, lines: int = 100, filter_name: str = "all") -> dict[str, Any]:
    key = f"logs:{lines}:{filter_name}"

    def factory() -> dict[str, Any]:
        return queries.journal(config, lines=lines, filter_name=filter_name)

    return cache.get(key, 10.0, factory)


def build_boot(config: Config, cache: TTLCache) -> dict[str, Any]:
    builders = {
        "summary": lambda: build_summary(config, cache),
        "timeseries": lambda: build_timeseries(config, cache),
        "research": lambda: build_research(config, cache),
        "alpha": lambda: build_alpha(config, cache),
        "superalpha": lambda: build_superalpha(config, cache),
        "submission": lambda: build_submission(config, cache),
        "health": lambda: build_health(config, cache),
        "logs": lambda: build_logs(config, cache, lines=100),
    }
    boot: dict[str, Any] = {}
    for name, builder in builders.items():
        try:
            boot[name] = builder()
        except Exception as exc:  # noqa: BLE001 - degrade one panel, not the whole page
            LOGGER.exception("boot section failed: %s", name)
            boot[name] = {"error": str(exc)}
    return boot


# ---------------------------------------------------------------------------
# HTTP


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: Config) -> None:
        super().__init__(address, DashboardHandler)
        self.config = config
        self.cache = TTLCache()
        self.env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            autoescape=select_autoescape(["html", "xml"]),
        )


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "wq-dashboard/0.1"
    protocol_version = "HTTP/1.1"

    # -- responses ---------------------------------------------------------

    def _send(self, body: bytes, status: int = 200, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send(body, status=status, content_type="application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message, "status": status}, status=status)

    def _render_index(self) -> None:
        server: DashboardServer = self.server  # type: ignore[assignment]
        boot = build_boot(server.config, server.cache)
        boot_json = json.dumps(boot, ensure_ascii=False, default=str).replace("</", "<\\/")
        template = server.env.get_template("index.html")
        html = template.render(
            boot_json=boot_json,
            app_name="WQ_FACTORY",
            version="v0.1",
        )
        self._send(html.encode("utf-8"))

    # -- routing -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        server: DashboardServer = self.server  # type: ignore[assignment]
        config = server.config
        cache = server.cache

        try:
            if path == "/":
                self._render_index()
                return
            if path == "/favicon.ico":
                self._send(b"", status=204, content_type="image/x-icon")
                return
            if path.startswith("/static/"):
                self._serve_static(path.removeprefix("/static/"))
                return
            if path == "/api/summary":
                self._json(build_summary(config, cache))
                return
            if path == "/api/timeseries":
                self._json(build_timeseries(config, cache))
                return
            if path == "/api/research":
                self._json(build_research(config, cache))
                return
            if path == "/api/alpha":
                self._json(build_alpha(config, cache))
                return
            if path == "/api/superalpha":
                self._json(build_superalpha(config, cache))
                return
            if path == "/api/submission":
                self._json(build_submission(config, cache))
                return
            if path == "/api/health":
                self._json(build_health(config, cache))
                return
            if path == "/api/logs":
                try:
                    lines = int((query.get("lines") or ["100"])[0])
                except ValueError:
                    lines = 100
                filter_name = (query.get("filter") or ["all"])[0]
                self._json(build_logs(config, cache, lines=lines, filter_name=filter_name))
                return
            if path == "/api/refresh":
                cache.invalidate()
                self._json({"ok": True})
                return
            if path == "/healthz":
                self._json({"ok": True})
                return
            self._error(HTTPStatus.NOT_FOUND, f"not found: {path}")
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("request failed: %s", path)
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def _serve_static(self, name: str) -> None:
        candidate = (STATIC_DIR / name).resolve()
        if STATIC_DIR.resolve() not in candidate.parents or not candidate.is_file():
            self._error(HTTPStatus.NOT_FOUND, "static file not found")
            return
        content_type = STATIC_TYPES.get(candidate.suffix, "application/octet-stream")
        self._send(candidate.read_bytes(), content_type=content_type)

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="wq-factory read-only dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="bind port (default: 8787)")
    parser.add_argument("--root", default=None, help="wq-factory project root")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    config = load_config(Path(args.root) if args.root else None)
    server = DashboardServer((args.host, args.port), config)
    LOGGER.info("wq-dashboard listening on http://%s:%s (db=%s)", args.host, args.port, config.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
