from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

import aiohttp


class SmsOrder(TypedDict):
    id: str
    phone: str
    cost: float


class SmsError(RuntimeError):
    pass


@dataclass
class SmsConfig:
    """历史遗留字段容器, 保留兼容; 实际配置统一走 config.CFG(单一配置源)。"""

    sms_provider: str = field(
        default_factory=lambda: os.getenv("SMS_PROVIDER", "fivesim")
    )
    fivesim_token: str = field(
        default_factory=lambda: os.getenv("FIVESIM_TOKEN", "")
    )
    smsactivate_token: str = field(
        default_factory=lambda: os.getenv("SMSACTIVATE_TOKEN", "")
    )
    hero_key: str = field(default_factory=lambda: os.getenv("HERO_KEY", ""))


from config import CFG  # noqa: E402  (config 不 import sms, 无环)

_SMS_ENV = SmsConfig()  # 仅当 config 未提供键时兜底

# 国家 ID 是服务商协议值，不是默认下单国家。
_ACTIVATE_COUNTRIES: dict[str, int] = {
    "indonesia": 6,
    "india": 22,
    "philippines": 4,
    "russia": 0,
    "vietnam": 10,
    "usa": 187,
    "kazakhstan": 2,
}
_POOL_PREFIXES: dict[str, tuple[str, ...]] = {
    "indonesia": ("62",),
    "india": ("91",),
    "philippines": ("63",),
    "russia": ("73", "74", "78", "79"),
    "vietnam": ("84",),
    "usa": ("1",),
    "kazakhstan": ("76", "77"),
}
_PHONE_RE = re.compile(r"\+?[1-9][0-9]{0,14}")
_CODE_RE = re.compile(r"(?<![0-9])[0-9]{4,8}(?![0-9])")


async def adapt_phone(phone: str) -> str:
    return re.sub(r"[+\s()]", "", phone)


def _country_key(country: str) -> str:
    return country.strip().lower()


def _phone(value: object) -> str:
    if not isinstance(value, str) or not _PHONE_RE.fullmatch(value):
        raise SmsError("invalid phone number")
    return "+" + value.lstrip("+")


def _order_id(value: object) -> str:
    if (
        not isinstance(value, (str, int))
        or isinstance(value, bool)
        or not re.fullmatch(r"[0-9]+", str(value))
    ):
        raise SmsError("invalid activation ID")
    return str(value)


def _amount(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int, str)):
        raise SmsError("invalid provider amount")
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        raise SmsError("invalid provider amount") from None
    if not math.isfinite(amount):
        raise SmsError("invalid provider amount")
    return amount


def _json_object(text: str, action: str) -> dict[str, object]:
    try:
        value = json.loads(text)
    except ValueError:
        raise SmsError(f"{action}: expected a JSON object") from None
    if not isinstance(value, dict):
        raise SmsError(f"{action}: expected a JSON object")
    return value


def _deadline(timeout: int, interval: int) -> float:
    if interval <= 0:
        raise ValueError("interval must be positive")
    return asyncio.get_running_loop().time() + max(0, timeout)


async def _poll_ticks(deadline: float, interval: int) -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    while loop.time() < deadline:
        yield
        remaining = deadline - loop.time()
        if remaining > 0:
            await asyncio.sleep(min(interval, remaining))


def _retry_delay(header: str | None, attempt: int) -> float:
    delay = float(2**attempt)
    if not header:
        return delay
    try:
        retry_after = float(header)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(header)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            retry_after = (retry_at - datetime.now(UTC)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return delay
    return max(delay, retry_after) if math.isfinite(retry_after) else delay


class SmsProvider(ABC):
    @abstractmethod
    async def buy(self, country: str, product: str = "telegram") -> SmsOrder:
        raise NotImplementedError

    @abstractmethod
    async def wait_code(
        self, order_id: str, timeout: int = 180, interval: int = 5
    ) -> str | None:
        raise NotImplementedError

    @abstractmethod
    async def finish(self, order_id: str) -> None:
        raise NotImplementedError

    @abstractmethod
    async def cancel(self, order_id: str) -> None:
        raise NotImplementedError

    @abstractmethod
    async def balance(self) -> float | None:
        raise NotImplementedError

    async def close(self) -> None:
        # 卡池不持有长连接；HTTP 实现覆盖此方法。
        return None


class _HttpProvider(SmsProvider):
    def __init__(self, headers: Mapping[str, str] | None = None) -> None:
        self._headers = dict(headers or {})
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise SmsError("provider is closed")
        # 检查与创建之间没有 await；同一事件循环中的并发调用共享连接池。
        if self._session is None:
            self._session = aiohttp.ClientSession(
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=30),
            )
        return self._session

    async def close(self) -> None:
        self._closed = True
        if self._session is not None:
            await self._session.close()

    async def _get(
        self,
        url: str,
        *,
        action: str,
        params: Mapping[str, str] | None = None,
    ) -> str:
        for attempt in range(3):
            try:
                # 不跟随跳转；SMS-Activate 的密钥在查询参数中。
                async with self._get_session().get(
                    url, params=params, allow_redirects=False
                ) as response:
                    status = response.status
                    if 200 <= status < 300:
                        return (await response.text()).strip()
                    retryable = status == 429 or 500 <= status < 600
                    if not retryable or attempt == 2:
                        raise SmsError(f"{action}: HTTP {status}")
                    delay = _retry_delay(response.headers.get("Retry-After"), attempt)
            except (aiohttp.ClientError, TimeoutError, UnicodeError):
                # 传输异常时不重放下单：服务端可能已经扣费并创建订单。
                # 不透传底层异常，避免把含密钥的 URL 写入日志。
                raise SmsError(f"{action}: HTTP request failed") from None
            # 先退出响应上下文，再退避，避免睡眠期间占用连接。
            await asyncio.sleep(delay)
        raise SmsError(f"{action}: retry budget exhausted")


