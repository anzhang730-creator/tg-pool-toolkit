"""probe_1024.py v2 — 1024proxy 全链路探测: 提取接口 -> 网关鉴权 -> 出口国。

背景(实测):
  * 提取接口 /white/api 是纯 IP 白名单, 只返回 host:port, 不带账号
  * 网关 403 有三种口味:
        msg: forbidden ip=<你的IP> not supported        -> 该 IP 在白名单里但不被接受(加错池/段不支持)
        msg: user forbidden,userip=<IP>,info=auth fail  -> 需要用户名密码, 当前没带
        HTTP/1.1 200 xxx                                -> 通了
  * 网关账号格式: 用户名-region-<两位国家码>-sid-<6-8位>-t-<3-30>:密码

用法:
    # 1. 只看有哪些地区有货
    python probe_1024.py
    # 2. 带上面板里的用户名密码, 全链路实测出口国
    python probe_1024.py --user 你的用户名 --pwd 你的密码 --region 360 608 764
    # 3. 优质住宅套餐
    python probe_1024.py --premium --user ... --pwd ...
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import secrets
import socket
import string
import time
import urllib.request
from typing import Any

import aiohttp

BASE = "https://white.1024proxy.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}

# ISO 3166-1 numeric -> (alpha2, 中文名)
ISO: dict[int, tuple[str, str]] = {
    360: ("id", "印尼"), 764: ("th", "泰国"), 704: ("vn", "越南"), 608: ("ph", "菲律宾"),
    458: ("my", "马来"), 702: ("sg", "新加坡"), 392: ("jp", "日本"), 840: ("us", "美国"),
    344: ("hk", "香港"), 158: ("tw", "台湾"), 410: ("kr", "韩国"), 356: ("in", "印度"),
    643: ("ru", "俄国"), 792: ("tr", "土耳其"), 36: ("au", "澳洲"), 250: ("fr", "法国"),
    276: ("de", "德国"), 826: ("gb", "英国"), 124: ("ca", "加拿大"), 76: ("br", "巴西"),
}


def api_url(region: str, premium: bool, num: int = 1, keep: int = 10,
            fmt: int = 1, kind: str = "txt") -> str:
    path = "/premium/white/api" if premium else "/white/api"
    return f"{BASE}{path}?region={region}&num={num}&time={keep}&format={fmt}&type={kind}"


def fetch(url: str, timeout: float = 20.0) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            return r.read().decode("utf-8", "replace").strip()
    except Exception as exc:
        return f"__ERR__ {type(exc).__name__}"


def parse_gateways(body: str) -> list[str]:
    out: list[str] = []
    if body.startswith("["):
        try:
            for item in json.loads(body):
                out.append(f"{item['host']}:{item['port']}")
        except Exception:
            pass
        return out
    for line in body.splitlines():
        line = line.strip().strip('",')
        if re.fullmatch(r"[\w.\-]+:\d{2,5}", line):
            out.append(line)
    return out


def sid(n: int = 8) -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def gateway_route(host: str, port: int, user: str, pwd: str, iso2: str,
                  keep: int = 10, session: str | None = None,
                  timeout: float = 12.0) -> tuple[bool, str]:
    """穿过 HTTP 代理网关拉一次出口 IP, 返回 (是否成功, 详情)。"""
    auth = base64.b64encode(f"{user}-region-{iso2}-sid-{session}-t-{keep}:{pwd}".encode()).decode()
    req = ("GET http://ip-api.com/json/?fields=query,countryCode,isp,as HTTP/1.1\r\n"
           "Host: ip-api.com\r\n"
           f"Proxy-Authorization: Basic {auth}\r\n\r\n").encode()
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((host, port), timeout)
        s.settimeout(timeout)
        s.sendall(req)
        data = b""
        while len(data) < 4096:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
            if b"\r\n\r\n" in data and b"}" in data.split(b"\r\n\r\n", 1)[1]:
                break
        s.close()
    except Exception as exc:
        return False, f"{type(exc).__name__}"
    ms = int((time.perf_counter() - t0) * 1000)
    text = data.decode("utf-8", "replace")
    head, _, body = text.partition("\r\n\r\n")
    if " 200" not in head.split("\r\n")[0]:
        msg = re.search(r"msg:\s*(.+)", body)
        return False, (msg.group(1).strip() if msg else head.split("\r\n")[0])[:90]
    try:
        geo = json.loads(body[body.index("{"):body.rindex("}") + 1])
    except Exception:
        return False, "bad-body"
    return geo.get("countryCode") == iso2.upper(), (
        f"{geo.get('query')} {geo.get('countryCode')} {str(geo.get('isp'))[:20]} {ms}ms")


async def amain(args: argparse.Namespace) -> int:
    if args.region:
        regions = [str(r) for r in args.region]
    else:
        regions = [str(k) for k in ISO]

    print(f"提取接口: {len(regions)} 个地区码, 端点={'premium' if args.premium else 'standard'}")
    got: list[tuple[str, list[str]]] = []
    for region in regions:
        body = fetch(api_url(region, args.premium, num=args.num))
        if body.startswith("__ERR__"):
            print(f"  {region:<4} 请求失败 {body[8:]}")
            continue
        if "not added to whitelist" in body or "not exist" in body.lower():
            print(f"  {region:<4} ✗ 白名单未生效: {body[:60]}")
            return 1
        gw = parse_gateways(body)
        if not gw:
            print(f"  {region:<4} - 无货: {body[:60]!r}")
            continue
        name = ISO.get(int(region), ("?", ""))[1] if region.isdigit() else "?"
        print(f"  {region:<4} ✓ {name:<5} {len(gw)} 个网关  首个 {gw[0]}")
        got.append((region, gw))

    if not got:
        print("\n没有任何地区返回网关")
        return 2
    if not args.user:
        print("\n(没给 --user/--pwd, 跳过网关实测; 加上这两个参数可以全链路验证出口国)")
        return 0

    print(f"\n网关实测 (账号 user={args.user[:6]}***, region 由用户名决定)")
    ok_rows: list[str] = []
    for region, gateways in got:
        if region not in ISO:
            continue
        iso2 = ISO[int(region)][0]
        for gw in gateways[:2]:
            host, port = gw.split(":")
            session = sid()
            good, detail = gateway_route(host, int(port), args.user, args.pwd, iso2,
                                         args.keep, session)
            print(f"  [{'OK ' if good else 'BAD'}] {iso2.upper()} {gw:<24} {detail}")
            if good:
                ok_rows.append(f"http://{args.user}-region-{iso2}-sid-{{sess}}-t-{args.keep}:"
                               f"{args.pwd}@{host}:{port}#{iso2}")

    if ok_rows:
        print("\n可直接写进 data/proxies.txt 的行(按国家分):")
        for row in ok_rows:
            print("  " + row)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--premium", action="store_true")
    ap.add_argument("--region", nargs="*", type=int, default=None)
    ap.add_argument("--num", type=int, default=1)
    ap.add_argument("--keep", type=int, default=10, help="轮转时长 3-30 分钟")
    ap.add_argument("--user", default="")
    ap.add_argument("--pwd", default="")
    raise SystemExit(asyncio.run(amain(ap.parse_args())))