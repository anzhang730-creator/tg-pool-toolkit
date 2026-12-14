from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import random
import re
import socket
from pathlib import Path
from typing import Any, Protocol, TypedDict

from telethon import TelegramClient, errors, functions
from telethon.network.connection.tcpfull import ConnectionTcpFull
from telethon.sessions import StringSession

from config import CFG as cfg
from db import DB
from pool import Cooldown, ProxyPool
from sms import SmsProvider, get_provider

logger = logging.getLogger(__name__)
LOG_FORMAT = "[%(asctime)s] %(levelname)s %(message)s"

# 接码客户端全局单例: 复用 aiohttp 连接池, 且没配 token 时才在调用点报错
_PROVIDER: SmsProvider | None = None


def sms_provider() -> SmsProvider:
    global _PROVIDER
    if _PROVIDER is None:
        _PROVIDER = get_provider()
    return _PROVIDER

_DEVICE_KEYS = (
    "device_model",
    "system_version",
    "app_version",
    "lang_code",
    "system_lang_code",
)
_FIRST_NAMES = ("Alex", "Sam", "Robin", "Jamie", "Charlie", "Taylor")
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}


class RegistrationResult(TypedDict, total=False):
    ok: bool
    phone: str
    reason: str
    session: str
    twofa: str | None


class RegistrationDB(Protocol):
    def next_2fa_password(self) -> str: ...
    def save_account(
        self,
        phone: str,
        session_hex: str,
        device_json: str,
        country: str,
        state: str = ...,
        twofa: str | None = ...,
        cost: float = ...,
        proxy: str = ...,
    ) -> int: ...
    def add_attempt(
        self, phone: str, country: str, proxy: str, result: str, reason: str | None
    ) -> int: ...
    def mark_proxy(self, host: str, ok: bool) -> None: ...


class ProxyError(OSError):
    pass


