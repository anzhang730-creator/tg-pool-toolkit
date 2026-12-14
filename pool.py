from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp
from urllib.parse import unquote, urlsplit

from config import CFG
from db import DB

logger = logging.getLogger(__name__)

SCHEME_DEFAULT = "socks5"


# ---------------------------------------------------------------- 冷却队列
class Cooldown:
    """FloodWait 之后按号冷却, 磁盘落盘保证进程重启后仍生效。"""

    def __init__(self, path: str = "data/cooldown.json") -> None:
        self._path = Path(path)
        self._lock = threading.RLock()

    def add(self, phone: str, seconds: int) -> None:
        if not phone:
            raise ValueError("phone 不能为空")
        seconds = max(0, int(seconds))
        with self._lock:
            entries = self._read()
            expires_at = int(time.time()) + seconds
            entries[phone] = max(entries.get(phone, 0), expires_at)
            self._write(entries)

    def due(self) -> list[str]:
        now = int(time.time())
        with self._lock:
            return sorted(
                phone for phone, expires_at in self._read().items() if expires_at <= now
            )

    def purge(self) -> None:
        now = int(time.time())
        with self._lock:
            entries = self._read()
            active = {phone: end for phone, end in entries.items() if end > now}
            if len(active) != len(entries):
                self._write(active)

    def _read(self) -> dict[str, int]:
        try:
            with self._path.open(encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"冷却文件格式无效: {self._path}")
        return {str(k): int(v) for k, v in data.items()}

    def _write(self, entries: dict[str, int]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self._path.parent, prefix=".cooldown.")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(entries, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self._path)  # 同目录原子替换
        finally:
            tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- 代理池
def parse_proxy_line(line: str) -> dict[str, Any] | None:
    """两种写法:
    1) host:port:user:pwd:country[:scheme]
    2) URL 形式 (住宅代理网关常用): socks5://user-sessid-{sess}:pwd@host:port#country
       user 里的 {sess} 每次 pick 时替换成随机会话 ID -> 同一账号粘在同一个出口 IP 上
    """
    raw = line.strip()
    if raw.startswith(("#", "//")):
        return None
    if "://" in raw.split()[0]:
        frag = raw.split("#", 1)[1].strip().lower() if "#" in raw else ""
        body = raw.split("#", 1)[0]
        u = urlsplit(body)
        user = unquote(u.username or "")
        pwd = unquote(u.password or "")
        return {
            "host": u.hostname or "",
            "port": u.port or 0,
            "user": user,
            "pwd": pwd,
            "country": frag,
            "scheme": (u.scheme or SCHEME_DEFAULT).lower(),
            # 住宅代理网关: 用户名里带会话占位符, 每号换一个 sessid 就换/粘一个出口
            "template": ("{sess}" in user) or ("{sess}" in pwd),
        }
    line = raw.split("#", 1)[0].strip()
    if not line:
        return None
    parts = line.split(":")
    if len(parts) == 5:
        host, port, user, pwd, country = parts
        scheme = SCHEME_DEFAULT
    elif len(parts) == 6:
        host, port, user, pwd, country, scheme = parts
    else:
        raise ValueError(f"代理行格式错误(需 5 或 6 列): {line[:40]}")
    return {
        "host": host.strip(),
        "port": int(port),
        "user": user.strip(),
        "pwd": pwd.strip(),
        "country": country.strip().lower(),
        "scheme": scheme.strip().lower() or SCHEME_DEFAULT,
    }


