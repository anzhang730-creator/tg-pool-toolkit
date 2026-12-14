"""service_sweep.py — 不限于 tg 号段: 用 google/wa/fb 等服务的号去注册 Telegram。

原理: 号码"是否已注册 TG"与它被挂在哪个服务下无关, 便宜的 go($0.026) 号池
      往往比 tg($0.1105) 池干净得多。
判读:
  SentCodeTypeSms -> 可用, 立刻进入注册
  SentCodeTypeApp -> 该号已有 TG 账号, 取消退款
用法:
  python service_sweep.py --service go --target indonesia:2 philippines:2 chile:1
  python service_sweep.py --service tg --target indonesia:2 --ip-indonesia
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

import worker
from config import CFG
from db import DB
from pool import ProxyPool
from sms_hero import HeroSms

# 号码国家 -> 用于出网的链式代理国家(没有对应出口就用 indonesia)
PROXY_FOR = {
    "indonesia": "indonesia", "philippines": "philippines", "usa": "usa",
    "thailand": "thailand", "chile": "usa", "israel": "usa", "uk": "gb",
    "united kingdom": "gb", "canada": "usa", "brazil": "usa",
    "malaysia": "thailand", "vietnam": "thailand", "kazakhstan": "thailand",
}


async def probe(provider: HeroSms, client_proxy, service: str, country: str) -> dict:
    try:
        order = await provider.buy(country, product=service)
    except Exception as exc:
        return {"country": country, "service": service, "stage": "buy", "err": str(exc)[:60]}
    phone = order["phone"]
    kind = "?"
    client = TelegramClient(
        StringSession(), CFG.api_id, CFG.api_hash, **worker.build_device(country),
        proxy=client_proxy, connection=worker._ProxyConnection,
        connection_retries=2, timeout=30, request_retries=1,
    )
    try:
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            kind = type(sent.type).__name__
        except errors.FloodWaitError as exc:
            kind = f"FLOOD_{exc.seconds}"
        except errors.RPCError as exc:
            kind = type(exc).__name__
        except Exception as exc:
            kind = f"conn:{type(exc).__name__}"
    except Exception as exc:
        kind = f"connect:{type(exc).__name__}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass

    result = {"country": country, "service": service, "phone": phone, "type": kind,
              "order": order["id"], "cost": order.get("cost")}
    if kind != "SentCodeTypeSms":
        try:
            await provider.cancel(order["id"])
            result["cancelled"] = True
        except Exception as exc:
            result["cancelled"] = f"fail:{str(exc)[:30]}"
        return result

    code = await provider.wait_code(order["id"], timeout=120, interval=5)
    result["code"] = code
    if not code:
        try:
            await provider.cancel(order["id"])
        except Exception:
            pass
    return result


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", default="go")
    ap.add_argument("--target", nargs="+", required=True, help="country:count")
    a = ap.parse_args()

    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    provider = HeroSms(CFG.hero_key)
    print(f"余额 {await provider.balance():.4f}  service={a.service}\n")
    hits = []
    try:
        for spec in a.target:
            country, _, n = spec.partition(":")
            n = int(n or 1)
            px_country = PROXY_FOR.get(country.lower(), "indonesia")
            proxy = pool.pick(px_country)
            if not proxy:
                print(f"{country}: 无 {px_country} 代理, 跳过")
                continue
            for i in range(n):
                r = await probe(provider, worker._proxy_tuple(proxy), a.service, country)
                print(r, flush=True)
                if r.get("code"):
                    hits.append(r)
                await asyncio.sleep(2)
    finally:
        await provider.close()

    if hits:
        print("\n=== 可注册号命中 ===")
        for h in hits:
            print(f"  {h['country']} {h['phone']} code={h['code']}")
        return 0
    print("\n本轮没有 SentCodeTypeSms")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))