class _ProxyConnection(ConnectionTcpFull):
    # 代理握手使用标准库，避免依赖 PySocks 或 python-socks。
    async def _proxy_connect(
        self,
        timeout: float | None = None,
        local_addr: tuple[str, int] | None = None,
    ) -> socket.socket:
        scheme, host, port, _, user, password = self._proxy
        loop = asyncio.get_running_loop()

        async with asyncio.timeout(timeout):
            addresses = await loop.getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
            last_error: OSError | None = None
            for family, kind, proto, _, addr in addresses:
                sock = socket.socket(family, kind, proto)
                try:
                    sock.setblocking(False)
                    if local_addr is not None:
                        sock.bind(local_addr)
                    await loop.sock_connect(sock, addr)
                except OSError as exc:
                    sock.close()
                    last_error = exc
                    continue
                except BaseException:
                    sock.close()
                    raise

                try:
                    if scheme == "socks5":
                        await self._socks5(sock, user, password)
                    else:
                        await self._http_connect(sock, user, password)
                    return sock
                except BaseException:
                    sock.close()
                    raise

            raise ProxyError("无法连接代理端口") from last_error

    @staticmethod
    async def _read_exact(sock: socket.socket, size: int) -> bytes:
        loop = asyncio.get_running_loop()
        result = bytearray()
        while len(result) < size:
            chunk = await loop.sock_recv(sock, size - len(result))
            if not chunk:
                raise ProxyError("代理在握手期间关闭连接")
            result.extend(chunk)
        return bytes(result)

    async def _socks5(
        self, sock: socket.socket, user: str | None, password: str | None
    ) -> None:
        send = asyncio.get_running_loop().sock_sendall
        method = 2 if user is not None else 0
        await send(sock, bytes((5, 1, method)))
        if await self._read_exact(sock, 2) != bytes((5, method)):
            raise ProxyError("SOCKS5 代理拒绝认证方式")

        if user is not None:
            name = user.encode()
            secret = (password or "").encode()
            if not (1 <= len(name) <= 255 and 1 <= len(secret) <= 255):
                raise ProxyError("SOCKS5 凭据长度无效")
            await send(sock, b"\x01" + bytes((len(name),)) + name
                       + bytes((len(secret),)) + secret)
            if await self._read_exact(sock, 2) != b"\x01\x00":
                raise ProxyError("SOCKS5 认证失败")

        # Telegram DC 通常是 IP；目的地是域名时交给代理解析。
        try:
            ip = ipaddress.ip_address(self._ip)
        except ValueError:
            name = self._ip.encode("idna")
            if not 1 <= len(name) <= 255:
                raise ProxyError("SOCKS5 目的域名长度无效")
            address = b"\x03" + bytes((len(name),)) + name
        else:
            address = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed

        await send(sock, b"\x05\x01\x00" + address + self._port.to_bytes(2, "big"))
        version, status, reserved, atyp = await self._read_exact(sock, 4)
        if version != 5 or status != 0 or reserved != 0:
            raise ProxyError(f"SOCKS5 CONNECT 失败: {status}")
        if atyp == 3:
            size = (await self._read_exact(sock, 1))[0]
        elif atyp in (1, 4):
            size = 4 if atyp == 1 else 16
        else:
            raise ProxyError("SOCKS5 返回了未知地址类型")
        await self._read_exact(sock, size + 2)

    async def _http_connect(
        self, sock: socket.socket, user: str | None, password: str | None
    ) -> None:
        host = f"[{self._ip}]" if ":" in self._ip else self._ip
        target = f"{host}:{self._port}"
        headers = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
        if user is not None:
            cred = base64.b64encode(f"{user}:{password or ''}".encode()).decode()
            headers.append(f"Proxy-Authorization: Basic {cred}")
        await asyncio.get_running_loop().sock_sendall(
            sock, ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        )

        # 精确读到响应头末尾，不吞掉隧道中的 MTProto 数据。
        reply = bytearray()
        while not reply.endswith(b"\r\n\r\n"):
            if len(reply) >= 16_384:
                raise ProxyError("HTTP CONNECT 响应头过长")
            reply.extend(await self._read_exact(sock, 1))
        status = reply.split(b"\r\n", 1)[0].split()
        if (
            len(status) < 2
            or not status[0].startswith(b"HTTP/1.")
            or len(status[1]) != 3
            or not status[1].isdigit()
            or not 200 <= int(status[1]) < 300
        ):
            raise ProxyError("HTTP CONNECT 未建立隧道")


def _proxy_tuple(
    proxy: dict[str, Any],
) -> tuple[str, str, int, bool, str | None, str | None]:
    try:
        scheme = str(proxy.get("scheme") or "socks5").lower()
        host = proxy["host"]
        port = int(proxy["port"])
        user = proxy.get("user")
        password = proxy.get("pwd")
        if (
            scheme not in {"socks5", "http"}
            or not isinstance(host, str)
            or not host.strip()
            or not 1 <= port <= 65_535
            or (user is not None and not isinstance(user, str))
            or (password is not None and not isinstance(password, str))
        ):
            raise ValueError
        return scheme, host, port, True, user, password
    except (KeyError, TypeError, ValueError) as exc:
        raise ProxyError("代理配置无效") from exc


def _country(country: str | None) -> str:
    value = country if country is not None else os.getenv("REG_COUNTRY")
    if not value or not value.strip():
        raise ValueError("请传入 country 或设置 REG_COUNTRY")
    return value.strip()


_COUNTRY_ISO = {
    "indonesia": "ID", "india": "IN", "philippines": "PH", "russia": "RU",
    "vietnam": "VN", "usa": "US", "united states": "US", "kazakhstan": "KZ",
    "thailand": "TH", "myanmar": "MM", "nepal": "NP", "ukraine": "UA",
    "malaysia": "MY", "pakistan": "PK", "bangladesh": "BD", "nigeria": "NG",
    "egypt": "EG", "brazil": "BR", "mexico": "MX", "turkey": "TR",
    "germany": "DE", "france": "FR", "uk": "GB", "united kingdom": "GB",
}


