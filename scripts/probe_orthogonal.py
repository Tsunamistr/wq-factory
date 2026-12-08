#!/usr/bin/env python3
"""探测 D1 Orthogonal 主题命中条件。

假设：主题命中主要由「区域 + 数据集 + 中性化」决定，与表达式细节关系不大。
做法：固定一个中性化/区域组合，用同一批字段生成多个表达式，跑模拟，
      然后查询每个 alpha 的 MATCHES_THEMES 是否为 PASS。

用法：
  python3 scripts/probe_orthogonal.py --region ASI --universe MINVOL1M --dataset imb5 --neut SLOW
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wq_factory.config import load_config  # noqa: E402
from wq_factory.platform.client import PlatformClient  # noqa: E402
from wq_factory.platform.settings import canonical_settings  # noqa: E402


def wait_simulation(client: PlatformClient, location: str, timeout: float = 900.0) -> dict | None:
    """Poll a simulation until it finishes; return the alpha location."""
    deadline = time.time() + timeout
    delay = 5.0
    while time.time() < deadline:
        try:
            resp = client.get_simulation(location)
        except Exception as exc:  # noqa: BLE001
            print(f"    poll error: {str(exc)[:80]}", flush=True)
            time.sleep(delay)
            continue
        status = resp.headers.get("Retry-After")
        if status:
            time.sleep(float(status))
            continue
        if resp.status_code == 200:
            body = resp.json()
            if body.get("status") in ("COMPLETE", "WARNING", "ERROR", "FAIL"):
                return body
        time.sleep(delay)
    return None


def alpha_id_from(body: dict) -> str | None:
    for key in ("alpha", "alphaId", "id"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
    loc = str(body.get("location") or "")
    if "/alphas/" in loc:
        return loc.rstrip("/").rsplit("/", 1)[-1]
    return None


def theme_status(client: PlatformClient, alpha_id: str) -> dict:
    """Read the real MATCHES_THEMES verdict for an alpha."""
    for _ in range(6):
        try:
            ch = client.get_alpha_check(alpha_id)
        except Exception:  # noqa: BLE001
            time.sleep(5)
            continue
        checks = ch.get("is", {}).get("checks") or ch.get("checks") or []
        mt = next((x for x in checks if x.get("name") == "MATCHES_THEMES"), None)
        if mt:
            return mt
        time.sleep(8)
    return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="ASI")
    ap.add_argument("--universe", default="MINVOL1M")
    ap.add_argument("--dataset", default="imb5")
    ap.add_argument("--neut", default="SLOW")
    ap.add_argument("--decay", type=int, default=4)
    ap.add_argument("--expressions", nargs="*", default=None)
    args = ap.parse_args()

    cfg = load_config()
    client = PlatformClient.from_config(cfg)

    expressions = args.expressions or [
        "ts_scale(close, 120)",
        "rank(volume / ts_mean(volume, 20))",
        "ts_zscore(returns, 60)",
        "rank(ts_delta(close, 5))",
    ]

    settings = canonical_settings(
        {
            "instrumentType": "EQUITY",
            "region": args.region,
            "universe": args.universe,
            "delay": 1,
            "decay": args.decay,
            "neutralization": args.neut,
            "truncation": 0.08,
            "pasteurization": "ON",
            "unitHandling": "VERIFY",
            "nanHandling": "OFF",
            "maxTrade": "ON",
            "maxPosition": "OFF",
            "language": "FASTEXPR",
            "visualization": False,
            "testPeriod": "P0Y0M",
        }
    )

    print(f"# 探测 region={args.region} universe={args.universe} neut={args.neut} decay={args.decay}")
    print(f"# 表达式数={len(expressions)}\n")

    results = []
    for expr in expressions:
        payload = {"type": "REGULAR", "settings": settings, "regular": expr}
        try:
            location = client.create_simulation(payload)
        except Exception as exc:  # noqa: BLE001
            print(f"[{expr[:50]}] 创建失败: {str(exc)[:120]}")
            results.append({"expr": expr, "status": "CREATE_FAIL", "detail": str(exc)[:200]})
            continue
        print(f"[{expr[:50]}] 已提交 {location}", flush=True)
        body = wait_simulation(client, location)
        if not body:
            results.append({"expr": expr, "status": "TIMEOUT"})
            print("    超时\n")
            continue
        aid = alpha_id_from(body)
        if not aid:
            results.append({"expr": expr, "status": "NO_ALPHA", "detail": json.dumps(body)[:200]})
            print(f"    无 alpha: {json.dumps(body)[:150]}\n")
            continue
        sim = body.get("is") or {}
        mt = theme_status(client, aid)
        verdict = str(mt.get("result") or "?")
        results.append(
            {
                "expr": expr,
                "alpha": aid,
                "sharpe": sim.get("sharpe"),
                "fitness": sim.get("fitness"),
                "themes": verdict,
                "theme_names": [t.get("name") for t in (mt.get("themes") or [])],
            }
        )
        print(f"    alpha={aid} Sharpe={sim.get('sharpe')} Fit={sim.get('fitness')} THEMES={verdict}")
        for t in (mt.get("themes") or []):
            print(f"      {t.get('multiplier')}x {t.get('name')}")
        print()

    print("\n=== 汇总 ===")
    for r in results:
        print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
