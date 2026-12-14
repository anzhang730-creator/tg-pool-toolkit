"""scan_ladder.py — 价格阶梯扫号: 每 10 个号把价格上限 +0.1u, 封顶 0.5u。

目的: 不是找"最便宜", 而是找"能出 SentCodeTypeSms 的号", 用来端到端验证注册机。
失败号 90s 后退全款, 所以只花时间。

用法:
  python scan_ladder.py                       # 默认 0.1->0.5, 每档 10 个
  python scan_ladder.py --per-step 10 --cap 0.5 --step 0.1
命中后打印 order/phone/service, 直接用 register_once 跑完整注册。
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
from concurrent.futures import ThreadPoolExecutor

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
logger = logging.getLogger("ladder")

COUNTRIES = ["ID", "CO", "ZA", "PH", "CL", "CA", "KE", "BR", "MX", "GB", "US"]
SERVICES = ["Telegram", "Google/Gmail", "WhatsApp", "Instagram / Threads",
            "TikTok/Douyin", "Facebook / Meta Viewpoints"]
PROXY_FOR = {"ID": "indonesia", "CO": "colombia", "ZA": "za", "PH": "philippines",
             "CL": "usa", "KE": "usa", "CA": "usa", "BR": "br", "MX": "mx",
             "GB": "gb", "US": "usa"}


def api(path: str, **p):
    p["key"] = K
    body = urllib.parse.urlencode(p).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=body,
                                 headers={**UA, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with OP.open(req, timeout=30) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception as exc:
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = exc.read().decode("utf-8", "replace")[:120]
            except Exception:
                pass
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


def price_matrix() -> list[dict]:
    """并发查 国家×服务 的 high_price, 返回可买候选。"""
    def one(pair):
        c, s = pair
        d = api("/request/price", country=c, service=s)
        if not isinstance(d, dict):
            return None
        high = d.get("high_price") or d.get("price")
        try:
            high = float(high)
        except Exception:
            return None
        return {"country": c, "service": s, "price": float(d.get("price") or high),
                "high": high, "rate": d.get("success_rate")}
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = [r for r in ex.map(one, [(c, s) for c in COUNTRIES for s in SERVICES]) if r]
    rows.sort(key=lambda r: (r["high"], -float(r["rate"] or 0)))
    return rows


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
    ap.add_argument("--per-step", type=int, default=10)
    ap.add_argument("--cap", type=float, default=0.5)
    ap.add_argument("--step", type=float, default=0.1)
    ap.add_argument("--refund-delay", type=float, default=90)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")

    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    print(f"[LADDER] 余额 ${balance():.2f}, 拉取价格矩阵...")
    rows = price_matrix()
    print(f"[LADDER] 可买候选 {len(rows)} 个 (high_price ≤ {a.cap})")
    for r in rows[:12]:
        print(f"   {r['country']:<3}{r['service']:<28} price={r['price']:.2f} high={r['high']:.2f} rate={r['rate']}")

    caps = []
    x = a.step
    while x <= a.cap + 1e-9:
        caps.append(round(x, 2))
        x += a.step

    refunds: list[asyncio.Task] = []
    stats: dict[str, int] = {}

    async def refund(order_id: str, label: str) -> None:
        await asyncio.sleep(a.refund_delay)
        for _ in range(3):
            res = api("/sms/cancel", orderid=order_id)
            if isinstance(res, dict) and res.get("success") == 1:
                logger.info("[LADDER] %s 已退款", label)
                return
            await asyncio.sleep(40)
        logger.warning("[LADDER] %s 退款失败", label)

    try:
        cursor = 0
        for cap in caps:
            if cursor >= len(rows):
                break
            remaining = [r for r in rows[cursor:] if r["high"] <= cap + 1e-9]
            bucket = remaining
            picked = remaining[: a.per_step]
            cursor += max(1, len(picked)) if picked else 0
            print(f"\n=== 档位 ≤${cap:.1f}  候选 {len(bucket)} 个, 本次测 {len(picked)} 个 ===")
            for r in picked:
                px = PROXY_FOR.get(r["country"], "usa")
                row = pool.pick(px) or pool.pick("usa")
                if not row:
                    print(f"   {r['country']} 无代理, 跳过")
                    continue
                order = api("/purchase/sms", country=r["country"], service=r["service"], quantity=1)
                if not isinstance(order, dict) or order.get("success") != 1:
                    print(f"   {r['country']}/{r['service']} 买号失败: {str(order)[:60]}")
                    continue
                phone = "+" + str(order.get("number") or "").lstrip("+")
                kind = await tg_type(worker._proxy_tuple(row), phone, r["country"])
                stats[kind] = stats.get(kind, 0) + 1
                print(f"   [{kind:<22}] {r['country']}/{r['service']:<26} {phone} ${r['high']:.2f}", flush=True)
                if kind == "SentCodeTypeSms":
                    print("\n[HIT] 找到可注册号:", json.dumps({
                        "country": r["country"], "service": r["service"],
                        "phone": phone, "order": order["order_id"]}, ensure_ascii=False))
                    json.dump({"country": r["country"], "service": r["service"], "phone": phone,
                               "order": order["order_id"]},
                              open(".build/hit.json", "w", encoding="utf-8"), ensure_ascii=False)
                    return 0
                refunds.append(asyncio.create_task(
                    refund(order["order_id"], f"{r['country']}/{r['service']}")))
                await asyncio.sleep(2)
            # 每档结束等一下退款, 保护余额
            if refunds:
                await asyncio.gather(*refunds, return_exceptions=True)
                refunds.clear()
    finally:
        if refunds:
            await asyncio.gather(*refunds, return_exceptions=True)

    print("\n=== 阶梯扫完 ===")
    print("类型分布:", json.dumps(stats, ensure_ascii=False))
    print(f"余额 ${balance():.2f}")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))