"""Telegram 预热任务。

db 使用专用 sqlite3.Connection，调用方不得在该连接上保留未提交事务。
accounts 字段：phone、session_hex、device、proxy、created_at、state、
last_error、ready_at。phone 唯一；时间字段为 Unix 秒；device 和 proxy
为 JSON 对象，proxy 可为 NULL。模块自行创建 warmer_progress 辅助表。

session_hex 是 Telethon StringSession 的 UTF-8 字节转成的十六进制文本。
device 使用 accounts.device 中保存的 Telethon 设备参数。
proxy 支持 SOCKS5 和 HTTP CONNECT；格式为
{"scheme": "socks5", "host": "...", "port": 1080, "username": "...", "password": "..."}。

必需配置：TG_API_ID、TG_API_HASH、WARM_CHANNELS（逗号分隔的公开用户名）、
WARM_FIRST_NAME（缺名时使用）、WARM_CONCURRENCY（工单部署值为 4）。
warm_batch 接受同名键的 cfg 映射，未提供的键从环境变量读取。
可选配置：WARM_TIMEOUT_SECONDS、WARM_RPC_TIMEOUT_SECONDS。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import random
import re
import secrets
import socket
import sqlite3
import struct
import time
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar

from telethon import TelegramClient, errors, functions, types
from telethon.network.connection import ConnectionTcpFull
from telethon.sessions import StringSession


T = TypeVar("T")
Username = re.compile(r"[A-Za-z0-9_]{1,32}\Z")
DeviceKeys = ("device_model", "system_version", "app_version", "lang_code", "system_lang_code")


@dataclass(frozen=True, slots=True)
class Config:
    api_id: int
    api_hash: str
    channels: tuple[str, ...]
    first_name: str
    concurrency: int
    timeout: int
    rpc_timeout: int

    @classmethod
    def load(
        cls, cfg: Mapping[str, Any] | None = None, *, batch: bool = False
    ) -> Config:
        def get(key: str, default: str = "") -> str:
            raw = cfg[key] if cfg is not None and key in cfg else os.getenv(key, default)
            return str(raw).strip()

        channels = tuple(dict.fromkeys(
            name.strip().removeprefix("@").lower()
            for name in get("WARM_CHANNELS").split(",")
            if name.strip()
        ))
        result = cls(
            api_id=int(get("TG_API_ID")),
            api_hash=get("TG_API_HASH"),
            channels=channels,
            first_name=get("WARM_FIRST_NAME"),
            concurrency=int(get("WARM_CONCURRENCY")) if batch else 1,
            timeout=int(get("WARM_TIMEOUT_SECONDS", "300")),
            rpc_timeout=int(get("WARM_RPC_TIMEOUT_SECONDS", "20")),
        )
        if (
            result.api_id <= 0 or not result.api_hash or not result.first_name
            or len(channels) < 2 or any(not Username.fullmatch(n) for n in channels)
            or result.concurrency <= 0 or result.timeout <= 0 or result.rpc_timeout <= 0
        ):
            raise ValueError("预热配置无效")
        return result


def next_stage(created_at: int, current_state: str, ready_after_hours: int) -> int | None:
    """ready_after_hours 是调用方算出的账号年龄（整小时）；本函数不读取时钟。"""
    if created_at < 0 or current_state != "warming" or ready_after_hours < 6:
        return None
    return 1 if ready_after_hours < 24 else 2


def _prepare(db: sqlite3.Connection) -> None:
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS warmer_progress (
                phone TEXT PRIMARY KEY,
                completed_stage INTEGER NOT NULL DEFAULT -1,
                lease_token TEXT,
                lease_until INTEGER NOT NULL DEFAULT 0,
                retry_after INTEGER NOT NULL DEFAULT 0,
                sandbox_tag TEXT NOT NULL
            )
        """)


def _claim(
    db: sqlite3.Connection, phone: str, stage: int, timeout: int
) -> tuple[str, str] | None:
    now = int(time.time())
    token = secrets.token_hex(16)
    # 条件更新与租约写入同一事务，避免多个进程同时使用同一份 session。
    with db:
        db.execute(
            "INSERT OR IGNORE INTO warmer_progress(phone, sandbox_tag) VALUES (?, ?)",
            (phone, secrets.token_hex(12)),
        )
        row = db.execute("""
            UPDATE warmer_progress
            SET lease_token = ?, lease_until = ?
            WHERE phone = ? AND completed_stage < ?
              AND lease_until <= ? AND retry_after <= ?
              AND EXISTS (
                  SELECT 1 FROM accounts AS a WHERE a.phone = warmer_progress.phone
                  AND ((? = 0 AND a.state <> 'ready') OR (? > 0 AND a.state = 'warming'))
              )
            RETURNING sandbox_tag
        """, (token, now + timeout + 60, phone, stage, now, now, stage, stage)).fetchone()
    return (token, row[0]) if row else None