def build_device(country: str) -> dict[str, Any]:
    # 接码平台用国家名, 指纹表用 ISO 两位码, 这里做一次归一
    key = country.strip().lower()
    iso = _COUNTRY_ISO.get(key, key.upper() if len(key) == 2 else "US")
    device = cfg.pick_device(iso)
    return {key: device[key] for key in _DEVICE_KEYS}


# Telegram 对 signup 强制下发 reCAPTCHA, 返回 403 RECAPTCHA_CHECK_signup__<sitekey>
_RECAPTCHA_RE = re.compile(r"RECAPTCHA_CHECK\w*__([A-Za-z0-9_\-]{20,})")


async def send_code_guarded(client: TelegramClient, phone: str):
    """发码; 命中 reCAPTCHA 就用打码结果包一层 invokeWithReCaptcha 重试。

    MTProto: invokeWithReCaptcha(0xadbb0f94){token, query=SendCodeRequest}
    """
    from telethon.tl import types as tl_types
    from telethon.tl.functions import InvokeWithReCaptchaRequest

    import captcha as captcha_mod

    req = functions.auth.SendCodeRequest(
        phone, cfg.api_id, cfg.api_hash, tl_types.CodeSettings()
    )
    try:
        return await client(req)
    except errors.ForbiddenError as exc:
        match = _RECAPTCHA_RE.search(str(exc))
        if match is None:
            raise
        sitekey = match.group(1)
        if os.getenv("CAPTCHA_AUTOSOLVE", "1") != "1":
            raise
        logger.info("[REG] 触发 signup reCAPTCHA, sitekey=%s..., 调打码", sitekey[:14])
        token = await captcha_mod.solve(sitekey)
        logger.info("[REG] 打码 token 长度=%d, 重发 sendCode", len(token))
        return await client(InvokeWithReCaptchaRequest(token, req))


def _record_failure(
    db: RegistrationDB,
    phone: str,
    reason: str,
    *,
    country: str = "",
    proxy: str = "",
    cooldown: Cooldown | None = None,
) -> RegistrationResult:
    try:
        db.add_attempt(phone, country, proxy, "fail", reason)
    except Exception:
        logger.error("[REG] add_attempt 失败 phone=%s", phone)

    # FloodWait 的秒数直接进冷却队列, 到期之前不再碰这个号
    if reason.startswith("flood:") and cooldown is not None:
        try:
            cooldown.add(phone, int(reason.split(":", 1)[1]))
        except Exception:
            logger.error("[REG] 冷却写入失败 phone=%s", phone)

    if reason == "proxy" and proxy:
        try:
            host, _, port = proxy.partition(":")
            db.mark_proxy(host, False, int(port) if port.isdigit() else None)
        except Exception:
            logger.error("[REG] 代理状态写入失败 host=%s", proxy)

    return {"ok": False, "phone": phone, "reason": reason}


async def _settle_order(order_id: Any, received_code: bool) -> None:
    # finish/cancel 以订单 ID 幂等; 只对临时网络故障重试
    action = sms_provider().finish if received_code else sms_provider().cancel
    for attempt in range(3):
        try:
            async with asyncio.timeout(cfg.sms_timeout):
                await action(order_id)
            return
        except (OSError, TimeoutError):
            if attempt < 2:
                await asyncio.sleep(2**attempt)
        except Exception as exc:
            logger.error("[REG] 短信订单结算失败 error=%s", type(exc).__name__)
            return
    logger.error("[REG] 短信订单结算重试耗尽 received_code=%s", received_code)


