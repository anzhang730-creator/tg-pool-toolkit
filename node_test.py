"""node_test.py — 起 sing-box 单节点，实测出口 IP 与国家。

用法:
  python node_test.py <订阅URL> [--pick N] [--country 印度] [--all]

依赖: .build/bin/sing-box.exe
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import random
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import aiohttp

SB = Path(".build/bin/sing-box.exe")
UA = "v2rayN/6.31"
COUNTRIES = {
    "印度": ("india", "印度", "in"), "香港": ("hong", "香港", "hk"),
    "台湾": ("taiwan", "台湾", "tw"), "日本": ("japan", "日本", "jp"),
    "新加坡": ("singapore", "新加坡", "sg"), "美国": ("united states", "美国", "us"),
    "英国": ("united kingdom", "英国", "uk", "gb"), "德国": ("germany", "德国", "de"),
    "加拿大": ("canada", "加拿大", "ca"), "印尼": ("indonesia", "印尼", "id"),
    "越南": ("vietnam", "越南", "vn"), "菲律宾": ("philippines", "菲律宾", "ph"),
}


def b64d(s: str) -> str:
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", "replace")


def parse_nodes(raw: str) -> list[dict]:
    body = raw.strip()
    if "://" not in body:
        body = b64d(body)
    out = []
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("vmess://"):
            try:
                out.append({"proto": "vmess", "cfg": json.loads(b64d(line[8:]))})
            except Exception:
                pass
        elif line.startswith(("vless://", "trojan://")):
            u = urlsplit(line)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            out.append({"proto": u.scheme, "host": u.hostname, "port": u.port or 443,
                        "id": unquote(u.username or ""), "q": q,
                        "name": unquote(u.fragment or "")})
    return out


def country_of(text: str) -> str:
    low = text.lower()
    for label, keys in COUNTRIES.items():
        for k in keys:
            if len(k) == 2:
                if re.search(rf"(?<![a-z0-9]){k}(?![a-z0-9])", low):
                    return label
            elif k in low:
                return label
    return "未知"


def outbound(n: dict) -> dict:
    if n["proto"] == "vmess":
        c = n["cfg"]
        ob = {
            "type": "vmess", "tag": "proxy",
            "server": c["add"], "server_port": int(c["port"]),
            "uuid": c["id"], "security": c.get("scy") or c.get("security") or "auto",
            "alter_id": int(c.get("aid") or 0),
        }
        tls = (c.get("tls") or "") == "tls"
        if tls:
            ob["tls"] = {"enabled": True, "server_name": c.get("sni") or c.get("host") or c["add"],
                         "insecure": True}
        net = c.get("net") or "tcp"
        if net in ("ws", "grpc", "h2"):
            t = {"type": net}
            if net == "ws":
                t.update({"path": c.get("path") or "/",
                          "headers": {"Host": c.get("host") or c["add"]}})
            elif net == "grpc":
                t["service_name"] = c.get("path") or ""
            ob["transport"] = t
        return ob
    if n["proto"] == "vless":
        q = n["q"]
        ob = {"type": "vless", "tag": "proxy", "server": n["host"],
              "server_port": n["port"], "uuid": n["id"]}
        if q.get("flow"):
            ob["flow"] = q["flow"]
        sec = q.get("security") or ""
        if sec in ("tls", "reality"):
            tls = {"enabled": True, "server_name": q.get("sni") or n["host"],
                   "insecure": True}
            if q.get("fp"):
                tls["utls"] = {"enabled": True, "fingerprint": q["fp"]}
            if sec == "reality":
                tls["reality"] = {"enabled": True,
                                  "public_key": q.get("pbk", ""),
                                  "short_id": q.get("sid", "")}
            ob["tls"] = tls
        net = q.get("type") or "tcp"
        if net in ("ws", "grpc", "http"):
            t = {"type": net}
            if net == "ws":
                t.update({"path": q.get("path") or "/",
                          "headers": {"Host": q.get("host") or n["host"]}})
            elif net == "grpc":
                t["service_name"] = q.get("serviceName") or ""
            ob["transport"] = t
        return ob
    if n["proto"] == "trojan":
        q = n["q"]
        ob = {"type": "trojan", "tag": "proxy", "server": n["host"],
              "server_port": n["port"], "password": n["id"],
              "tls": {"enabled": True, "server_name": q.get("sni") or n["host"],
                      "insecure": True}}
        if q.get("type") == "ws":
            ob["transport"] = {"type": "ws", "path": q.get("path") or "/"}
        return ob
    raise ValueError("unsupported")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def geo(ip: str) -> dict:
    import urllib.request
    try:
        with urllib.request.urlopen(
            f"http://ip-api.com/json/{ip}?fields=status,country,city,isp,as", timeout=8
        ) as r:
            return json.loads(r.read().decode())
    except Exception:
        return {}


def test_node(n: dict, wait: float = 12.0) -> dict:
    port = free_port()
    cfg = {
        "log": {"level": "error"},
        "inbounds": [{"type": "mixed", "listen": "127.0.0.1", "listen_port": port}],
        "outbounds": [outbound(n), {"type": "direct", "tag": "direct"}],
        "route": {"final": "proxy"},
    }
    tmp = Path(tempfile.mkdtemp(prefix="sbtest-"))
    cpath = tmp / "config.json"
    cpath.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.Popen([str(SB), "run", "-c", str(cpath)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = {"name": n.get("name") or (n.get("cfg", {}) or {}).get("ps", ""),
              "proto": n["proto"],
              "host": n.get("host") or n["cfg"]["add"],
              "port": n.get("port") or int(n["cfg"]["port"]), "ok": False}
    try:
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(0.6)
            try:
                p = f"http://127.0.0.1:{port}"
                import urllib.request
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": p, "https": p}))
                with opener.open("http://api.ipify.org?format=json", timeout=5) as r:
                    ip = json.loads(r.read().decode()).get("ip", "")
                result.update({"ok": True, "ip": ip, **geo(ip)})
                return result
            except Exception:
                continue
        result["err"] = "timeout"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    return result


async def fetch(url: str) -> str:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    async with aiohttp.ClientSession(
        headers={"User-Agent": UA}, connector=aiohttp.TCPConnector(ssl=ctx)
    ) as s:
        async with s.get(url, timeout=aiohttp.ClientTimeout(total=40)) as r:
            return await r.text(errors="replace")


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--pick", type=int, default=6)
    ap.add_argument("--country", default="")
    ap.add_argument("--name", default="")
    a = ap.parse_args()

    raw = await fetch(a.url)
    nodes = parse_nodes(raw)

    def _name(n: dict) -> str:
        return n.get("name") or (n.get("cfg", {}) or {}).get("ps", "")

    if a.country:
        nodes = [n for n in nodes if country_of(_name(n)) == a.country]
    if a.name:
        nodes = [n for n in nodes if a.name.lower() in _name(n).lower()]
    print(f"命中 {len(nodes)} 个节点, 抽测 {min(a.pick, len(nodes))} 个")
    random.seed(7)
    sample = random.sample(nodes, min(a.pick, len(nodes)))

    for n in sample:
        r = test_node(n)
        mark = "OK " if r["ok"] else "DEAD"
        line = f"[{mark}] {r['proto']:<6} {r['host']}:{r['port']:<6} {r['name'][:34]:<36}"
        if r["ok"]:
            line += f" -> {r.get('ip')} {r.get('country')}/{r.get('city')} {r.get('isp','')[:18]}"
        else:
            line += f" -> {r.get('err','fail')}"
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))