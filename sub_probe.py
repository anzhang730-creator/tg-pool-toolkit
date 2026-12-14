"""sub_probe.py — 解析 v2ray 订阅并测节点存活。

用法: python sub_probe.py <订阅URL或本地文件> [并发]
输出: 每节点 协议/地址/端口/名称/TCP连通耗时, 末尾按国家关键字汇总。
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import ssl
import sys
import time
from collections import Counter
from urllib.parse import parse_qs, unquote, urlsplit

import aiohttp

UA = "v2rayN/6.31"
COUNTRIES = {
    "香港": ("hk", "hong", "香港"), "台湾": ("tw", "taiwan", "台湾"),
    "日本": ("jp", "japan", "日本"), "新加坡": ("sg", "singapore", "新加坡"),
    "美国": ("us", "united states", "美国"), "韩国": ("kr", "korea", "韩国"),
    "印尼": ("id", "indonesia", "印尼"), "印度": ("in", "india", "印度"),
    "菲律宾": ("ph", "philippines", "菲律宾"), "越南": ("vn", "vietnam", "越南"),
    "马来": ("my", "malaysia", "马来"), "泰国": ("th", "thailand", "泰国"),
    "德国": ("de", "germany", "德国"), "英国": ("gb", "uk", "united kingdom", "英国"),
    "俄国": ("ru", "russia", "俄国"), "土耳其": ("tr", "turkey", "土耳其"),
}


def b64d(s: str) -> str:
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", "replace")


def parse_node(line: str) -> dict | None:
    line = line.strip()
    if line.startswith("vmess://"):
        try:
            cfg = json.loads(b64d(line[8:]))
        except Exception:
            return None
        return {"proto": "vmess", "host": cfg.get("add"), "port": int(cfg.get("port", 0)),
                "name": cfg.get("ps", ""), "tls": cfg.get("tls", ""), "net": cfg.get("net", "")}
    if line.startswith("vless://") or line.startswith("trojan://"):
        proto = "vless" if line.startswith("vless://") else "trojan"
        u = urlsplit(line)
        q = parse_qs(u.query)
        return {"proto": proto, "host": u.hostname, "port": u.port or 0,
                "name": unquote(u.fragment or ""), "tls": (q.get("security") or [""])[0],
                "net": (q.get("type") or [""])[0], "sni": (q.get("sni") or [""])[0]}
    if line.startswith("ss://"):
        u = urlsplit(line)
        return {"proto": "ss", "host": u.hostname, "port": u.port or 0,
                "name": unquote(u.fragment or ""), "tls": "", "net": ""}
    return None


def country_of(name: str, host: str) -> str:
    text = f"{name} {host}".lower()
    for label, keys in COUNTRIES.items():
        for k in keys:
            # 两位国家码必须整词匹配, 否则 "in" 会命中 "linuxlh.xin"
            if len(k) == 2:
                if re.search(rf"(?<![a-z0-9]){k}(?![a-z0-9])", text):
                    return label
            elif k in text:
                return label
    return "未知"


async def tcp_ping(host: str, port: int, timeout: float = 4.0) -> float | None:
    t0 = time.perf_counter()
    try:
        fut = asyncio.open_connection(host, port)
        _reader, writer = await asyncio.wait_for(fut, timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return (time.perf_counter() - t0) * 1000
    except Exception:
        return None


async def load_nodes(src: str) -> list[dict]:
    if src.startswith("http"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        async with aiohttp.ClientSession(
            headers={"User-Agent": UA},
            connector=aiohttp.TCPConnector(ssl=ctx),
        ) as s:
            async with s.get(src, timeout=aiohttp.ClientTimeout(total=40)) as r:
                raw = await r.text(errors="replace")
    else:
        raw = open(src, encoding="utf-8").read()

    body = raw.strip()
    if "://" not in body:
        body = b64d(body)
    nodes = [n for line in body.splitlines() if (n := parse_node(line))]
    return nodes


async def main() -> int:
    src = sys.argv[1]
    concurrency = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    nodes = await load_nodes(src)
    if not nodes:
        print("没解析出节点")
        return 1

    sem = asyncio.Semaphore(concurrency)

    async def one(n: dict) -> dict:
        async with sem:
            ms = await tcp_ping(n["host"], n["port"])
        n["ms"] = ms
        n["country"] = country_of(n["name"], n["host"])
        return n

    t0 = time.perf_counter()
    done = await asyncio.gather(*(one(n) for n in nodes))
    wall = time.perf_counter() - t0

    alive = [n for n in done if n["ms"] is not None]
    print(f"节点总数 {len(done)}  存活 {len(alive)}  总耗时 {wall:.1f}s  并发 {concurrency}")
    by_country = Counter(n["country"] for n in done)
    ok_country = Counter(n["country"] for n in alive)
    print(f"{'国家':<6}{'总数':>5}{'存活':>5}")
    for c, total in by_country.most_common():
        print(f"{c:<6}{total:>5}{ok_country.get(c, 0):>5}")

    print("\n最快的 15 个:")
    for n in sorted(alive, key=lambda x: x["ms"])[:15]:
        print(f"  {n['ms']:7.0f}ms {n['proto']:<6} {n['host']}:{n['port']:<6} "
              f"tls={n['tls'] or '-':<8} {n['name'][:40]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))