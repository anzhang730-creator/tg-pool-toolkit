"""export.py — 把 ready 号打成买家可直接导入的 zip, 并回写 accounts.tdata_path 供卡网发货。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import tdata
from db import DB


def _buyer_readme(account: dict[str, Any]) -> str:
    return (
        f"phone: {account['phone']}\n"
        f"twofa: {account.get('twofa') or ''}\n"
        f"country: {account.get('country') or ''}\n"
        f"device: {account.get('device') or ''}\n\n"
        "导入方式 A(tdata): 把 tdata 目录放进 Telegram Desktop 工作目录后启动\n"
        "导入方式 B(session): 见 session.txt, 用 Telethon StringSession 加载\n"
    )


def export_ready(db: DB, goods_id: int, limit: int, out: str | Path) -> dict[str, Any]:
    """导出 stock_groups 里取到的 ready 号。号仍是 ready, 只有下单时才置 sold。"""
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = db.catalog()
    group = next((row for row in rows if row["goods_id"] == goods_id), None)
    if group is None:
        raise ValueError(f"stock_groups 里没有 goods_id={goods_id}")

    picked = [
        row for row in _ready_accounts(db, goods_id) if row
    ][:limit]

    manifest: list[dict[str, Any]] = []
    for account in picked:
        target = out_dir / f"{account['phone'].lstrip('+')}.zip"
        source = account.get("tdata_path")
        if source and Path(source).is_dir():
            tdata.pack_tdata(source, str(target))
            mode = "tdata"
        else:
            db.make_session_archive(account["phone"], out_dir=str(out_dir))
            target = out_dir / f"{account['phone'].lstrip('+')}.zip"
            mode = "session"
        db.set_archive(account["phone"], str(target.resolve()))
        manifest.append({
            "phone": account["phone"], "mode": mode,
            "zip": target.name, **tdata.zip_manifest(str(target)),
        })

    (out_dir / f"manifest-{goods_id}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"goods_id": goods_id, "count": len(manifest), "out": str(out_dir)}


def _ready_accounts(db: DB, goods_id: int) -> list[dict[str, Any]]:
    # 复用 lease_ready 的筛选口径(min_age_hours)但不改状态: 直接查一次同条件的行
    import sqlite3

    with sqlite3.connect(db.path, timeout=5) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT a.* FROM stock_groups AS g
            JOIN accounts AS a
              ON a.state = 'ready'
             AND a.created_at <= strftime('%s','now') - g.min_age_hours * 3600
            WHERE g.goods_id = ?
            ORDER BY a.created_at, a.id
            """,
            (goods_id,),
        ).fetchall()
        return [dict(row) for row in rows]