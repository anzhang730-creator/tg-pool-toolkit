"""scan_spool.py — 按 smspool 的 pool(供应商池) 逐个试号, 找能出 SentCodeTypeSms 的池。

smspool 一个国家下有多个 pool(Charlie/Foxtrot/Mike/Romeo/Sierra/Tango/Victor),
它们的号段来源不同, 未注册号的比例也不同。默认 pool 是 Mike, 未必最干净。

用法:
  python scan_spool.py --country ID                 # 扫该国所有 pool
  python scan_spool.py --country ID --pools 3 7 16  # 指定 pool
失败号延迟退全款, 净消耗为 0。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import logging
import time
import urllib.parse
import urllib.request

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

import worker
from config import CFG
from db import DB
from pool import ProxyPool

K = os.environ.get("SMSPOOL_KEY", "")
BASE = "https://api.smspool.net"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131"}
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
logger = logging.getLogger("scan")

PROXY_FOR = {"CO": "colombia", "CL": "usa", "ID": "indonesia", "PH": "philippines",
             "KE": "usa", "ZA": "za", "CA": "usa", "BR": "br", "GB": "gb", "US": "usa",
             "MX": "mx"}


def api(path: str, **p) -> dict | list | str:
    p["key"] = K
    body = urllib.parse.urlencode(p).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=body,
                                 headers={**UA, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with OP.open(req, timeout=35) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as exc:
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
        logger.warning("[API] %s -> %s %s", path, getattr(exc, "code", type(exc).__name__), detail)
        return {"success": 0, "message": f"{getattr(exc, 'code', type(exc).__name__)} {detail}"}
    try:
        return json.loads(text)
    except Exception:
        return text


def balance() -> float:
    r = api("/request/balance")
    try:
        return float(r["balance"])
    except Exception:
        return -1.0


async def tg_type(proxy, phone: str, cc: str) -> str:
    client = TelegramClient(
        StringSession(), CFG.api_id, CFG.api_hash, **worker.build_device(cc),
        proxy=proxy, connection=worker._ProxyConnection,
        connection_retries=3, timeout=30, request_retries=2,
    )
    try:
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            return type(sent.type).__name__
        except errors.FloodWaitError as exc:
            return f"FLOOD_{exc.seconds}"
        except errors.RPCError as exc:
            return type(exc).__name__
        except Exception as exc:
            return f"conn:{type(exc).__name__}"
    except Exception as exc:
        return f"connect:{type(exc).__name__}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--country", default="ID")
    ap.add_argument("--service", default="Telegram")
    ap.add_argument("--pools", nargs="*", type=int, default=None)
    ap.add_argument("--delay", type=float, default=200)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")

    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    px = PROXY_FOR.get(a.country.upper(), "usa")
    row = pool.pick(px) or pool.pick("usa")
    if not row:
        print("[ERR] 无代理")
        return 2
    proxy = worker._proxy_tuple(row)
    print(f"出口 {px} 127.0.0.1:{row['port']}  余额 ${balance():.2f}")

    pools = api("/pool/retrieve_all", service=a.service, country=a.country)
    if not isinstance(pools, list):
        print("查不到 pool:", str(pools)[:120])
        return 3
    if a.pools:
        pools = [p for p in pools if p["ID"] in a.pools]
    print("待测 pool:", [(p["ID"], p["name"]) for p in pools])

    stats: dict[str, int] = {}
    hits: list[dict] = []
    refunds: list[asyncio.Task] = []
    b0 = balance()

    async def refund(order_id: str) -> None:
        await asyncio.sleep(a.delay)
        for _ in range(3):
            res = api("/sms/cancel", orderid=order_id)
            if isinstance(res, dict) and res.get("success") == 1:
                logger.info("[SCAN] %s 已退款", order_id)
                return
            await asyncio.sleep(60)
        logger.warning("[SCAN] %s 退款失败", order_id)

    try:
        for p in pools:
            order = api("/purchase/sms", country=a.country, service=a.service,
                        quantity=1, pool=str(p["ID"]))
            if not isinstance(order, dict) or order.get("success") != 1:
                print(f"pool {p['ID']}({p['name']}) 买号失败: {str(order)[:80]}")
                continue
            raw = str(order.get("number") or "")
            phone = "+" + raw.lstrip("+")
            kind = await tg_type(proxy, phone, a.country)
            stats[kind] = stats.get(kind, 0) + 1
            print(f"pool {p['ID']:>2}({p['name']:<8}) {phone:<16} -> {kind}", flush=True)
            if kind == "SentCodeTypeSms":
                hits.append({"pool": p["ID"], "name": p["name"], "phone": phone,
                             "order": order["order_id"]})
                print("[HIT] 命中可注册池, 停止")
                break
            refunds.append(asyncio.create_task(refund(order["order_id"])))
            await asyncio.sleep(2)
        if refunds:
            print(f"等待 {len(refunds)} 笔退款(约 {a.delay:.0f}s)...")
            await asyncio.gather(*refunds, return_exceptions=True)
    finally:
        pass

    b1 = balance()
    print("\n=== 汇总 ===")
    print("类型分布:", json.dumps(stats, ensure_ascii=False))
    print(f"余额 ${b0:.2f} -> ${b1:.2f} (净 {b1-b0:+.2f})")
    if hits:
        print("命中:", json.dumps(hits, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))