def _finish(
    db: sqlite3.Connection,
    phone: str,
    token: str,
    stage: int,
    completed: bool,
    last_error: str | None,
    retry_after: int,
) -> int | None:
    now = int(time.time())
    ready_at = now if completed and stage == 2 else None
    with db:
        cursor = db.execute("""
            UPDATE warmer_progress
            SET completed_stage = CASE WHEN ? THEN ? ELSE completed_stage END,
                lease_token = NULL, lease_until = 0,
                retry_after = MAX(retry_after, ?)
            WHERE phone = ? AND lease_token = ?
        """, (completed, stage, retry_after, phone, token))
        if cursor.rowcount != 1:
            raise RuntimeError("预热租约已失效")
        if completed:
            db.execute("""
                UPDATE accounts SET state = ?, last_error = ?,
                    ready_at = CASE WHEN ? IS NOT NULL THEN ? ELSE ready_at END
                WHERE phone = ?
            """, ("ready" if stage == 2 else "warming", last_error, ready_at, ready_at, phone))
        else:
            db.execute("UPDATE accounts SET last_error = ? WHERE phone = ?", (last_error, phone))
    return ready_at


class ProxyConnection(ConnectionTcpFull):
    """交给 Telethon MTProto 传输层一个已建立隧道的非阻塞 TCP socket。"""

    async def _proxy_connect(
        self, timeout: float | None, local_addr: tuple[str, int] | None
    ) -> socket.socket:
        proxy = self._proxy
        scheme = str(proxy["scheme"]).lower()
        if scheme not in {"socks5", "http"}:
            raise ValueError("代理协议必须为 socks5 或 http")

        loop = asyncio.get_running_loop()
        async with asyncio.timeout(timeout):
            candidates = await loop.getaddrinfo(
                proxy["host"], int(proxy["port"]), type=socket.SOCK_STREAM
            )
            for family, kind, proto, _, address in candidates:
                sock = socket.socket(family, kind, proto)
                sock.setblocking(False)
                try:
                    if local_addr is not None:
                        sock.bind(local_addr)
                    await loop.sock_connect(sock, address)
                except OSError:
                    sock.close()
                    continue
                except BaseException:
                    sock.close()
                    raise
                try:
                    await self._handshake(sock, scheme, proxy)
                    return sock
                except BaseException:
                    sock.close()
                    raise
        raise ConnectionError("无法连接代理")

    async def _handshake(
        self, sock: socket.socket, scheme: str, proxy: Mapping[str, Any]
    ) -> None:
        loop = asyncio.get_running_loop()
        user = str(proxy.get("username") or "").encode()
        password = str(proxy.get("password") or "").encode()

        async def read_exact(size: int) -> bytes:
            data = bytearray()
            while len(data) < size:
                chunk = await loop.sock_recv(sock, size - len(data))
                if not chunk:
                    raise ConnectionError("代理提前关闭连接")
                data.extend(chunk)
            return bytes(data)

        if scheme == "http":
            host = f"[{self._ip}]" if ":" in self._ip else self._ip
            authority = f"{host}:{self._port}"
            request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n".encode("ascii")
            if user or password:
                request += b"Proxy-Authorization: Basic " + base64.b64encode(
                    user + b":" + password
                ) + b"\r\n"
            await loop.sock_sendall(sock, request + b"\r\n")
            # 按字节读到头部末尾，不预读隧道中的 MTProto 数据。
            header = bytearray()
            while not header.endswith(b"\r\n\r\n"):
                header.extend(await read_exact(1))
                if len(header) > 16384:
                    raise ConnectionError("代理响应头过大")
            status = header.split(b"\r\n", 1)[0].split()
            if len(status) < 2 or not status[0].startswith(b"HTTP/") or status[1] != b"200":
                raise ConnectionError("HTTP CONNECT 被拒绝")
            return

        method = 2 if user or password else 0
        await loop.sock_sendall(sock, bytes((5, 1, method)))
        if await read_exact(2) != bytes((5, method)):
            raise ConnectionError("SOCKS5 不接受请求的认证方式")
        if method == 2:
            if len(user) > 255 or len(password) > 255:
                raise ValueError("SOCKS5 凭据过长")
            await loop.sock_sendall(
                sock, bytes((1, len(user))) + user + bytes((len(password),)) + password
            )
            if await read_exact(2) != b"\x01\x00":
                raise ConnectionError("SOCKS5 认证失败")

        try:
            target = b"\x01" + socket.inet_pton(socket.AF_INET, self._ip)
        except OSError:
            try:
                target = b"\x04" + socket.inet_pton(socket.AF_INET6, self._ip)
            except OSError:
                host = self._ip.encode("idna")
                target = bytes((3, len(host))) + host
        await loop.sock_sendall(
            sock, b"\x05\x01\x00" + target + struct.pack("!H", self._port)
        )
        version, status, reserved, kind = await read_exact(4)
        if (version, status, reserved) != (5, 0, 0):
            raise ConnectionError("SOCKS5 CONNECT 被拒绝")
        if kind == 3:
            size = (await read_exact(1))[0]
        elif kind in {1, 4}:
            size = 4 if kind == 1 else 16
        else:
            raise ConnectionError("SOCKS5 返回了未知地址类型")
        await read_exact(size + 2)


