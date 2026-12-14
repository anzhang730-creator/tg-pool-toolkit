"""operator_sweep.py — 换运营商号段找"未注册过的号"。

判读(实测):
  SentCodeTypeApp  -> 该号码已注册过, 码进别人已登录的客户端, 接码平台收不到 -> 立刻 cancel 退款
  SentCodeTypeSms  -> 真发短信, 这才是能注册的号
买号-发码-取消, 没收到码就退款, 所以扫号成本接近 0(只花时间)。
"""
from __future__ import annotations

import asyncio
import sys

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

import worker
from config import CFG
from db import DB
from pool import ProxyPool
from sms_hero import HeroSms

OPERATORS = ["telkomsel", "indosat", "axis", "three", "smartfren", "byu", "any"]


async def one(provider: HeroSms, client_proxy, country: str, operator: str) -> dict:
    try:
        order = await provider.buy(country, operator=operator)
    except Exception as exc:
        return {"operator": operator, "stage": "buy", "err": str(exc)[:70]}
    phone = order["phone"]
    db = DB(CFG.db_path)
    client = TelegramClient(
        StringSession(), CFG.api_id, CFG.api_hash, **worker.build_device(country),
        proxy=client_proxy, connection=worker._ProxyConnection,
        connection_retries=2, timeout=30, request_retries=1,
    )
    kind = "?"
    try:
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            kind = type(sent.type).__name__
        except errors.RPCError as exc:
            kind = type(exc).__name__
        except Exception as exc:                      # 链路抖动/半包
            kind = f"conn:{type(exc).__name__}"
    except Exception as exc:
        kind = f"connect:{type(exc).__name__}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    if kind != "SentCodeTypeSms":
        try:
            await provider.cancel(order["id"])
            refunded = True
        except Exception:
            refunded = False
        return {"operator": operator, "phone": phone, "type": kind, "refunded": refunded}

    code = await provider.wait_code(order["id"], timeout=90, interval=5)
    if code:
        return {"operator": operator, "phone": phone, "type": kind, "code": code,
                "order": order["id"]}
    await provider.cancel(order["id"])
    return {"operator": operator, "phone": phone, "type": kind, "code": None, "refunded": True}


async def main() -> int:
    country = sys.argv[1] if len(sys.argv) > 1 else "indonesia"
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    proxy = pool.pick(country)
    if not proxy:
        print("无可用代理")
        return 2
    p = HeroSms(CFG.hero_key)
    print(f"国家={country} 代理={proxy['port']} 余额={await p.balance():.4f}\n")
    try:
        for op in OPERATORS:
            r = await one(p, worker._proxy_tuple(proxy), country, op)
            print(r, flush=True)
            if r.get("code"):
                print("\n=> 找到可注册号:", r)
                return 0
            await asyncio.sleep(3)
    finally:
        await p.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))