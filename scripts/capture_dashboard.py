#!/usr/bin/env python3
"""Capture dashboard screenshots for the README.

Requires the dashboard to be running on 127.0.0.1:8787 and Playwright's
chromium installed (`playwright install chromium`).

Only the SVG/HTML is captured; no data is exported. Whatever the dashboard
renders at capture time is what ends up in the image, so review the result
before publishing.
"""
from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:8787/"
OUT_DIR = Path(__file__).resolve().parents[1] / "assets"


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1100}, device_scale_factor=2)
        page.goto(URL, wait_until="networkidle", timeout=60000)
        # The panels fill in from /api/* calls; give them a moment to settle.
        page.wait_for_timeout(6000)
        page.screenshot(path=str(OUT_DIR / "dashboard.png"), full_page=False)
        page.screenshot(path=str(OUT_DIR / "dashboard-full.png"), full_page=True)
        browser.close()
    for f in sorted(OUT_DIR.glob("dashboard*.png")):
        print(f"{f}  {f.stat().st_size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
