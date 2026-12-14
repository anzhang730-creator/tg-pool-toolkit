"""probe_open_id.py v3 — 按印尼住宅 ISP 的 ASN 扒开放代理, 三关筛。

思路: 别用 protocol="socks5" && country="ID" 全量(那批 99% 是机房 + 要认证),
直接按住宅运营商的 ASN 拉, 命中率会高得多。ASN 实测存量:
    AS7713 Telkom/IndiHome  socks5 463    http 97,764
    AS23693 Telkomsel      socks5 9      http 12,738
    AS17451 Biznet         socks5 98     http 38,786
    AS4800 Lintasarta      socks5 73     http 8,401
    AS4761 Indosat         socks5 14     http 540
    AS24203 XL Axiata      socks5 0      http 33
用法: python probe_open_id.py [--pages 2]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import os
import time
import urllib.request
from pathlib import Path

import aiohttp

AK = os.environ.get("FOFA_AK", "")
BASE = os.environ.get("FOFA_BASE", "http://127.0.0.1:34567")
FIELDS = "ip,port,protocol,isp,asn"
ASNS = [
    (7713, "Telkom/IndiHome"), (23693, "Telkomsel"), (17451, "Biznet"),
    (4800, "Lintasarta"), (4761, "Indosat"), (24203, "XL Axiata"),
]


def fofa(query: str, size: int = 100, page: int = 1) -> dict:
    q = base64.b64encode(query.encode()).decode()
    url = (f"{BASE}/api/v1/search/all?key={AK}&qbase64={q}&size={size}"
           f"&page={page}&fields={FIELDS}")
    with urllib.request.urlopen(url, timeout=45) as r:
        return json.loads(r.read().decode())


def collect(pages: int) -> list[dict]:
    found: dict[tuple[str, int], dict] = {}
    for asn, label in ASNS:
        for proto in ("socks5", "http"):
            query = f'country="ID" && asn="{asn}" && protocol="{proto}"'
            for page in range(1, pages + 1):
                try:
                    d = fofa(query, 100, page)
                except Exception as exc:
                    print(f"[FOFA] AS{asn} {proto} p{page} ERR {type(exc).__name__}")
                    break
                rows = d.get("results") or []
                for row in rows:
                    ip, port, p, isp, a = (list(row) + [""] * 5)[:5]
                    if not ip or not str(port).isdigit():
                        continue
                    found.setdefault((ip, int(port)), {
                        "ip": ip, "port": int(port), "proto": (p or proto).lower(),
                        "isp": isp or label, "asn": str(a or asn)})
                print(f"[FOFA] AS{asn:<6} {proto:6s} p{page} got={len(rows):>3} total={d.get('size')}")
                if len(rows) < 100:
                    break
    return list(found.values())


async def diag(item: dict, timeout: float = 6.0) -> dict:
    """socks5: 握手+CONNECT 码必须 0; http: CONNECT 必须 200。"""
    host, port, proto = item["ip"], item["port"], item["proto"]
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except Exception as exc:
        item["gate"] = f"tcp:{type(exc).__name__}"
        return item
    try:
        if proto.startswith("socks"):
            writer.write(bytes([5, 1, 0]))
            await writer.drain()
            head = await asyncio.wait_for(reader.readexactly(2), timeout)
            if head[0] != 5:
                item["gate"] = "not-socks5"
                return item
            if head[1] != 0:
                item["gate"] = f"auth({head[1]})"
                return item
            writer.write(bytes([5, 1, 0, 1, 1, 1, 1, 1]) + (443).to_bytes(2, "big"))
            await writer.drain()
            rep = await asyncio.wait_for(reader.readexactly(4), timeout)
            item["gate"] = f"connect({rep[1]})"
            item["passed"] = rep[1] == 0
            return item
        # http 代理: CONNECT 方法看是否放行
        writer.write(b"CONNECT 1.1.1.1:443 HTTP/1.1\r\nHost: 1.1.1.1:443\r\n\r\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
        item["gate"] = line.decode("latin1").strip()[:40] or "empty"
        item["passed"] = b" 200" in line
        return item
    except Exception as exc:
        item["gate"] = f"hand:{type(exc).__name__}"
        return item
    finally:
        writer.close()


async def egress(item: dict, timeout: float = 9.0) -> dict:
    t0 = time.perf_counter()
    url = f"{'socks5' if item['proto'].startswith('socks') else 'http'}://{item['ip']}:{item['port']}"
    try:
        if item["proto"].startswith("socks"):
            from aiohttp_socks import ProxyConnector

            connector = ProxyConnector.from_url(url, rdns=True)
            async with aiohttp.ClientSession(
                connector=connector, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as s:
                async with s.get("http://ip-api.com/json/?fields=query,countryCode,isp,as") as r:
                    data = await r.json(content_type=None)
        else:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.get("http://ip-api.com/json/?fields=query,countryCode,isp,as",
                                 proxy=url) as r:
                    data = await r.json(content_type=None)
        item.update({"ok": str(data.get("countryCode")) == "ID",
                     "exit": str(data.get("query") or ""),
                     "exit_isp": str(data.get("isp") or ""),
                     "ms": int((time.perf_counter() - t0) * 1000)})
    except Exception as exc:
        item.update({"ok": False, "ms": -1, "err": type(exc).__name__})
    return item


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=2)
    a = ap.parse_args()

    items = collect(a.pages)
    print(f"\n候选 {len(items)} 个 (住宅 ASN), 第一关协议握手...")
    sem = asyncio.Semaphore(120)

    async def d(it: dict) -> dict:
        async with sem:
            return await diag(it)

    t0 = time.perf_counter()
    items = await asyncio.gather(*(d(it) for it in items))
    passed = [it for it in items if it.get("passed")]
    gates: dict[str, int] = {}
    for it in items:
        k = (it.get("gate") or "?").split("(")[0].split(":")[0]
        gates[k] = gates.get(k, 0) + 1
    print(f"握手 {time.perf_counter()-t0:.0f}s  放行 {len(passed)}/{len(items)}  分布 {gates}")

    if not passed:
        return 0

    print(f"第二关真实出网 {len(passed)} 个...")
    sem2 = asyncio.Semaphore(40)

    async def e(it: dict) -> dict:
        async with sem2:
            return await egress(it)

    checked = await asyncio.gather(*(e(it) for it in passed))
    live = sorted([it for it in checked if it.get("ok")], key=lambda x: x["ms"])
    print(f"\n可用 {len(live)}/{len(passed)}")
    print(f"{'延迟':>6} {'节点':<24}{'协议':<7}{'出口ISP':<30}{'ASN'}")
    for it in live[:30]:
        print(f"{it['ms']:>5}ms {it['ip']+':'+str(it['port']):<24}"
              f"{it['proto'][:6]:<7}{it.get('exit_isp','')[:28]:<30}AS{it.get('asn')}")

    Path("data").mkdir(exist_ok=True)
    with open("data/proxies-id.txt", "w", encoding="utf-8") as f:
        f.write("# FOFA 印尼住宅 ASN 开放代理, 已过握手+出网两关, 出口 countryCode=ID\n")
        for it in live:
            scheme = "socks5" if it["proto"].startswith("socks") else "http"
            f.write(f"{it['ip']}:{it['port']}:::indonesia:{scheme}   # {it['ms']}ms "
                    f"{it.get('exit_isp','')[:20]} AS{it.get('asn')}\n")
    Path(".build").mkdir(exist_ok=True)
    json.dump(live, open(".build/fofa_id.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"\n已写 data/proxies-id.txt: {len(live)} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))