class FiveSim(_HttpProvider):
    _BASE_URL = "https://5sim.net/v1/user"

    def __init__(self, token: str) -> None:
        token = token.strip()
        if not token:
            raise RuntimeError("missing token: fivesim")
        super().__init__(
            {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        )

    async def _request(self, path: str, action: str) -> dict[str, object]:
        text = await self._get(f"{self._BASE_URL}/{path}", action=action)
        return _json_object(text, action)

    async def buy(self, country: str, product: str = "telegram") -> SmsOrder:
        country = _country_key(country)
        product = product.strip()
        if country not in _ACTIVATE_COUNTRIES:
            raise ValueError(f"unsupported country: {country}")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", product):
            raise ValueError("invalid 5sim product")
        data = await self._request(
            f"buy/activation/{quote(country, safe='')}/any/{quote(product, safe='')}",
            "5sim buy",
        )
        return {
            "id": _order_id(data.get("id")),
            "phone": _phone(data.get("phone")),
            "cost": _amount(data.get("price")),
        }

    async def wait_code(
        self, order_id: str, timeout: int = 180, interval: int = 5
    ) -> str | None:
        order_id = _order_id(order_id)
        deadline = _deadline(timeout, interval)
        try:
            async with asyncio.timeout_at(deadline):
                async for _ in _poll_ticks(deadline, interval):
                    data = await self._request(f"check/{order_id}", "5sim check")
                    messages = data.get("sms")
                    if isinstance(messages, list):
                        for message in reversed(messages):
                            code = message.get("code") if isinstance(message, dict) else None
                            if isinstance(code, str) and code.strip():
                                return code.strip()
                    status = data.get("status")
                    if isinstance(status, str) and status in {
                        "CANCELED", "TIMEOUT", "BANNED", "FINISHED",
                    }:
                        return None
        except TimeoutError:
            return None
        return None

    async def finish(self, order_id: str) -> None:
        await self._request(f"finish/{_order_id(order_id)}", "5sim finish")

    async def cancel(self, order_id: str) -> None:
        await self._request(f"cancel/{_order_id(order_id)}", "5sim cancel")

    async def balance(self) -> float | None:
        data = await self._request("profile", "5sim profile")
        return _amount(data.get("balance"))


class SmsActivate(_HttpProvider):
    _URL = "https://api.sms-activate.org/stubs/handler_api.php"

    def __init__(self, token: str) -> None:
        self._token = token.strip()
        if not self._token:
            raise RuntimeError("missing token: smsactivate")
        super().__init__()

    async def _request(self, action: str, **params: str) -> str:
        return await self._get(
            self._URL,
            action=f"smsactivate {action}",
            params={"api_key": self._token, "action": action, **params},
        )

    async def buy(self, country: str, product: str = "telegram") -> SmsOrder:
        country = _country_key(country)
        if country not in _ACTIVATE_COUNTRIES:
            raise ValueError(f"unsupported country: {country}")
        product = product.strip()
        if not product:
            raise ValueError("product must not be empty")
        text = await self._request(
            "getNumberV2",
            service="tg" if product.lower() == "telegram" else product,
            country=str(_ACTIVATE_COUNTRIES[country]),
        )
        data = _json_object(text, "smsactivate getNumberV2")
        return {
            "id": _order_id(data.get("activationId")),
            "phone": _phone(data.get("phoneNumber")),
            "cost": _amount(data.get("activationCost")),
        }

    async def _set_status(self, order_id: str, status: str, expected: str) -> None:
        result = await self._request("setStatus", id=_order_id(order_id), status=status)
        if result != expected:
            if result in {"NO_ACTIVATION", "BAD_STATUS", "EARLY_CANCEL_DENIED"}:
                raise SmsError(f"smsactivate setStatus {status}: {result}")
            raise SmsError(f"smsactivate setStatus {status}: unexpected response")

    async def wait_code(
        self, order_id: str, timeout: int = 180, interval: int = 5
    ) -> str | None:
        order_id = _order_id(order_id)
        deadline = _deadline(timeout, interval)
        if timeout <= 0:
            return None
        try:
            async with asyncio.timeout_at(deadline):
                # 调用方触发短信发送后进入 wait_code，状态 1 表示已发码待接。
                await self._set_status(order_id, "1", "ACCESS_READY")
                async for _ in _poll_ticks(deadline, interval):
                    text = await self._request("getStatus", id=order_id)
                    status, sep, payload = text.partition(":")
                    if status in {"STATUS_OK", "STATUS_WAIT_RETRY"}:
                        code = payload.rsplit(":", 1)[-1].strip()
                        if sep and code:
                            return code
                        if status == "STATUS_WAIT_RETRY":
                            continue
                        raise SmsError("smsactivate getStatus: missing code")
                    if status in {"STATUS_CANCEL", "NO_ACTIVATION"}:
                        return None
                    if status not in {"STATUS_WAIT_CODE", "STATUS_WAIT_RESEND"}:
                        raise SmsError("smsactivate getStatus: unexpected response")
        except TimeoutError:
            return None
        return None

    async def finish(self, order_id: str) -> None:
        await self._set_status(order_id, "6", "ACCESS_ACTIVATION")

    async def cancel(self, order_id: str) -> None:
        await self._set_status(order_id, "8", "ACCESS_CANCEL")

    async def balance(self) -> float | None:
        text = await self._request("getBalance")
        prefix, sep, amount = text.partition(":")
        if not sep or prefix != "ACCESS_BALANCE":
            raise SmsError("smsactivate getBalance: unexpected response")
        return _amount(amount)


@dataclass(frozen=True, slots=True)
class _Sim:
    phone: str
    modem: str
    country: str | None


def _pool_prefixes() -> dict[str, tuple[str, ...]]:
    prefixes = dict(_POOL_PREFIXES)
    raw = os.getenv("SMS_POOL_COUNTRY_PREFIXES")
    if raw is None:
        return prefixes
    data = _json_object(raw, "SMS_POOL_COUNTRY_PREFIXES")
    for country, values in data.items():
        if not country.strip() or not isinstance(values, list) or not values:
            raise SmsError("invalid SMS_POOL_COUNTRY_PREFIXES entry")
        if not all(
            isinstance(value, str) and re.fullmatch(r"\+?[1-9][0-9]*", value)
            for value in values
        ):
            raise SmsError("invalid SMS_POOL_COUNTRY_PREFIXES prefix")
        prefixes[_country_key(country)] = tuple(value.lstrip("+") for value in values)
    return prefixes


class SmsPool(SmsProvider):
    def __init__(
        self,
        pool_path: str | Path | None = None,
        inbox_dir: str | Path | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self._pool_path = Path(
            pool_path if pool_path is not None
            else os.getenv("SMS_POOL_PATH", "data/sim_pool.jsonl")
        ).expanduser()
        self._inbox_dir = Path(
            inbox_dir if inbox_dir is not None
            else os.getenv("SMS_INBOX_DIR", "data/sms_inbox")
        ).expanduser()
        configured_state = state_path if state_path is not None else os.getenv(
            "SMS_POOL_STATE_PATH"
        )
        self._state_path = (
            Path(configured_state).expanduser() if configured_state is not None
            else self._pool_path.with_suffix(".sqlite3")
        )
        self._prefixes = _pool_prefixes()

    def _read_pool(self) -> list[_Sim]:
        sims: list[_Sim] = []
        seen: set[str] = set()
        with self._pool_path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                try:
                    row = _json_object(line, "sim pool")
                    phone = _phone(row.get("phone"))
                    modem = row.get("modem")
                    country = row.get("country")
                    if not isinstance(modem, str) or not modem.strip():
                        raise SmsError("invalid modem")
                    if country is not None and (
                        not isinstance(country, str) or not country.strip()
                    ):
                        raise SmsError("invalid country")
                    if phone in seen:
                        raise SmsError("duplicate phone")
                except SmsError as exc:
                    raise SmsError(f"sim pool line {number}: {exc}") from None
                seen.add(phone)
                sims.append(
                    _Sim(phone, modem, _country_key(country) if country else None)
                )
        return sims

    def _connect(self) -> sqlite3.Connection:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self._state_path, timeout=5)
        try:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS sim_state (
                    phone TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('held', 'used'))
                )
                """
            )
        except sqlite3.Error:
            db.close()
            raise
        return db

    def _inbox_path(self, phone: str) -> Path:
        # 校验并规范化号码后再拼接文件名，避免把订单 ID 当成任意路径。
        return self._inbox_dir / f"{_phone(phone)}.txt"

    def _reserve(self, country: str) -> SmsOrder:
        prefixes = self._prefixes[country]
        sims = self._read_pool()
        with closing(self._connect()) as db, db:
            # 写事务跨进程串行化挑号、清理旧短信与占用，避免重复分配。
            db.execute("BEGIN IMMEDIATE")
            unavailable = {row[0] for row in db.execute("SELECT phone FROM sim_state")}
            for sim in sims:
                if sim.country is not None and sim.country != country:
                    continue
                if not sim.phone[1:].startswith(prefixes) or sim.phone in unavailable:
                    continue
                self._inbox_path(sim.phone).unlink(missing_ok=True)
                db.execute(
                    "INSERT INTO sim_state (phone, status) VALUES (?, 'held')",
                    (sim.phone,),
                )
                return {"id": sim.phone, "phone": sim.phone, "cost": 0.0}
        raise SmsError(f"no available SIM: {country}")

    async def buy(self, country: str, product: str = "telegram") -> SmsOrder:
        country = _country_key(country)
        if country not in self._prefixes:
            raise ValueError(f"unsupported country: {country}")
        try:
            return await asyncio.to_thread(self._reserve, country)
        except (OSError, UnicodeError, sqlite3.Error) as exc:
            raise SmsError(f"sim pool buy failed: {type(exc).__name__}") from None

    def _read_code(self, phone: str) -> tuple[bool, str | None]:
        with closing(self._connect()) as db:
            # 同一事务内检查占用并读取收件箱，防止读到回收后新订单的短信。
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM sim_state WHERE phone = ?", (phone,)
            ).fetchone()
            if row is None or row[0] != "held":
                return False, None
            try:
                text = self._inbox_path(phone).read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                return True, None
            for line in reversed(text.splitlines()):
                match = _CODE_RE.search(line)
                if match is not None:
                    return True, match.group()
            return True, None

    async def wait_code(
        self, order_id: str, timeout: int = 180, interval: int = 5
    ) -> str | None:
        phone = _phone(order_id)
        deadline = _deadline(timeout, interval)
        try:
            async with asyncio.timeout_at(deadline):
                async for _ in _poll_ticks(deadline, interval):
                    held, code = await asyncio.to_thread(self._read_code, phone)
                    if not held or code is not None:
                        return code
        except TimeoutError:
            return None
        except (OSError, UnicodeError, sqlite3.Error) as exc:
            raise SmsError(f"sim pool read failed: {type(exc).__name__}") from None
        return None

    def _release(self, phone: str, *, used: bool) -> None:
        with closing(self._connect()) as db, db:
            if used:
                db.execute(
                    "UPDATE sim_state SET status = 'used' "
                    "WHERE phone = ? AND status = 'held'",
                    (phone,),
                )
            else:
                db.execute(
                    "DELETE FROM sim_state WHERE phone = ? AND status = 'held'",
                    (phone,),
                )

    async def _complete(self, order_id: str, *, used: bool) -> None:
        phone = _phone(order_id)
        try:
            await asyncio.to_thread(self._release, phone, used=used)
        except (OSError, sqlite3.Error) as exc:
            raise SmsError(f"sim pool state update failed: {type(exc).__name__}") from None

    async def finish(self, order_id: str) -> None:
        await self._complete(order_id, used=True)

    async def cancel(self, order_id: str) -> None:
        await self._complete(order_id, used=False)

    async def balance(self) -> float | None:
        return None


def get_provider(name: str | None = None) -> SmsProvider:
    selected = CFG.sms_provider if name is None else name
    key = re.sub(r"[-_\s]", "", selected.lower())
    if key in {"herosms", "hero"}:
        # 延迟导入: sms_hero 反过来 import 本模块的基类, 顶层导入会成环
        from sms_hero import HeroSms

        return HeroSms(CFG.hero_key)
    if key in {"5sim", "fivesim"}:
        return FiveSim(CFG.fivesim_token)
    if key == "smsactivate":
        return SmsActivate(CFG.smsactivate_token)
    if key in {"smspool", "pool"}:
        return SmsPool()
    raise ValueError(f"unknown SMS provider: {selected}")
