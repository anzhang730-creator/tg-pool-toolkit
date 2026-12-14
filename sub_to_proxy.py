"""sub_to_proxy.py — 把 v2ray 订阅转成本地 SOCKS5 端口 + data/proxies.txt。

一个 sing-box 进程里 N 个 socks inbound, 每个 inbound 单独路由到自己的 outbound,
这样注册机的 ProxyPool 直接吃 127.0.0.1:17xxx 这批 socks5 端口。

用法:
  python sub_to_proxy.py --sub <URL> --out data/proxies-exp.txt --start-port 17100
  python sub_to_proxy.py --sub <URL> --config .build/sb-full.json --print-only
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import ssl
import sys
from pathlib import Path

import aiohttp

from node_test import (
    COUNTRIES, b64d, country_of, fetch, free_port, outbound, parse_nodes,
)

# 节点国家 -> 接码平台国家名
SMS_COUNTRY = {
    "印度": "india", "印尼": "indonesia", "菲律宾": "philippines",
    "越南": "vietnam", "美国": "usa", "英国": "uk", "日本": "japan",
    "新加坡": "singapore", "香港": "hongkong", "台湾": "taiwan",
    "德国": "germany", "俄国": "russia", "马来": "malaysia", "泰国": "thailand",
    "土耳其": "turkey", "韩国": "korea", "未知": "unknown",
}


def node_name(n: dict) -> str:
    return n.get("name") or (n.get("cfg", {}) or {}).get("ps", "")


def build(selected: list[dict], start_port: int) -> tuple[dict, list[str]]:
    inbounds, outbounds, rules, lines = [], [], [], []
    port = start_port
    for i, n in enumerate(selected):
        try:
            ob = outbound(n)
        except Exception:
            continue
        ob["tag"] = f"ob-{i}"
        tag = f"in-{i}"
        inbounds.append({"type": "socks", "tag": tag, "listen": "127.0.0.1",
                         "listen_port": port})
        outbounds.append(ob)
        rules.append({"inbound": [tag], "outbound": ob["tag"]})
        country = SMS_COUNTRY.get(country_of(node_name(n)), "unknown")
        lines.append(f"127.0.0.1:{port}:::{country}   # {node_name(n)[:40]}")
        port += 1
    cfg = {
        "log": {"level": "warn"},
        "inbounds": inbounds,
        "outbounds": outbounds + [{"type": "direct", "tag": "direct"}],
        "route": {"rules": rules, "final": "direct"},
    }
    return cfg, lines


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sub", required=True)
    ap.add_argument("--out", default="data/proxies-exp.txt")
    ap.add_argument("--config", default=".build/sb-full.json")
    ap.add_argument("--start-port", type=int, default=17100)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--print-only", action="store_true")
    a = ap.parse_args()

    raw = await fetch(a.sub)
    nodes = parse_nodes(raw)
    if a.limit:
        nodes = nodes[: a.limit]
    cfg, lines = build(nodes, a.start_port)

    Path(a.config).parent.mkdir(parents=True, exist_ok=True)
    Path(a.config).write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"配置已写 {a.config}: {len(cfg['inbounds'])} 个 socks inbound, "
          f"端口 {a.start_port}..{a.start_port + len(cfg['inbounds']) - 1}")

    if not a.print_only:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"代理清单已写 {a.out}: {len(lines)} 行")
        print("起服务: .build\\bin\\sing-box.exe run -c " + a.config)
    else:
        print("\n".join(lines[:10]))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))