async def _set_profile(client: TelegramClient, profile: dict[str, Any]) -> None:
    await client(
        functions.account.UpdateProfileRequest(
            first_name=profile.get("first_name") or random.choice(_FIRST_NAMES),
            last_name="",
            about="",
        )
    )
    avatar_dir = os.getenv("REG_AVATAR_DIR")
    if not avatar_dir:
        return

    def choose_avatar() -> Path | None:
        directory = Path(avatar_dir)
        if not directory.is_dir():
            return None
        candidates = [
            item for item in directory.iterdir()
            if item.is_file() and item.suffix.lower() in _IMAGE_SUFFIXES
        ]
        return random.choice(candidates) if candidates else None

    avatar = await asyncio.to_thread(choose_avatar)
    if avatar is not None:
        data = await asyncio.to_thread(avatar.read_bytes)
        uploaded = await client.upload_file(data, file_name=avatar.name)
        await client(functions.photos.UploadProfilePhotoRequest(file=uploaded))


async def register_one(
    phone: str,
    sms_order: dict[str, Any],
    proxy: dict[str, Any],
    db: RegistrationDB,
    profile: dict[str, Any] | None = None,
    country: str = "",
    cooldown: Cooldown | None = None,
) -> RegistrationResult:
    order_id = sms_order["id"]
    client: TelegramClient | None = None
    received_code = False
    host: str | None = None
    stage = "setup"
    profile = dict(profile or {})
    country = (country or profile.get("country") or "").strip().lower()

    try:
        stage = "telegram"
        proxy_args = _proxy_tuple(proxy)
        host = proxy_args[1]
        stage = "setup"
        if all(key in profile for key in _DEVICE_KEYS):
            device = {key: profile[key] for key in _DEVICE_KEYS}
        else:
            device = build_device(_country(profile.get("country")))
            device.update({key: profile[key] for key in _DEVICE_KEYS if key in profile})

        client = TelegramClient(
            StringSession(),
            cfg.api_id,
            cfg.api_hash,
            **device,
            proxy=proxy_args,
            connection=_ProxyConnection,
            connection_retries=3,
            timeout=30,
            request_retries=3,
            # 由批处理记录限速，不让请求在 Telethon 内部长时间占用并发槽。
            flood_sleep_threshold=0,
        )
        stage = "telegram"
        await client.connect()
        sent = await send_code_guarded(client, phone)
        code_hash = sent.phone_code_hash
        code_type = type(sent.type).__name__
        logger.info("[REG] 发码类型=%s phone=%s", code_type, phone)
        # SentCodeTypeApp: 号码已注册过, 码进了别人已登录的客户端, 接码平台收不到 -> 立刻弃号
        if code_type == "SentCodeTypeApp":
            return _record_failure(db, phone, "app_code", country=country,
                                   proxy=host or "", cooldown=cooldown)

        stage = "sms"
        try:
            code = await sms_provider().wait_code(order_id, timeout=cfg.sms_timeout)
        except TimeoutError:
            code = None
        if not code:
            return _record_failure(db, phone, "no_sms", country=country,
                                   proxy=host or "", cooldown=cooldown)

        received_code = True
        stage = "telegram"
        twofa: str | None = None
        try:
            await client.sign_in(
                phone=phone, code=str(code), phone_code_hash=sent.phone_code_hash
            )
        except errors.SessionPasswordNeededError:
            current = profile.get("current_2fa")
            if not isinstance(current, str) or not current:
                raise
            await client.sign_in(password=current)
            new_password = db.next_2fa_password()
            if not new_password:
                raise ValueError("DB 返回空的两步验证密码")
            changed = await client.edit_2fa(
                current_password=current, new_password=new_password, hint=""
            )
            if not changed:
                raise RuntimeError("Telegram 未确认两步验证密码更新")
            twofa = new_password

        stage = "profile"
        await _set_profile(client, profile)
        stage = "db"
        session = StringSession.save(client.session)
        if not session:
            raise RuntimeError("Telegram session 为空")
        db.save_account(
            phone,
            session,
            json.dumps(device),
            country,
            state="fresh",
            twofa=twofa,
            cost=float(sms_order.get("cost") or 0.0),
            # accounts.proxy 存完整代理 JSON, 养号器要原样复用同一条出口
            proxy=json.dumps({k: proxy.get(k) for k in ("scheme", "host", "port", "user", "pwd")},
                             ensure_ascii=False),
        )
        db.add_attempt(phone, country, f"{proxy.get('host')}:{proxy.get('port')}", "ok", None)
        return {"ok": True, "phone": phone, "session": session, "twofa": twofa}

    except errors.FloodWaitError as exc:
        return _record_failure(db, phone, f"flood:{exc.seconds}", country=country,
                               proxy=host or "", cooldown=cooldown)
    except (errors.PhoneNumberBannedError, errors.PhoneNumberInvalidError):
        return _record_failure(db, phone, "banned", country=country, proxy=host or "")
    except errors.PhoneNumberUnoccupiedError:
        return _record_failure(db, phone, "err:PhoneNumberUnoccupiedError",
                               country=country, proxy=host or "")
    except (
        errors.PhoneCodeEmptyError,
        errors.PhoneCodeInvalidError,
        errors.PhoneCodeExpiredError,
        errors.PhoneCodeHashEmptyError,
    ):
        return _record_failure(db, phone, "bad_code", country=country, proxy=host or "")
    except Exception as exc:
        if isinstance(exc, ProxyError) or (
            isinstance(exc, OSError) and stage == "telegram"
        ):
            return _record_failure(db, phone, "proxy", country=country,
                                   proxy=host or proxy.get("host", ""))
        return _record_failure(db, phone, f"err:{type(exc).__name__}",
                               country=country, proxy=host or "")
    finally:
        try:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception as exc:
                    logger.error("[REG] disconnect 失败 error=%s", type(exc).__name__)
        finally:
            await _settle_order(order_id, received_code)


