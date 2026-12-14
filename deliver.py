from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import stat
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Annotated, Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from config import CFG
from db import DB

LOG = logging.getLogger("deliver")
TOKEN_TTL = 6 * 60 * 60


@dataclass(frozen=True, slots=True)
class Settings:
    secret: str
    base: str
    db_path: str
    download_dir: Path
    project_root: Path

    @classmethod
    def from_env(cls) -> "Settings":
        base = (os.environ.get("DELIVER_BASE") or CFG.deliver_base).rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise RuntimeError("DELIVER_BASE 必须是 http(s) 绝对地址")
        secret = os.environ.get("DELIVER_SECRET") or CFG.deliver_secret
        if not secret or secret == "[CARD_SITE_SHARED_SECRET]":
            raise RuntimeError("DELIVER_SECRET 未配置: 在 .env 写 DELIVER_SECRET=<与卡网一致的密钥>")
        download_dir = Path(os.environ.get("DELIVER_DOWNLOAD_DIR") or "data/dl").resolve()
        return cls(
            secret=secret,
            base=base,
            db_path=os.environ.get("DELIVER_DB_PATH") or CFG.db_path,
            download_dir=download_dir,
            project_root=Path.cwd().resolve(),
        )


class Downloads:
    """一次性下载令牌: 内存字典 + TTL, 发货与下载必须同一进程。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._tokens: dict[str, tuple[Path, float]] = {}

    def issue(self, path: Path) -> str:
        with self._lock:
            token = secrets.token_urlsafe(24)
            while token in self._tokens:
                token = secrets.token_urlsafe(24)
            self._tokens[token] = (path, time.monotonic() + TOKEN_TTL)
            return token

    def discard(self, token: str) -> None:
        with self._lock:
            self._tokens.pop(token, None)

    def take(self, token: str) -> Path | None:
        with self._lock:
            entry = self._tokens.pop(token, None)
            if entry is None or entry[1] <= time.monotonic():
                return None
            return entry[0]

    async def reap(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            with self._lock:
                for token in [t for t, (_, end) in self._tokens.items() if end <= now]:
                    del self._tokens[token]


@dataclass(frozen=True, slots=True)
class Service:
    settings: Settings
    db: DB
    downloads: Downloads
    secret_digest: bytes


def _resolve_archive(service: Service, value: str) -> Path:
    """tdata_path 允许绝对路径或相对项目根; 只放行 .zip 普通文件。"""
    raw = Path(value)
    path = (raw if raw.is_absolute() else service.settings.project_root / raw).resolve()
    if path.suffix.lower() != ".zip":
        raise FileNotFoundError("发货文件必须是 zip")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError("发货文件不是普通文件")
    return path


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings.from_env()
    settings.download_dir.mkdir(parents=True, exist_ok=True)
    db = DB(settings.db_path)
    downloads = Downloads()
    app.state.service = Service(
        settings, db, downloads,
        hashlib.sha256(settings.secret.encode("utf-8")).digest(),
    )
    reaper = asyncio.create_task(downloads.reap())
    try:
        yield
    finally:
        reaper.cancel()
        try:
            await reaper
        except asyncio.CancelledError:
            pass


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def reply(code: int, msg: str, data: Any = None, *, status: int = 200) -> JSONResponse:
    return JSONResponse({"code": code, "msg": msg, "data": data}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def service_for(request: Request) -> Service:
    return request.app.state.service


def authorized(secret: str | None, service: Service) -> bool:
    if not secret:
        return False
    digest = hashlib.sha256(secret.encode("utf-8", errors="surrogatepass")).digest()
    return hmac.compare_digest(digest, service.secret_digest)


def _goods_id(payload: dict[str, Any]) -> int:
    value = payload.get("goods_id")
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise HTTPException(422, "invalid goods_id")
    return value


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise HTTPException(422, f"invalid {key}")
    return value


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
    return reply(0, "invalid request", status=422)


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
    return reply(0, str(exc.detail), status=exc.status_code)


@app.exception_handler(Exception)
async def server_error(_request: Request, exc: Exception) -> JSONResponse:
    LOG.error("request failed", exc_info=exc)
    return reply(0, "server error", status=500)


@app.post("/api/deliver")
def deliver(request: Request, payload: Annotated[dict[str, Any], Body()]) -> JSONResponse:
    service = service_for(request)
    if not authorized(_text(payload, "secret"), service):
        return reply(0, "unauthorized", status=401)
    goods_id = _goods_id(payload)
    order_no = _text(payload, "order_no")
    contact = _text(payload, "contact")

    if service.db.has_order(order_no):
        return reply(0, "order already delivered", status=409)

    account = service.db.lease_ready(goods_id)   # 事务内取号并置 sold
    if account is None:
        return reply(0, "stock empty")

    token: str | None = None
    try:
        archive = account.get("tdata_path")
        if not archive:
            # session 号没有 tdata: 现场打一个只含 session 的 zip
            archive = str(service.db.make_session_archive(account["phone"]))
        path = _resolve_archive(service, archive)
        token = service.downloads.issue(path)
        service.db.create_order(order_no, goods_id, account["id"], contact, str(path))
        return reply(1, "ok", {
            "order": order_no,
            "account": {"phone": account["phone"], "twofa": account.get("twofa")},
            "download": f"{service.settings.base}/dl/{token}",
        })
    except BaseException:
        if token is not None:
            service.downloads.discard(token)
        raise


class OneShotFileResponse(FileResponse):
    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[Any]],
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        # 一次性链接每次发完整 ZIP; 屏蔽 Range 以免首个分段就把令牌消耗掉
        headers = [(k, v) for k, v in scope["headers"] if k.lower() not in {b"range", b"if-range"}]
        await super().__call__({**scope, "headers": headers}, receive, send)


@app.get("/dl/{token}", response_model=None)
def download(request: Request, token: str) -> FileResponse | JSONResponse:
    service = service_for(request)
    path = service.downloads.take(token)
    if path is None:
        return reply(0, "download token gone", status=410)
    try:
        path = _resolve_archive(service, str(path))
    except (FileNotFoundError, NotADirectoryError):
        return reply(0, "archive not found", status=404)
    return OneShotFileResponse(path, media_type="application/zip", filename=path.name,
                               headers={"Cache-Control": "no-store", "Accept-Ranges": "none"})


@app.post("/api/stock")
def stock(request: Request, payload: Annotated[dict[str, Any], Body()]) -> JSONResponse:
    goods_id = _goods_id(payload)
    db = service_for(request).db
    left = next((row["stock"] for row in db.catalog() if row["goods_id"] == goods_id), 0)
    return reply(1, "ok", {"left": left})


@app.get("/health")
def health(request: Request) -> JSONResponse:
    return reply(1, "ok", {"ok": True, "states": service_for(request).db.counts_by_state()})


@app.get("/admin/orders")
def admin_orders(
    request: Request,
    x_admin_key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
) -> JSONResponse:
    service = service_for(request)
    if not authorized(x_admin_key, service):
        return reply(0, "unauthorized", status=401)
    return reply(1, "ok", service.db.recent_orders(50))


def main() -> int:
    # 令牌在内存里, 发货和下载必须由同一个进程处理, 所以单进程 run
    uvicorn.run(app, host=os.environ.get("DELIVER_HOST", "0.0.0.0"),
                port=int(os.environ.get("DELIVER_PORT", "8000")), workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())