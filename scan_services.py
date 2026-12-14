"""scan_services.py — 用非 TG 服务的号段注册 TG (smspool)。

思路: 号"是否已注册 TG"与它挂在哪个服务下无关, 但不同服务的号池来源不同。
      smspool 上 Instagram/TikTok/Facebook/Google 的号只要 $0.04-0.11, 比 TG 池便宜且可能更干净。

用法:
  python scan_services.py --country ID
  python scan_services.py --country ID --services "Instagram / Threads" "TikTok/Douyin"
失败自动 90s 后退款, 净消耗 0。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import logging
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

PROXY_FOR = {"ID": "indonesia", "CO": "colombia", "ZA": "za", "PH": "philippines",
             "CL": "usa", "KE": "usa", "CA": "usa", "BR": "br", "GB": "gb", "US": "usa"}

DEFAULT_SERVICES = [
    "Instagram / Threads",
    "TikTok/Douyin",
    "Facebook / Meta Viewpoints",
    "Google/Gmail",
]


def api(path: str, **p):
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
                detail = exc.read().decode("utf-8", "replace")[:160]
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
    ap.add_argument("--services", nargs="*", default=None)
    ap.add_argument("--delay", type=float, default=90)
    ap.add_argument("--per-service", type=int, default=1)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")

    services = a.services or DEFAULT_SERVICES
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    px = PROXY_FOR.get(a.country.upper(), "usa")
    row = pool.pick(px) or pool.pick("usa")
    if not row:
        print("[ERR] 无代理")
        return 2
    proxy = worker._proxy_tuple(row)
    b0 = balance()
    print(f"出口 {px} 127.0.0.1:{row['port']}  余额 ${b0:.2f}  国家 {a.country}")

    refunds: list[asyncio.Task] = []
    stats: dict[str, int] = {}
    hits: list[dict] = []

    async def refund(order_id: str, service: str) -> None:
        await asyncio.sleep(a.delay)
        for _ in range(3):
            res = api("/sms/cancel", orderid=order_id)
            if isinstance(res, dict) and res.get("success") == 1:
                logger.info("[SCAN] %s(%s) 已退款", order_id, service)
                return
            await asyncio.sleep(45)
        logger.warning("[SCAN] %s 退款失败", order_id)

    try:
        for svc in services:
            price = api("/request/price", country=a.country, service=svc)
            if not isinstance(price, dict) or not price.get("price"):
                print(f"{svc:<28} 无报价: {str(price)[:60]}")
                continue
            for i in range(a.per_service):
                order = api("/purchase/sms", country=a.country, service=svc, quantity=1)
                if not isinstance(order, dict) or order.get("success") != 1:
                    print(f"{svc:<28} 买号失败: {str(order)[:70]}")
                    break
                phone = "+" + str(order.get("number") or "").lstrip("+")
                kind = await tg_type(proxy, phone, a.country)
                stats[kind] = stats.get(kind, 0) + 1
                print(f"{svc:<28} {phone:<16} ${float(price['price']):.2f} -> {kind}", flush=True)
                if kind == "SentCodeTypeSms":
                    hits.append({"service": svc, "phone": phone,
                                 "order": order["order_id"]})
                    print("[HIT] 命中, 停止")
                    return 0
                refunds.append(asyncio.create_task(refund(order["order_id"], svc)))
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