"""register_once.py — 一次机会: 买一个号 -> 完整注册 -> 打印结果。

用法:
  python register_once.py --country "united kingdom" --service tg
只有买号成功才继续; 买不到/发码为 App 型立刻结束并尝试退款。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import worker
from config import CFG
from db import DB
from pool import Cooldown, ProxyPool
from sms_hero import HeroSms


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--country", default="united kingdom")
    ap.add_argument("--service", default="tg")
    ap.add_argument("--proxy-country", default="")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    px_country = a.proxy_country or a.country
    proxy = pool.pick(px_country) or pool.pick("gb") or pool.pick("usa")
    if not proxy:
        print("[ERR] 没有可用代理")
        return 2
    print(f"[RUN] 代理 {proxy['host']}:{proxy['port']} ({proxy.get('scheme')}) 国家={px_country}")

    provider = HeroSms(CFG.hero_key)
    try:
        print(f"[RUN] 余额 {await provider.balance():.4f}, 买号 service={a.service} country={a.country}")
        try:
            order = await provider.buy(a.country, product=a.service)
        except Exception as exc:
            print(f"[BUY-FAIL] {type(exc).__name__}: {exc}")
            return 3
        print(f"[BUY-OK] {order}")

        result = await worker.register_one(
            order["phone"], {"id": order["id"], "phone": order["phone"],
                             "cost": order.get("cost", 0.0)},
            proxy, db, profile=worker.build_device(a.country),
            country=a.country, cooldown=Cooldown(),
        )
        print("[RESULT]", json.dumps(result, ensure_ascii=False)[:400])
        return 0 if result.get("ok") else 4
    finally:
        await provider.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))