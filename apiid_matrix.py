"""apiid_matrix.py — 换 api_id / app_version 组合测 send_code, 找出不触发 reCAPTCHA 的组合。

已知官方应用标识(社区通用):
  4      Telegram Android (早期)       014b35b6184100b085b4b7504c9f57b1
  6      Telegram Desktop              eb06d4abfb49dc3eeb1aeb98ae0f581e
  2040   Telegram Android              b18441a1ff607e10a989891a5462e627
  21724  Telegram Android             3e0cb5efcd52300aec5994fdfc5bdc16
  10840  Telegram iOS                 33c45224029d59cb3ad0c16134301552

号码是已付款的, send_code 本身不扣钱; 只有真发出短信 platform 才计费。
"""
from __future__ import annotations

import asyncio
import sys

from telethon import TelegramClient, errors
from telethon.sessions import StringSession

import worker
from db import DB
from config import CFG
from pool import ProxyPool

PHONE = sys.argv[1] if len(sys.argv) > 1 else "+16673980424"

COMBOS = [
    ("4-Android-old", 4, "014b35b6184100b085b4b7504c9f57b1", "9.6.3", "Samsung SM-G998B", "SDK 31"),
    ("2040-Android", 2040, "b18441a1ff607e10a989891a5462e627", "9.6.3", "Samsung SM-G998B", "SDK 31"),
    ("21724-Android", 21724, "3e0cb5efcd52300aec5994fdfc5bdc16", "10.2.0", "Xiaomi M2101K7BNY", "SDK 30"),
]


async def try_combo(label, api_id, api_hash, app_version, model, sysver, proxy):
    client = TelegramClient(
        StringSession(), api_id, api_hash,
        device_model=model, system_version=sysver, app_version=app_version,
        lang_code="en", system_lang_code="en-US",
        proxy=worker._proxy_tuple(proxy), connection=worker._ProxyConnection,
        connection_retries=2, timeout=30, request_retries=1,
    )
    try:
        await client.connect()
        try:
            sent = await client.send_code_request(PHONE)
            return label, "SENT", f"{type(sent.type).__name__}"
        except errors.RPCError as exc:
            text = str(exc)
            if "RECAPTCHA" in text:
                return label, "RECAPTCHA", text[:80]
            if "FLOOD" in text:
                return label, "FLOOD", text[:60]
            return label, type(exc).__name__, text[:80]
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def main() -> int:
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    proxy = pool.pick("usa")
    if not proxy:
        print("无可用美国代理")
        return 2
    print(f"号码 {PHONE}  代理 {proxy['host']}:{proxy['port']}")
    for combo in COMBOS:
        label, status, detail = await try_combo(*combo, proxy)
        print(f"[{status:10s}] {label:16s} {detail}")
        if status == "SENT":
            print("=> 这个组合能直接发码, 不用 captcha")
            break
        await asyncio.sleep(6)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))