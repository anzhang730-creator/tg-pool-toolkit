"""scan_numbers.py — 批量扫号: 买号 -> 测发码类型 -> 延迟退款 -> 下一个。

核心: hero-sms 发码后立刻 cancel 会被拒(EARLY_CANCEL_DENIED), 等约 3 分钟再 cancel
      才能全额退款。所以撞到 App/Banned 型的号, 成本只是时间, 不是钱。

用法:
  python scan_numbers.py --country indonesia --service tg --count 5
  python scan_numbers.py --country "united kingdom" --service go --count 5 --delay 200
命中 SentCodeTypeSms 立刻停止并打印 order/phone, 用 register_once/run_one 接着注册。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

import worker
from config import CFG
from db import DB
from pool import ProxyPool
from sms_hero import HeroSms

logger = logging.getLogger("scan")

PROXY_FOR = {
    "indonesia": "indonesia", "philippines": "philippines", "usa": "usa",
    "thailand": "thailand", "chile": "usa", "israel": "usa", "uk": "gb",
    "united kingdom": "gb", "kenya": "usa", "canada": "usa",
    "brazil": "br", "mexico": "mx", "south africa": "za",
    "colombia": "colombia",
}


async def code_type(provider: HeroSms, proxy, country: str, phone: str) -> str:
    """连接类失败重试一次: 号已买下, 重试不额外花钱, 避免把"真号"误判成断连。"""
    last = ""
    for attempt in range(2):
        kind = await _code_type_once(provider, proxy, country, phone)
        if not kind.startswith("conn:"):
            return kind
        last = kind
        await asyncio.sleep(3)
    return last


async def _code_type_once(provider: HeroSms, proxy, country: str, phone: str) -> str:
    client = TelegramClient(
        StringSession(), CFG.api_id, CFG.api_hash, **worker.build_device(country),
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
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def delayed_cancel(provider: HeroSms, order_id: str, delay: float,
                         results: dict) -> None:
    """等 delay 秒再取消, 避开 EARLY_CANCEL_DENIED。"""
    await asyncio.sleep(delay)
    for attempt in range(3):
        try:
            await provider.cancel(order_id)
            results[order_id] = "refunded"
            logger.info("[SCAN] %s 已退款", order_id)
            return
        except Exception as exc:
            msg = str(exc)[:40]
            if "EARLY_CANCEL" in msg and attempt < 2:
                await asyncio.sleep(60)
                continue
            results[order_id] = f"refund_fail:{msg}"
            logger.warning("[SCAN] %s 退款失败 %s", order_id, msg)
            return


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--country", default="indonesia")
    ap.add_argument("--service", default="tg")
    ap.add_argument("--count", type=int, default=5)
    ap.add_argument("--delay", type=float, default=190.0)
    ap.add_argument("--max-cost", type=float, default=3.0)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")

    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    px_country = PROXY_FOR.get(a.country.lower(), "indonesia")
    proxy_row = pool.pick(px_country)
    if proxy_row is None:
        print(f"[ERR] 无 {px_country} 代理")
        return 2
    proxy = worker._proxy_tuple(proxy_row)

    provider = HeroSms(CFG.hero_key)
    refunds: dict[str, str] = {}
    tasks: list[asyncio.Task] = []
    spent = 0.0
    stats: dict[str, int] = {}
    hits: list[dict] = []
    try:
        start_balance = await provider.balance()
        print(f"[SCAN] {a.country}/{a.service} 目标 {a.count} 个, 余额 ${start_balance:.4f}")
        for i in range(a.count):
            if spent >= a.max_cost:
                print("[SCAN] 达到花费上限, 停止")
                break
            try:
                order = await provider.buy(a.country, product=a.service)
            except Exception as exc:
                print(f"[SCAN] #{i+1} 买号失败 {str(exc)[:40]}")
                if "NO_NUMBERS" in str(exc):
                    await asyncio.sleep(3)
                    continue
                break
            spent += float(order.get("cost") or 0)
            kind = await code_type(provider, proxy, a.country, order["phone"])
            stats[kind] = stats.get(kind, 0) + 1
            print(f"[SCAN] #{i+1} {order['phone']} -> {kind}  (累计押金 ${spent:.3f})", flush=True)
            if kind == "SentCodeTypeSms":
                hits.append(order)
                print("[SCAN] 命中可注册号, 停止扫描")
                break
            tasks.append(asyncio.create_task(
                delayed_cancel(provider, order["id"], a.delay, refunds)))
            await asyncio.sleep(2)

        if tasks:
            print(f"[SCAN] 等待 {len(tasks)} 个退款任务完成(约 {a.delay:.0f}s)...")
            await asyncio.gather(*tasks, return_exceptions=True)
        end_balance = await provider.balance()
    finally:
        await provider.close()

    print("\n=== 汇总 ===")
    print("类型分布:", json.dumps(stats, ensure_ascii=False))
    print("退款:", json.dumps(refunds, ensure_ascii=False)[:300])
    print(f"余额: ${start_balance:.4f} -> ${end_balance:.4f} (净变化 ${end_balance-start_balance:.4f})")
    if hits:
        print("命中订单:", json.dumps(hits, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))