async def run_batch(
    count: int,
    country: str,
    db: RegistrationDB,
    pool: ProxyPool | None = None,
    workers: int | None = None,
    cooldown: Cooldown | None = None,
) -> list[RegistrationResult]:
    """买 count 个号并注册。号码由接码平台在 buy() 时下发的, 所以入参是数量而不是号码表;
    自建卡池(SmsPool)同样在 buy() 里从 sim_pool.jsonl 挑号, 调用侧统一。"""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    if count < 1:
        raise ValueError("count 必须为正整数")
    country = _country(country)
    if workers is None:
        workers = int(os.getenv("REG_WORKERS") or cfg.workers)
    if workers < 1:
        raise ValueError("workers 必须为正整数")
    cooldown = cooldown or Cooldown()

    total = count
    done = 0
    lock = asyncio.Lock()

    async def process(job: dict[str, Any], proxy: dict[str, Any], db_: RegistrationDB) -> RegistrationResult:
        nonlocal done
        phone = ""
        order: dict[str, Any] | None = None
        try:
            order = await sms_provider().buy(country, "telegram")
            phone = str(order["phone"])
            device = build_device(country)
            result = await register_one(
                phone, order, proxy, db_, profile=device,
                country=country, cooldown=cooldown,
            )
        except Exception as exc:
            # 买号/解析阶段失败: 号还没进注册流程, 只记一次尝试
            reason = f"err:{type(exc).__name__}"
            result = _record_failure(db_, phone or "-", reason, country=country,
                                     proxy=proxy.get("host", ""), cooldown=cooldown)
        async with lock:
            done += 1
            logger.info("[REG] 第 %d/%d, phone=%s, ok=%s, reason=%s",
                        done, total, phone or "-", result["ok"], result.get("reason", "-"))
        return result

    jobs = [{"country": country, "index": i} for i in range(count)]
    if pool is not None:
        from pool import Scheduler

        return await Scheduler(db, pool).dispatch(jobs, process)  # type: ignore[arg-type]

    # 无池模式: 单线程穿行, 只用于本地联调
    results: list[RegistrationResult] = []
    for job in jobs:
        results.append(await process(job, {"host": "-", "port": 0}, db))
    return results