def _avatar() -> bytes:
    """生成 PNG，不依赖磁盘文件。"""
    side = 96
    color = bytes(secrets.randbelow(144) + 32 for _ in range(3))
    pattern = secrets.token_bytes(15)
    rows = bytearray()
    for y in range(side):
        rows.append(0)
        for x in range(side):
            if 8 <= x < 88 and 8 <= y < 88:
                col = (x - 8) // 16
                index = ((y - 8) // 16) * 3 + min(col, 4 - col)
                if pattern[index] & 1:
                    rows.extend(color)
                    continue
            rows.extend(b"\xf0\xf2\xf5")

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + kind + data + struct.pack(
            "!I", zlib.crc32(kind + data)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


@dataclass(slots=True)
class Steps:
    timeout: int
    failures: list[str] = field(default_factory=list)
    retry_after: int = 0

    def record(self, label: str, exc: Exception) -> None:
        # 只记录错误类型，避免异常文本带入会话、代理凭据或请求内容。
        if isinstance(exc, errors.FloodWaitError):
            self.retry_after = max(self.retry_after, int(time.time()) + exc.seconds + 1)
            self.failures.append(f"{label}: FLOOD_WAIT_{exc.seconds}")
        else:
            self.failures.append(f"{label}: {type(exc).__name__}")

    async def run(self, label: str, action: Callable[[], Awaitable[T]]) -> T | None:
        # 账号级 FLOOD_WAIT 冷却期间不再向该账号发送请求。
        if time.time() < self.retry_after:
            self.failures.append(f"{label}: skipped_flood_wait")
            return None
        try:
            async with asyncio.timeout(self.timeout):
                return await action()
        except Exception as exc:
            self.record(label, exc)
            return None


def _channel_input(
    entity: types.Channel,
) -> tuple[types.InputChannel, types.InputPeerChannel]:
    if entity.access_hash is None:
        raise ValueError("频道缺少 access_hash")
    return (
        types.InputChannel(entity.id, entity.access_hash),
        types.InputPeerChannel(entity.id, entity.access_hash),
    )


async def _sandbox(client: TelegramClient, title: str) -> types.InputPeerChannel | None:
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if (
            isinstance(entity, types.Channel)
            and entity.title == title
            and entity.creator
            and entity.megagroup
            and not entity.username
            and not any(name.active for name in (entity.usernames or []))
        ):
            return _channel_input(entity)[1]
    return None


async def _actions(
    client: TelegramClient,
    me: types.User,
    cfg: Config,
    steps: Steps,
    stage: int,
    sandbox_tag: str,
) -> None:
    if stage == 0:
        if not me.photo or isinstance(me.photo, types.UserProfilePhotoEmpty):
            uploaded = await steps.run(
                "avatar_upload", lambda: client.upload_file(_avatar(), file_name="avatar.png")
            )
            if uploaded is not None:
                await steps.run(
                    "avatar_set", lambda: client(functions.photos.UploadProfilePhotoRequest(
                        file=uploaded
                    ))
                )
        await steps.run(
            "profile_update", lambda: client(functions.account.UpdateProfileRequest(
                first_name=me.first_name or cfg.first_name
            ))
        )
        return

    if stage == 1:
        joined: list[types.InputPeerChannel] = []
        for username in random.sample(cfg.channels, random.randint(2, min(3, len(cfg.channels)))):
            async def resolve() -> tuple[types.InputChannel, types.InputPeerChannel]:
                response = await client(functions.contacts.ResolveUsernameRequest(username))
                if not isinstance(response.peer, types.PeerChannel):
                    raise ValueError("用户名未指向公开频道")
                for entity in response.chats:
                    if (
                        isinstance(entity, types.Channel) and entity.broadcast
                        and entity.id == response.peer.channel_id
                    ):
                        return _channel_input(entity)
                raise ValueError("未找到公开广播频道")

            target = await steps.run("channel_resolve", resolve)
            if target is None:
                continue

            async def join() -> bool:
                try:
                    await client(functions.channels.JoinChannelRequest(target[0]))
                except errors.UserAlreadyParticipantError:
                    pass
                return True

            if await steps.run("channel_join", join):
                joined.append(target[1])

        await steps.run(
            "spambot_query", lambda: client.send_message("@SpamBot", "am I limited?")
        )
        if joined:
            peer = random.choice(joined)
            await steps.run(
                "channel_history", lambda: client(functions.messages.GetHistoryRequest(
                    peer=peer, offset_id=0, offset_date=None, add_offset=0,
                    limit=3, max_id=0, min_id=0, hash=0
                ))
            )
        return

    async def pick_channel() -> types.InputPeerChannel | None:
        peers = [
            _channel_input(dialog.entity)[1]
            async for dialog in client.iter_dialogs()
            if isinstance(dialog.entity, types.Channel)
            and dialog.entity.broadcast and not dialog.entity.left
            and dialog.entity.access_hash is not None
        ]
        return random.choice(peers) if peers else None

    peer = await steps.run("channel_pick", pick_channel)
    if peer is not None:
        await steps.run(
            "channel_history", lambda: client(functions.messages.GetHistoryRequest(
                peer=peer, offset_id=0, offset_date=None, add_offset=0,
                limit=5, max_id=0, min_id=0, hash=0
            ))
        )
    elif not any(item.startswith("channel_pick:") for item in steps.failures):
        steps.failures.append("channel_pick: no_joined_broadcast_channel")

    await asyncio.sleep(random.uniform(0.2, 1.0))
    title = f"Private sandbox {sandbox_tag}"

    async def get_or_create_sandbox() -> types.InputPeerChannel:
        existing = await _sandbox(client, title)
        if existing is not None:
            return existing
        updates = await client(functions.channels.CreateChannelRequest(
            title=title, about="Private test messages", megagroup=True
        ))
        for entity in getattr(updates, "chats", ()):
            if isinstance(entity, types.Channel) and entity.title == title:
                return _channel_input(entity)[1]
        raise RuntimeError("建群响应缺少目标群")

    group = await steps.run("sandbox_get_or_create", get_or_create_sandbox)
    if group is not None:
        count = random.randint(5, 10)
        for index in range(1, count + 1):
            await steps.run(
                f"sandbox_message_{index}",
                lambda: client.send_message(group, f"Test message {index}/{count}"),
            )
            if time.time() < steps.retry_after:
                break
            if index < count:
                await asyncio.sleep(random.uniform(2.0, 7.0) + random.uniform(0.2, 1.0))


async def _connect(client: TelegramClient) -> types.User:
    # 只重试连接/读取账号的临时传输失败，不重放发消息或建群等写操作。
    for attempt in range(2):
        try:
            await client.connect()
            me = await client.get_me()
            if not isinstance(me, types.User):
                raise PermissionError("已有 session 未授权")
            return me
        except (OSError, TimeoutError):
            if attempt:
                raise
            await client.disconnect()
            await asyncio.sleep(random.uniform(0.5, 1.5))
    raise AssertionError("不可达")


async def _warm(
    session_hex: str, device_json: str, proxy: dict, db: sqlite3.Connection,
    stage: int, phone: str, cfg: Config,
) -> dict:
    if stage not in (0, 1, 2):
        raise ValueError("stage 必须为 0、1 或 2")
    claimed = _claim(db, phone, stage, cfg.timeout)
    if not claimed:
        row = db.execute("SELECT state FROM accounts WHERE phone = ?", (phone,)).fetchone()
        return {
            "phone": phone, "stage": stage, "status": "skipped",
            "state": row[0] if row else None, "last_error": None, "ready_at": None,
        }

    import json

    token, sandbox_tag = claimed
    steps = Steps(cfg.rpc_timeout)
    completed = False
    client: TelegramClient | None = None
    ready_at: int | None = None
    last_error: str | None = None

    try:
        async with asyncio.timeout(cfg.timeout):
            device = json.loads(device_json)
            if not isinstance(device, dict) or any(
                not isinstance(device.get(key), str) or not device[key].strip()
                for key in DeviceKeys[:3]
            ):
                raise ValueError("accounts.device 缺少持久化设备参数")
            if any(key in device and not isinstance(device[key], str) for key in DeviceKeys):
                raise ValueError("设备参数必须是字符串")
            if not isinstance(proxy, dict):
                raise ValueError("proxy 必须为对象")
            session = StringSession(bytes.fromhex(session_hex).decode("utf-8"))
            if session.auth_key is None:
                raise ValueError("已有 session 缺少 auth_key")
            client = TelegramClient(
                session, cfg.api_id, cfg.api_hash,
                connection=ProxyConnection, proxy=proxy or None,
                timeout=cfg.rpc_timeout, request_retries=0, connection_retries=0,
                auto_reconnect=False, flood_sleep_threshold=0, receive_updates=False,
                **{key: device[key] for key in DeviceKeys if key in device},
            )
            me = await _connect(client)
            await _actions(client, me, cfg, steps, stage, sandbox_tag)
            completed = True
    except asyncio.CancelledError:
        steps.failures.append("stage: cancelled")
        raise
    except Exception as exc:
        steps.record("session_or_stage", exc)
    finally:
        try:
            if client is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(min(cfg.rpc_timeout, 30)):
                        await client.disconnect()
        finally:
            last_error = "; ".join(steps.failures) or None
            ready_at = _finish(
                db, phone, token, stage, completed, last_error, steps.retry_after
            )

    row = db.execute("SELECT state FROM accounts WHERE phone = ?", (phone,)).fetchone()
    return {
        "phone": phone, "stage": stage, "status": "completed" if completed else "failed",
        "state": row[0] if row else None, "last_error": last_error, "ready_at": ready_at,
    }


async def warm_stage(
    session_hex: str, device_json: str, proxy: dict, db, stage: int, phone: str
) -> dict:
    cfg = Config.load()
    _prepare(db)
    # 从账户行取已保存的参数，不用调用方临时传入的参数覆盖同一账号的会话或设备。
    saved = db.execute(
        "SELECT session_hex, device FROM accounts WHERE phone = ?", (phone,)
    ).fetchone()
    if saved is None or saved[0] != session_hex or saved[1] != device_json:
        raise ValueError("session_hex 和 device_json 必须与 accounts 中保存的值一致")
    return await _warm(saved[0], saved[1], proxy, db, stage, phone, cfg)


async def warm_batch(db, cfg, stage: int | None = None, limit: int = 50) -> list[dict]:
    import json

    if stage not in (None, 0, 1, 2) or limit < 0:
        raise ValueError("stage 或 limit 无效")
    if limit == 0 or stage == 0:
        return []
    config = Config.load(cfg, batch=True)
    _prepare(db)
    now = int(time.time())
    cutoff_6h, cutoff_24h = now - 6 * 3600, now - 24 * 3600
    rows = db.execute("""
        WITH due AS (
            SELECT a.phone, a.session_hex, a.device, a.proxy, a.created_at,
                   CASE WHEN a.created_at <= ? THEN 2 ELSE 1 END AS due_stage,
                   COALESCE(p.completed_stage, -1) AS completed_stage
            FROM accounts AS a
            LEFT JOIN warmer_progress AS p ON p.phone = a.phone
            WHERE a.state = 'warming' AND a.created_at BETWEEN 0 AND ?
              AND COALESCE(p.lease_until, 0) <= ?
              AND COALESCE(p.retry_after, 0) <= ?
        )
        SELECT phone, session_hex, device, proxy, created_at
        FROM due
        WHERE due_stage > completed_stage AND (? IS NULL OR due_stage = ?)
        ORDER BY created_at, phone
        LIMIT ?
    """, (cutoff_24h, cutoff_6h, now, now, stage, stage, limit)).fetchall()

    semaphore = asyncio.Semaphore(config.concurrency)
    tasks: list[asyncio.Task[dict]] = []

    async def run_one(row: Any, due_stage: int) -> dict:
        phone, session, device, proxy_json, _ = row
        try:
            try:
                proxy = json.loads(proxy_json) if proxy_json else {}
            except (TypeError, ValueError):
                proxy = None
            # 代理配置解析失败时保留无效值，使 _warm 记录失败而不是回退为直连。
            return await _warm(session, device, proxy, db, due_stage, phone, config)
        finally:
            semaphore.release()

    async with asyncio.TaskGroup() as group:
        for row in rows:
            created_at = row[4]
            due_stage = next_stage(created_at, "warming", (now - created_at) // 3600)
            if due_stage is None:
                continue
            # 由单个调度器控制全批次启动间隔；等待时不占用并发槽位。
            if tasks:
                await asyncio.sleep(random.uniform(20, 60))
            await semaphore.acquire()
            tasks.append(group.create_task(run_one(row, due_stage)))

    return [task.result() for task in tasks]
