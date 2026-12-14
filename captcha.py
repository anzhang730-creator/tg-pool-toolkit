"""captcha.py — Telegram signup reCAPTCHA 打码。

背景(实测):
  Telethon 用官方 api_id=6 调 auth.sendCode 也会被堵:
      403 RECAPTCHA_CHECK_signup__<sitekey> (caused by SendCodeRequest)
  但 MTProto 有 invokeWithReCaptcha(0xadbb0f94), 把打码结果包进去就能继续:

      client(InvokeWithReCaptchaRequest(token, SendCodeRequest(phone, api_id, api_hash, settings)))

2captcha 接口(本文实现):
  下单: POST https://2captcha.com/in.php
        key, method=userrecaptcha, googlekey=<sitekey>, pageurl=<page>,
        invisible=1, enterprise=0, json=1
  取结果: GET https://2captcha.com/res.php?key=..&action=get&id=..&json=1
        -> {"status":1,"request":"<token>"} | {"status":0,"request":"CAPCHA_NOT_READY"}

环境变量: CAPTCHA_KEY=<2captcha api key>
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import aiohttp

logger = logging.getLogger("captcha")

IN_URL = "https://2captcha.com/in.php"
RES_URL = "https://2captcha.com/res.php"

# Telegram 在不同客户端里用的落地页不同, 按顺序试; 打码只按"解出来的 token 能不能过"计费
PAGE_CANDIDATES = (
    "https://web.telegram.org/",
    "https://oauth.telegram.org/",
    "https://telegram.org/",
    "https://t.me/",
)


class CaptchaError(RuntimeError):
    pass


async def _post(session: aiohttp.ClientSession, url: str, data: dict) -> str:
    async with session.post(url, data=data) as r:
        return (await r.text()).strip()


async def submit(session: aiohttp.ClientSession, key: str, sitekey: str, page: str,
                 invisible: bool = True, enterprise: bool = False) -> str:
    data = {
        "key": key, "method": "userrecaptcha", "googlekey": sitekey,
        "pageurl": page, "json": "1",
    }
    if invisible:
        data["invisible"] = "1"
    if enterprise:
        data["enterprise"] = "1"
    body = await _post(session, IN_URL, data)
    if not body.startswith("{"):
        raise CaptchaError(f"下单失败: {body[:120]}")
    import json
    payload = json.loads(body)
    if payload.get("status") != 1:
        raise CaptchaError(f"下单被拒: {payload.get('request')}")
    return str(payload["request"])  # task id


async def poll(session: aiohttp.ClientSession, key: str, task_id: str,
               timeout: float = 180.0, interval: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with session.get(RES_URL, params={
            "key": key, "action": "get", "id": task_id, "json": "1",
        }) as r:
            body = (await r.text()).strip()
        if body.startswith("{"):
            import json
            payload = json.loads(body)
            if payload.get("status") == 1:
                return str(payload["request"])
            if payload.get("request") not in ("CAPCHA_NOT_READY", "CAPTCHA_NOT_READY"):
                raise CaptchaError(f"取码失败: {payload.get('request')}")
        elif body.startswith("OK|"):
            return body[3:]
        await asyncio.sleep(interval)
    raise CaptchaError("打码超时")


async def solve(sitekey: str, page: str | None = None, *, key: str | None = None,
                invisible: bool = True, enterprise: bool = False,
                timeout: float = 180.0, all_variants: bool = False) -> str:
    """解一个 reCAPTCHA, 返回可直接塞进 InvokeWithReCaptcha 的 token。

    默认只按一组参数解一次(省钱); all_variants=True 才把落地页/企业版全试一遍。
    """
    key = key or os.environ.get("CAPTCHA_KEY", "")
    if not key:
        raise CaptchaError("缺少 CAPTCHA_KEY(2captcha api key)")

    if all_variants:
        pages = [page] if page else list(PAGE_CANDIDATES)
        variants = [(True, False), (True, True), (False, False)]
    else:
        pages = [page or PAGE_CANDIDATES[0]]
        variants = [(invisible, enterprise)]

    last: Exception | None = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout + 30)) as s:
        for candidate in pages:
            for inv, ent in variants:
                try:
                    task = await submit(s, key, sitekey, candidate, inv, ent)
                    token = await poll(s, key, task, timeout=timeout)
                    return token
                except CaptchaError as exc:
                    last = exc
                    logger.warning("打码失败 page=%s invisible=%s ent=%s: %s",
                                   candidate, inv, ent, exc)
                    continue
    raise CaptchaError(f"全部尝试失败: {last}")


if __name__ == "__main__":
    import sys

    sk = sys.argv[1] if len(sys.argv) > 1 else "6LdcRsEqAAAAAHUaNCg1GUe47g5jKlOzbJJiyIZt"
    page = sys.argv[2] if len(sys.argv) > 2 else None
    token = asyncio.run(solve(sk, page))
    print(token[:60], "...", len(token))