"""warm.py — 把 warmer.py 接到项目 DB 与 CFG 上。

warmer.py 自己按 sqlite3.Connection 写 (with conn: 事务 + conn.execute),
所以这里只做三件事: 推进状态机、拼环境参数、给一条独立连接。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import warmer
from config import CFG
from db import DB

_PROMOTE_HOURS = 6   # 注册后 6 小时才开始 T1


def _warmer_cfg() -> dict[str, str]:
    # warmer.Config.load 读的是大写键, 这里直接从 CFG 映射过去
    return {
        "TG_API_ID": str(CFG.api_id),
        "TG_API_HASH": CFG.api_hash,
        "WARM_CHANNELS": CFG.warm_channels,
        "WARM_FIRST_NAME": CFG.warm_first_name,
        "WARM_CONCURRENCY": str(CFG.warm_concurrency),
        "WARM_TIMEOUT_SECONDS": "300",
        "WARM_RPC_TIMEOUT_SECONDS": "20",
    }


def _connect() -> sqlite3.Connection:
    path = Path(CFG.db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


async def warm_batch(db: DB, stage: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """stage=None 表示按账号入库时长自动分档(T1/T2), 与 warmer 的 due_stage 逻辑一致。"""
    promoted = db.promote_fresh(_PROMOTE_HOURS)
    if promoted:
        print(f"[WARM] fresh -> warming 推进 {promoted} 个号")
    conn = _connect()
    try:
        return await warmer.warm_batch(conn, _warmer_cfg(), stage=stage, limit=limit)
    finally:
        conn.close()


def next_stage(created_at: int, state: str, ready_after_hours: int) -> int | None:
    return warmer.next_stage(created_at, state, ready_after_hours)