class ProxyPool:
    """按国家 + 每日每 IP 上限分配代理; 出口 IP 复用率直接决定注册存活率。"""

    def __init__(self, db: DB, cfg=CFG) -> None:
        self.db = db
        self.cfg = cfg
        self._rr: dict[str, int] = {}       # 国家 -> 轮询游标, 分摊同段 IP 的压力

    # 每次启动都从文件重新同步一次, 幂等
    def load(self, path: str | os.PathLike[str] | None = None) -> dict[str, int]:
        file = Path(path or self.cfg.proxy_file).expanduser()
        counts: dict[str, int] = {}
        if not file.is_file():
            raise FileNotFoundError(f"代理文件不存在: {file}")
        with file.open(encoding="utf-8-sig") as stream:
            for line in stream:
                item = parse_proxy_line(line)
                if item is None:
                    continue
                self.db.upsert_proxy(
                    item["host"], item["port"], item["user"], item["pwd"],
                    item["country"], item.get("scheme", SCHEME_DEFAULT),
                )
                counts[item["country"]] = counts.get(item["country"], 0) + 1
        logger.info("[POOL] 已加载代理 %s", counts)
        return counts

    def _used_today(self) -> dict[str, int]:
        return self.db.proxies_used_today()

    def pick(self, country: str) -> dict[str, Any] | None:
        country = (country or "").strip().lower()
        rows = self.db.list_proxies(country) if country else self.db.list_proxies()
        if not rows:
            return None
        used = self._used_today()
        alive = [
            row for row in rows
            if row["alive"] and used.get(row["host"], 0) + used.get(
                f"{row['host']}:{row['port']}", 0) < self.cfg.per_ip_daily
        ]
        if not alive:
            logger.warning("[POOL] %s 当日可用代理耗尽", country)
            return None
        # fail_count 低者优先, 同级随机打散 -> 不在同一 IP 上连续连坐两个号
        alive.sort(key=lambda row: (row["fail_count"] or 0, random.random()))
        cursor = self._rr.get(country, 0)
        chosen = dict(alive[cursor % len(alive)])
        self._rr[country] = cursor + 1
        # 住宅代理网关: 用 sessid 把本次注册粘在同一个出口 IP 上(全程 1-10 分钟不跳)
        if "{sess}" in (chosen.get("user") or "") or "{sess}" in (chosen.get("pwd") or ""):
            sid = secrets.token_hex(4)
            chosen["user"] = (chosen.get("user") or "").replace("{sess}", sid)
            chosen["pwd"] = (chosen.get("pwd") or "").replace("{sess}", sid)
            chosen["session_id"] = sid
        return chosen

    def release(self, proxy: dict[str, Any] | None, ok: bool) -> None:
        if not proxy:
            return
        self.db.mark_proxy(proxy["host"], bool(ok), int(proxy["port"]))

    async def _probe(self, row: dict[str, Any], session: aiohttp.ClientSession,
                     timeout: float) -> tuple[str, bool, str]:
        host, port = row["host"], int(row["port"])
        scheme = (row.get("scheme") or SCHEME_DEFAULT).lower()
        user, pwd = row.get("user") or "", row.get("pwd") or ""
        cred = f"{user}:{pwd}@" if user else ""
        proxy_url = f"{scheme}://{cred}{host}:{port}"

        # socks5 走真实出网探测(顺带拿出口 IP 归属国), 这样"端口开着但隧道不通"的节点会被判死
        try:
            from aiohttp_socks import ProxyConnector
        except ImportError:
            ProxyConnector = None  # type: ignore[assignment]
        if scheme == "socks5" and ProxyConnector is not None:
            try:
                connector = ProxyConnector.from_url(proxy_url, rdns=True)
                async with aiohttp.ClientSession(
                    connector=connector, timeout=aiohttp.ClientTimeout(total=timeout)
                ) as own:
                    async with own.get(
                        "http://ip-api.com/json/?fields=query,countryCode,isp",
                    ) as resp:
                        data = await resp.json(content_type=None)
                ip = str(data.get("query") or "")
                return host, bool(ip), f"{ip} {data.get('countryCode', '')} {data.get('isp', '')}"
            except Exception as exc:
                return host, False, type(exc).__name__

        try:
            if scheme == "http":
                async with session.get(
                    "http://ip-api.com/json/?fields=query,countryCode,isp",
                    proxy=proxy_url, timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    data = await resp.json(content_type=None)
                    return host, resp.status == 200, str(data.get("query", ""))
            # 没有 socks 客户端库: 退回端口探测(只能证明端口存活)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout
            )
            writer.close()
            await writer.wait_closed()
            return host, True, f"{host}:{port} tcp-only"
        except Exception as exc:  # 单点失败只影响该代理
            return host, False, type(exc).__name__

    async def recheck(self, timeout: float = 8.0, concurrency: int = 20) -> dict[str, int]:
        rows = self.db.list_proxies()
        if not rows:
            return {"ok": 0, "fail": 0}
        sem = asyncio.Semaphore(concurrency)
        stats = {"ok": 0, "fail": 0}

        async with aiohttp.ClientSession() as session:
            async def one(row: dict[str, Any]) -> None:
                async with sem:
                    host, ok, detail = await self._probe(row, session, timeout)
                    self.db.mark_proxy(host, ok)
                    stats["ok" if ok else "fail"] += 1
                    if not ok:
                        logger.debug("[POOL] 代理失效 %s (%s)", host, detail)

            await asyncio.gather(*(one(row) for row in rows))
        logger.info("[POOL] 健康检查 ok=%d fail=%d", stats["ok"], stats["fail"])
        return stats

    def stats(self) -> dict[str, Any]:
        rows = self.db.list_proxies()
        used = self._used_today()
        by_country: dict[str, int] = {}
        for row in rows:
            by_country[row["country"]] = by_country.get(row["country"], 0) + 1
        return {
            "total": len(rows),
            "alive": sum(1 for row in rows if row["alive"]),
            "by_country": by_country,
            "used_today": used,
        }


