"""spool_test.py — smspool 买号 -> TG 发码验型 -> 退款验证。

用法:
  python spool_test.py --country CO            # 买一个, 测类型, 失败则退款
  python spool_test.py --country CO --keep     # 失败也保留订单(不退款)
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
PROXY_FOR = {"CO": "colombia", "CL": "usa", "ID": "indonesia", "PH": "philippines",
             "KE": "usa", "ZA": "za", "CA": "usa", "BR": "br", "GB": "gb", "US": "usa"}


def api_get(path: str, **params) -> dict | str:
    params["key"] = K
    url = f"{BASE}{path}?" + urllib.parse.urlencode(params)
    with OP.open(urllib.request.Request(url, headers=UA), timeout=25) as r:
        text = r.read().decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:
        return text


def api_post(path: str, **data) -> dict | str:
    data["key"] = K
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=body,
                                 headers={**UA, "Content-Type": "application/x-www-form-urlencoded"})
    with OP.open(req, timeout=40) as r:
        text = r.read().decode("utf-8", "replace")
    try:
        return json.loads(text)
    except Exception:
        return text


def balance() -> float:
    r = api_post("/request/balance")
    try:
        return float(r["balance"])
    except Exception:
        return -1.0


async def check_type(proxy, phone: str, lang_country: str) -> str:
    client = TelegramClient(
        StringSession(), CFG.api_id, CFG.api_hash, **worker.build_device(lang_country),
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
    ap.add_argument("--country", default="CO")
    ap.add_argument("--service", default="Telegram")
    ap.add_argument("--keep", action="store_true")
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
    print(f"出口 {px} 127.0.0.1:{row['port']}")

    b0 = balance()
    price = api_get("/request/price", country=a.country, service=a.service)
    print(f"余额 ${b0:.2f}  报价 {price}")

    order = api_post("/purchase/sms", country=a.country, service=a.service, quantity=1)
    print("买号:", json.dumps(order, ensure_ascii=False)[:300] if isinstance(order, dict) else order)
    if not isinstance(order, dict) or not order.get("order_id"):
        return 3

    order_id = order["order_id"]
    raw = str(order.get("number") or "")
    if not raw:
        raw = str(order.get("cc") or "") + str(order.get("phonenumber") or "")
    digits = raw.lstrip("+").strip()
    phone = "+" + digits
    b1 = balance()
    print(f"下单后余额 ${b1:.2f} (扣 {b0-b1:.2f})  号码 {phone}  order={order_id}")

    kind = await check_type(proxy, phone, a.country)
    print(f"[TYPE] {kind}")

    if kind == "SentCodeTypeSms":
        print("[HIT] 这个池能收码, 保留订单, 用 register 流程继续")
        print(json.dumps({"order_id": order_id, "phone": phone, "country": a.country},
                         ensure_ascii=False))
        return 0

    if a.keep:
        print("[KEEP] 按参数保留订单, 不退款")
        return 4

    print(f"[REFUND] 等 {a.delay:.0f}s 后取消...")
    await asyncio.sleep(a.delay)
    for attempt in range(3):
        res = api_post("/sms/cancel", orderid=order_id)
        print("cancel:", res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)[:200])
        b2 = balance()
        if b2 > b1 + 0.001:
            print(f"[REFUND-OK] 余额 ${b1:.2f} -> ${b2:.2f} 退回 {b2-b1:.2f}")
            return 10
        await asyncio.sleep(60)
    b2 = balance()
    print(f"[REFUND-FAIL] 余额 ${b1:.2f} -> ${b2:.2f}")
    return 11


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))