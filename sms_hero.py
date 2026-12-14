from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from typing import Any

import aiohttp

from sms import SmsError, SmsOrder, SmsProvider

logger = logging.getLogger(__name__)

BASE = "https://hero-sms.com/stubs/handler_api.php"
_COUNTRY_IDS: dict[str, int] = {
    # 以下 id 均为 2026-12-02 对 hero-sms getCountries 实测校准(195 国)
    "ukraine": 1,
    "kazakhstan": 2,
    "china": 3,
    "philippines": 4,
    "myanmar": 5,
    "indonesia": 6,
    "vietnam": 10,
    "united kingdom": 16,
    "india": 22,
    "usa": 187,
    "united states": 187,
    # hero-sms 目录里没有 russia(实测缺失), 走 countries() 动态查找会抛 unknown country
}
_RETRY_DELAYS = (1, 2)


class HeroSms(SmsProvider):
    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = (
            api_key
            if api_key is not None
            else (os.getenv("HERO_KEY") or os.getenv("HERO_SMS_API_KEY") or "")
        ).strip()
        self._session: aiohttp.ClientSession | None = None
        self._countries: dict[str, int] | None = None
        self._countries_lock = asyncio.Lock()

    def _get_session(self) -> aiohttp.ClientSession:
        # 在首次异步请求时创建会话，后续请求复用同一连接池。
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._session

    async def _request(
        self,
        action: str,
        *,
        error_action: str | None = None,
        **params: str,
    ) -> Any:
        label = error_action or action
        # getCountries / getOperators 免 key(实测 200), 其余动作缺 key 直接失败
        keyless = action in {"getCountries", "getOperators"}
        if not self._api_key and not keyless:
            raise SmsError(f"{label}: missing api_key")

        query: dict[str, str] = {"action": action, **params}
        if self._api_key:
            query["api_key"] = self._api_key
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                # 密钥只走查询参数；不跟随重定向，也不记录请求 URL。
                async with self._get_session().get(
                    BASE, params=query, allow_redirects=False
                ) as response:
                    status = response.status
                    if status == 429 or 500 <= status < 600:
                        reason = f"HTTP {status}"
                    else:
                        text = (await response.text()).strip()
                        # 不依赖 Content-Type：同一动作可能返回 JSON 或协议文本。
                        try:
                            body = json.loads(text)
                        except json.JSONDecodeError:
                            body = text

                        if isinstance(body, dict):
                            title = body.get("title")
                            if isinstance(title, str) and title:
                                raise SmsError(f"{label}: {title}")
                        if not 200 <= status < 300:
                            raise SmsError(f"{label}: HTTP {status}")
                        return body
            except (aiohttp.ClientError, TimeoutError) as exc:
                reason = type(exc).__name__
            except UnicodeError:
                raise SmsError(f"{label}: invalid response encoding") from None

            if attempt == len(_RETRY_DELAYS):
                raise SmsError(f"{label}: {reason}") from None

            delay = _RETRY_DELAYS[attempt]
            logger.warning("[HERO] %s failed (%s); retry in %ss", action, reason, delay)
            await asyncio.sleep(delay)

        raise AssertionError("unreachable")

    @staticmethod
    def _status_text(body: Any, action: str) -> str:
        if isinstance(body, str) and body.strip():
            return body.strip()
        if isinstance(body, dict):
            status = body.get("status")
            if isinstance(status, str) and status.strip():
                status = status.strip()
                code = body.get("code")
                if status == "STATUS_OK" and isinstance(code, (str, int)):
                    return f"{status}:{code}"
                if status == "STATUS_WAIT_RETRY" and isinstance(code, (str, int)):
                    return f"{status}:{body.get('phone', '')}:{code}"
                return status
        raise SmsError(f"{action}: invalid response")

    async def countries(self) -> dict[str, int]:
        # 并发首次查询只拉取一次；返回副本，避免调用方修改缓存。
        async with self._countries_lock:
            if self._countries is None:
                body = await self._request("getCountries")
                if not isinstance(body, dict):
                    raise SmsError("getCountries: invalid response")

                mapping: dict[str, int] = {}
                for record in body.values():
                    if not isinstance(record, dict):
                        continue
                    name = record.get("eng")
                    country_id = record.get("id")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    if isinstance(country_id, str) and country_id.isascii() and country_id.isdecimal():
                        country_id = int(country_id)
                    if type(country_id) is int and country_id >= 0:
                        mapping[name.strip().lower()] = country_id

                if not mapping:
                    raise SmsError("getCountries: no valid country records")
                self._countries = mapping
                logger.info("[HERO] cached %d countries", len(mapping))

            return dict(self._countries)

    async def _country_id(self, country: str) -> str:
        name = country.strip().lower()
        if name.isascii() and name.isdecimal():
            return name
        if not name:
            raise SmsError("buy: empty country")

        # 已校准的缓存优先；陌生国家名通过目录查询解析。
        country_id = (self._countries or {}).get(name)
        if country_id is None:
            country_id = _COUNTRY_IDS.get(name)
        if country_id is None:
            country_id = (await self.countries()).get(name)
        if country_id is None:
            raise SmsError(f"buy: unknown country {name}")
        return str(country_id)

    async def buy(self, country: str, product: str = "telegram",
                 operator: str = "any") -> SmsOrder:
        # hero-sms/sms-activate 用短代码: tg / go / wa / fb / ig ...
        code = {
            "telegram": "tg", "tg": "tg", "google": "go", "go": "go", "gmail": "go",
            "whatsapp": "wa", "wa": "wa", "facebook": "fb", "fb": "fb",
            "instagram": "ig", "ig": "ig",
        }.get(product.strip().lower(), product.strip().lower())
        if not code:
            raise SmsError("buy: empty product")

        country_id = await self._country_id(country)
        body = await self._request(
            "getNumberV2",
            error_action="buy",
            service=code,
            country=country_id,
            operator=operator or "any",
        )
        if isinstance(body, str) and body:
            raise SmsError(f"buy: {body}")
        if not isinstance(body, dict):
            raise SmsError("buy: invalid response")

        try:
            activation_id = body["activationId"]
            phone = body["phoneNumber"]
            raw_cost = body["activationCost"]
            if type(activation_id) not in (int, str) or not str(activation_id).strip():
                raise ValueError
            if not isinstance(phone, str):
                raise ValueError
            digits = phone.strip().removeprefix("+")
            if not digits.isascii() or not digits.isdecimal():
                raise ValueError
            if isinstance(raw_cost, bool):
                raise ValueError
            cost = float(raw_cost)
            if not math.isfinite(cost) or cost < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise SmsError("buy: invalid activation response") from None

        logger.info("[HERO] activation purchased for country_id=%s", country_id)
        return {"id": str(activation_id).strip(), "phone": f"+{digits}", "cost": cost}

    async def wait_code(
        self, order_id: str, timeout: int = 180, interval: int = 5
    ) -> str | None:
        if interval < 0:
            raise SmsError("getStatus: interval must be non-negative")
        if timeout <= 0:
            return None

        # 单调时钟截止时间覆盖 HTTP 请求、重试退避和轮询间隔。
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    body = await self._request("getStatus", id=order_id)
                    status = self._status_text(body, "getStatus")
                    if status == "STATUS_WAIT_CODE":
                        await asyncio.sleep(interval)
                        continue
                    if status.startswith("STATUS_OK:"):
                        code = status.split(":", 1)[1].strip()
                    elif status.startswith("STATUS_WAIT_RETRY:") and status.count(":") >= 2:
                        code = status.rsplit(":", 1)[1].strip()
                    else:
                        raise SmsError(f"getStatus: {status}")

                    if not code:
                        raise SmsError("getStatus: empty code")
                    logger.info("[HERO] activation code received")
                    return code
        except TimeoutError:
            logger.info("[HERO] activation polling timed out")
            return None

    async def _set_status(self, order_id: str, status: str) -> None:
        body = await self._request("setStatus", id=order_id, status=status)
        result = self._status_text(body, "setStatus")
        if not result.startswith("ACCESS_"):
            raise SmsError(f"setStatus: {result}")
        logger.info("[HERO] activation status updated to %s", status)

    async def finish(self, order_id: str) -> None:
        await self._set_status(order_id, "6")

    async def cancel(self, order_id: str) -> None:
        await self._set_status(order_id, "8")

    async def balance(self) -> float | None:
        body = await self._request("getBalance")
        if isinstance(body, dict) and "balance" in body:
            value = body["balance"]
        else:
            status = self._status_text(body, "getBalance")
            if not status.startswith("ACCESS_BALANCE:"):
                raise SmsError(f"getBalance: {status}")
            value = status.split(":", 1)[1]

        try:
            if isinstance(value, bool):
                raise ValueError
            amount = float(value)
            if not math.isfinite(amount):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise SmsError("getBalance: invalid balance") from None
        return amount

    async def close(self) -> None:
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()
            logger.debug("[HERO] HTTP session closed")
