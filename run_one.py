"""run_one.py — 用已购号码跑单号注册（不重复买号, 省钱）。

用法:
  python run_one.py --phone +6283... --order 1217001512 --country indonesia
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


async def amain() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phone", required=True)
    ap.add_argument("--order", required=True)
    ap.add_argument("--country", default="indonesia")
    ap.add_argument("--keep", action="store_true", help="失败时保留订单(默认自动 cancel)")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    proxy = pool.pick(a.country) or pool.pick("gb") or pool.pick("usa")
    if not proxy:
        print(f"[ERR] 没有可用代理, 先跑 run.py init --recheck")
        return 2
    print(f"[RUN] 用代理 {proxy['host']}:{proxy['port']} ({proxy.get('scheme')}) 注册 {a.phone}")

    order = {"id": str(a.order), "phone": a.phone, "cost": 0.0}
    result = await worker.register_one(
        a.phone, order, proxy, db,
        profile=worker.build_device(a.country),
        country=a.country, cooldown=Cooldown(),
    )
    print("[RESULT]", json.dumps(result, ensure_ascii=False)[:300])
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))