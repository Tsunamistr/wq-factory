"""Convert a base64 vmess subscription into a mihomo/Clash config.

The subscription URL is read from a private file, never from the repository.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib3
from pathlib import Path

import requests
import yaml

SUBSCRIPTION_FILE = Path("~/.config/opencode/wq-factory/proxy_subscription.txt").expanduser()
OUTPUT = Path("~/.config/mihomo/config.yaml").expanduser()

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def fetch_subscription(url: str) -> str:
    response = requests.get(url, timeout=30, verify=False)
    response.raise_for_status()
    raw = b"".join(response.content.split())
    padded = raw + b"=" * (-len(raw) % 4)
    return base64.b64decode(padded).decode("utf-8", errors="ignore")


def parse_vmess(link: str) -> dict | None:
    payload = link.split("://", 1)[1]
    padded = payload + "=" * (-len(payload) % 4)
    try:
        data = json.loads(base64.b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    server = str(data.get("add") or "").strip()
    port = data.get("port")
    uuid = str(data.get("id") or "").strip()
    if not server or not port or not uuid:
        return None
    name = str(data.get("ps") or server)[:60]
    network = str(data.get("net") or "tcp")
    tls = str(data.get("tls") or "") == "tls"
    proxy = {
        "name": name,
        "type": "vmess",
        "server": server,
        "port": int(port),
        "uuid": uuid,
        "alterId": int(data.get("aid") or 0),
        "cipher": "auto",
        "udp": True,
        "tls": tls,
        "skip-cert-verify": True,
        "network": network,
    }
    host = str(data.get("host") or "").strip()
    path = str(data.get("path") or "").strip()
    sni = str(data.get("sni") or "").strip()
    if sni:
        proxy["servername"] = sni
    if network == "ws":
        proxy["ws-opts"] = {
            "path": path or "/",
            "headers": {"Host": host} if host else {},
        }
    elif network == "grpc":
        proxy["grpc-opts"] = {"grpc-service-name": path or ""}
    elif network == "h2":
        proxy["h2-opts"] = {
            "path": path or "/",
            "host": [host] if host else [],
        }
    return proxy


def build_config(proxies: list[dict]) -> dict:
    names = [proxy["name"] for proxy in proxies]
    rules = [
        "DOMAIN-SUFFIX,forum.worldquantbrain.com,PROXY",
        "DOMAIN-SUFFIX,worldquantbrain.com,DIRECT",
        "DOMAIN-SUFFIX,google.com,PROXY",
        "DOMAIN-SUFFIX,googleapis.com,PROXY",
        "DOMAIN-SUFFIX,gstatic.com,PROXY",
        "DOMAIN-SUFFIX,scholar.google.com,PROXY",
        "DOMAIN-SUFFIX,ssrn.com,PROXY",
        "DOMAIN-SUFFIX,sciencedirect.com,PROXY",
        "DOMAIN-SUFFIX,jstor.org,PROXY",
        "DOMAIN-SUFFIX,springer.com,PROXY",
        "DOMAIN-SUFFIX,wiley.com,PROXY",
        "DOMAIN-SUFFIX,tandfonline.com,PROXY",
        "DOMAIN-SUFFIX,arxiv.org,DIRECT",
        "DOMAIN-SUFFIX,openalex.org,DIRECT",
        "MATCH,PROXY",
    ]
    return {
        "mixed-port": 7890,
        "allow-lan": False,
        "bind-address": "127.0.0.1",
        "mode": "rule",
        "log-level": "info",
        "external-controller": "127.0.0.1:9090",
        "proxies": proxies,
        "proxy-groups": [
            {"name": "PROXY", "type": "select", "proxies": ["AUTO"] + names},
            {
                "name": "AUTO",
                "type": "url-test",
                "proxies": names,
                "url": "http://www.gstatic.com/generate_204",
                "interval": 300,
            },
        ],
        "rules": rules,
    }


def main() -> int:
    if not SUBSCRIPTION_FILE.exists():
        print(f"missing {SUBSCRIPTION_FILE}", file=sys.stderr)
        return 1
    url = SUBSCRIPTION_FILE.read_text(encoding="utf-8").strip()
    text = fetch_subscription(url)
    links = [line.strip() for line in text.splitlines() if line.strip().startswith("vmess://")]
    proxies = []
    seen = set()
    skip_keywords = ("剩余流量", "套餐到期", "过滤掉", "官网", "订阅", "到期", "流量")
    for link in links:
        proxy = parse_vmess(link)
        if not proxy:
            continue
        name = proxy["name"]
        if any(keyword in name for keyword in skip_keywords):
            continue
        if name in seen:
            name = f"{name}-{len(seen)}"
            proxy["name"] = name
        seen.add(name)
        proxies.append(proxy)
    if not proxies:
        print("no vmess nodes parsed", file=sys.stderr)
        return 1
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(yaml.safe_dump(build_config(proxies), allow_unicode=True, sort_keys=False), encoding="utf-8")
    OUTPUT.chmod(0o600)
    print(f"wrote {OUTPUT} with {len(proxies)} nodes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
