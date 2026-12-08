#!/usr/bin/env python3
"""WQ BRAIN 论坛实时检索（本地，无需云端/浏览器）。

原理：
  1. 用 credentials.json 调 api.worldquantbrain.com 登录，拿到平台 JWT。
  2. 调 /authentication/support 的 SSO 交换，手动跟随跳转链
     (api -> worldquantbrain.zendesk.com/access/jwt?jwt=... -> support/access/return_to?challenge=... -> topics)。
  3. 这样 Zendesk 会话 cookie 才真正落地，/api/v2/users/me.json 返回本人而非 Anonymous。
  4. 之后所有请求走 Zendesk /api/v2，绕开被 Cloudflare 挡的 HTML 页面。

关键坑：
  - 必须 s.trust_env = False，否则 mihomo 的 HTTP 代理会让 Cloudflare 返回 403。
  - GET 请求不要带 X-CSRF-Token，带了会 401。
  - 跳转链不能让 requests 自动跟随，逐跳跟随才能拿到会话 cookie。

用法：
  python3 scripts/forum.py search "D1 Orthogonal Theme"
  python3 scripts/forum.py read 44310574629879
  python3 scripts/forum.py topics
"""
from __future__ import annotations

import base64
import json
import pathlib
import re
import sys

import requests

BASE = "https://support.worldquantbrain.com"
TOPICS = f"{BASE}/hc/en-us/community/topics"
DEFAULT_CREDS = pathlib.Path.home() / ".config/opencode/cnhkmcp/credentials.json"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    text = re.sub(r"</p>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def build_session(creds_path: pathlib.Path | None = None) -> requests.Session:
    creds_file = creds_path or DEFAULT_CREDS
    creds = json.loads(creds_file.read_text(encoding="utf-8"))
    s = requests.Session()
    # 必须绕过系统代理，否则 Cloudflare 403。
    s.trust_env = False
    s.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    basic = base64.b64encode(f"{creds['email']}:{creds['password']}".encode()).decode()
    auth = s.post(
        "https://api.worldquantbrain.com/authentication",
        headers={"Authorization": f"Basic {basic}"},
        timeout=30,
    )
    if auth.status_code != 201:
        raise RuntimeError(f"平台登录失败: HTTP {auth.status_code} {auth.text[:200]}")

    s.get(f"{BASE}/", timeout=60)  # 拿 Cloudflare cookie

    current = "https://api.worldquantbrain.com/authentication/support"
    for hop in range(8):
        resp = s.get(
            current,
            params={"return_to": TOPICS} if hop == 0 else None,
            timeout=60,
            allow_redirects=False,
        )
        location = resp.headers.get("Location", "")
        if resp.status_code in (301, 302, 303, 307, 308) and location:
            current = location if location.startswith("http") else BASE + location
            continue
        break
    return s


def api(session: requests.Session, path: str, params: dict | None = None) -> requests.Response:
    return session.get(
        BASE + path,
        params=params,
        headers={"Accept": "application/json", "Origin": BASE, "Referer": TOPICS},
        timeout=60,
    )


def verify(session: requests.Session) -> dict:
    resp = api(session, "/api/v2/users/me.json")
    user = resp.json().get("user", {}) if resp.status_code == 200 else {}
    if not user.get("id"):
        raise RuntimeError("论坛会话是匿名状态，SSO 未生效")
    return user


def cmd_search(query: str, limit: int = 10) -> int:
    s = build_session()
    user = verify(s)
    print(f"# 登录身份: {user['name']} ({user.get('role')})\n")
    resp = api(
        s,
        "/api/v2/help_center/community_posts/search.json",
        {"query": query, "per_page": limit},
    )
    if resp.status_code != 200:
        print(f"搜索失败: HTTP {resp.status_code} {resp.text[:200]}")
        return 1
    results = resp.json().get("results", [])
    print(f"# 关键词 «{query}» 命中 {len(results)} 条\n")
    for p in results:
        print(f"[{p.get('id')}] {str(p.get('created_at'))[:10]}  {p.get('title')}")
        url = str(p.get("html_url") or "")
        print(f"  {url if url.startswith('http') else BASE + url}")
        body = _strip_html(str(p.get("details") or ""))[:200]
        if body:
            print(f"  {body}")
        print()
    return 0


def cmd_read(post_id: str) -> int:
    s = build_session()
    verify(s)
    resp = api(s, f"/api/v2/community/posts/{post_id}.json")
    if resp.status_code != 200:
        print(f"读取失败: HTTP {resp.status_code} {resp.text[:300]}")
        return 1
    post = resp.json().get("post", {})
    print(f"# {post.get('title')}")
    print(f"# {post.get('created_at')}  {post.get('html_url')}")
    print()
    print(_strip_html(str(post.get("details") or "")))

    comments = api(s, f"/api/v2/community/posts/{post_id}/comments.json", {"per_page": 50})
    if comments.status_code == 200:
        items = comments.json().get("comments", [])
        if items:
            print(f"\n{'=' * 60}\n# 评论 {len(items)} 条\n")
            for c in items:
                print(f"--- {c.get('created_at')} ---")
                print(_strip_html(str(c.get("body") or "")))
                print()
    return 0


def cmd_topics() -> int:
    s = build_session()
    verify(s)
    resp = api(s, "/api/v2/community/topics.json", {"per_page": 30})
    if resp.status_code != 200:
        print(f"失败: HTTP {resp.status_code}")
        return 1
    for t in resp.json().get("topics", []):
        print(f"[{t.get('id')}] {t.get('name')}  posts={t.get('post_count')}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "search":
        return cmd_search(argv[2] if len(argv) > 2 else "orthogonal")
    if cmd == "read":
        if len(argv) < 3:
            print("需要帖子 id")
            return 2
        return cmd_read(argv[2])
    if cmd == "topics":
        return cmd_topics()
    print(f"未知命令: {cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