# ---------------------------------------------------------------- 调度器
Handler = Callable[[dict[str, Any], dict[str, Any], DB], Awaitable[dict[str, Any]]]


class Scheduler:
    """并发限速调度。复杂度 O(n / workers), 抖动 sleep 期间不占并发槽。"""

    def __init__(self, db: DB, pool: ProxyPool, cfg=CFG) -> None:
        self.db = db
        self.pool = pool
        self.cfg = cfg

    async def dispatch(self, jobs: list[dict[str, Any]], handler: Handler) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(self.cfg.workers)
        low, high = self.cfg.reg_jitter
        results: list[dict[str, Any]] = [None] * len(jobs)  # type: ignore[list-item]

        async def one(index: int, job: dict[str, Any]) -> None:
            async with sem:
                proxy = self.pool.pick(job.get("country", ""))
                if proxy is None:
                    results[index] = {"ok": False, "phone": job.get("phone", ""),
                                      "reason": "no_proxy"}
                    return
                try:
                    results[index] = await handler(job, proxy, self.db)
                except Exception as exc:
                    logger.exception("[POOL] job 异常 %s", job.get("phone", ""))
                    results[index] = {"ok": False, "phone": job.get("phone", ""),
                                      "reason": f"err:{type(exc).__name__}"}
                finally:
                    # 业务失败(没收到码/号码被封)不代表出口有问题, 只有代理类错误才计失败
                    reason = str((results[index] or {}).get("reason", ""))
                    bad_proxy = reason == "proxy" or reason.startswith("err:")
                    self.pool.release(proxy, not bad_proxy)
            # 抖动放在信号量之外: 已经跑完的号不再霸占并发名额
            await asyncio.sleep(random.uniform(low, high))

        await asyncio.gather(*(one(i, job) for i, job in enumerate(jobs)))
        return results


def load_phones(path: str | os.PathLike[str]) -> list[str]:
    """每行一个号, 或 country,phone; 保留 + 与前置 0。"""
    phones: list[str] = []
    with open(path, encoding="utf-8-sig") as stream:
        for line_no, line in enumerate(stream, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            fields = [part.strip() for part in line.split(",")]
            if len(fields) == 1:
                phones.append(fields[0])
            elif len(fields) == 2:
                phones.append(fields[1])
            else:
                raise ValueError(f"{path}:{line_no} 格式应为 phone 或 country,phone")
    return phones