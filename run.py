"""run.py — 统一命令行入口。

    python run.py init                     建库 + 加载代理
    python run.py register --n 10 --country indonesia --workers 4
    python run.py warm --stage 1 --limit 20
    python run.py stats
    python run.py export --goods 1 --limit 20 --out data/export
    python run.py recheck
    python run.py deliver
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from config import CFG
from db import DB
from pool import Cooldown, ProxyPool


def _header(text: str) -> None:
    print(f"\n== {text} ==")


def _print_table(title: str, rows: list[dict[str, Any]], columns: list[str]) -> None:
    _header(title)
    if not rows:
        print("(empty)")
        return
    widths = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in columns}
    print("  ".join(c.ljust(widths[c]) for c in columns))
    print("  ".join("-" * widths[c] for c in columns))
    for row in rows:
        print("  ".join(str(row.get(c, "")).ljust(widths[c]) for c in columns))


# ---------------------------------------------------------------- 子命令
def cmd_init(args: argparse.Namespace) -> int:
    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    counts = pool.load(args.proxy_file or CFG.proxy_file)
    # 默认三个商品组; goods_id 之后要和独角数卡后台商品 ID 对齐
    for goods_id, name, hours, price in (
        (1, "印尼 tdata 3天", 72, 25.0),
        (2, "印度 tdata 3天", 72, 22.0),
        (3, "美区 tdata 7天", 168, 80.0),
    ):
        db.ensure_group(goods_id, name, hours, price)
    print(f"[RUN] init 建库 {CFG.db_path} 代理 {counts}")
    if args.recheck:
        stats = asyncio.run(pool.recheck(timeout=CFG.recheck_timeout, concurrency=4))
        print(f"[RUN] recheck ok={stats['ok']} fail={stats['fail']}")
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    import worker

    db = DB(CFG.db_path)
    pool = ProxyPool(db, CFG)
    if not db.list_proxies(args.country):
        print(f"[ERR] {args.country} 没有可用代理, 先跑 init")
        return 2
    results = asyncio.run(
        worker.run_batch(args.n, args.country, db, pool=pool,
                         workers=args.workers, cooldown=Cooldown())
    )
    ok = sum(1 for r in results if r.get("ok"))
    reasons: dict[str, int] = {}
    for r in results:
        if not r.get("ok"):
            key = str(r.get("reason", "?")).split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    print(f"[RUN] register 成功 {ok}/{len(results)} 失败分布 {reasons}")
    return 0 if ok else 1


def cmd_warm(args: argparse.Namespace) -> int:
    import warm

    db = DB(CFG.db_path)
    results = asyncio.run(warm.warm_batch(db, stage=args.stage, limit=args.limit))
    done = sum(1 for r in results if r.get("status") == "ok")
    print(f"[RUN] warm 处理 {len(results)} 个号, 完成 {done}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    db = DB(CFG.db_path)
    counts = db.counts_by_state()
    _print_table("counts_by_state", [{"state": k, "count": v} for k, v in counts.items()],
                 ["state", "count"])
    health = db.health_by_country(7)
    _print_table("health_by_country(7d)",
                 [{"country": r["country"], "tries": r["tries"], "ok": r["ok"],
                   "rate": f"{(r['rate'] or 0) * 100:.1f}%"} for r in health],
                 ["country", "tries", "ok", "rate"])
    proxies = ProxyPool(db, CFG).stats()
    _print_table("proxies", [{"item": k, "value": str(v)} for k, v in proxies.items()],
                 ["item", "value"])
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    import export

    db = DB(CFG.db_path)
    summary = export.export_ready(db, args.goods, args.limit, args.out)
    print(f"[RUN] export goods={summary['goods_id']} count={summary['count']} out={summary['out']}")
    return 0


def cmd_recheck(args: argparse.Namespace) -> int:
    db = DB(CFG.db_path)
    stats = asyncio.run(
        ProxyPool(db, CFG).recheck(timeout=CFG.recheck_timeout, concurrency=4)
    )
    print(f"[RUN] recheck ok={stats['ok']} fail={stats['fail']}")
    return 0


def cmd_deliver(args: argparse.Namespace) -> int:
    import deliver

    return deliver.main()


# ---------------------------------------------------------------- 解析
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="run.py", description="TG 号池产线命令行")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="建库并加载代理文件")
    s.add_argument("--proxy-file", default=None)
    s.add_argument("--recheck", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("register", help="批量注册")
    s.add_argument("--n", type=int, required=True)
    s.add_argument("--country", required=True)
    s.add_argument("--workers", type=int, default=None)
    s.set_defaults(func=cmd_register)

    s = sub.add_parser("warm", help="养号")
    s.add_argument("--stage", type=int, choices=(1, 2), default=None)
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_warm)

    s = sub.add_parser("stats", help="状态/成功率/代理统计")
    s.set_defaults(func=cmd_stats)

    s = sub.add_parser("export", help="导出 ready 号 zip")
    s.add_argument("--goods", type=int, required=True)
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--out", default="data/export")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("recheck", help="代理健康检查")
    s.set_defaults(func=cmd_recheck)

    s = sub.add_parser("deliver", help="起发货 API")
    s.set_defaults(func=cmd_deliver)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    print(f"[RUN] {args.cmd} start", flush=True)
    try:
        code = args.func(args)
    except KeyboardInterrupt:
        print("[ERR] 中断")
        return 130
    except Exception as exc:
        print(f"[ERR] {type(exc).__name__}: {exc}")
        return 2
    if code:
        print(f"[ERR] {args.cmd} 退出码 {code}")
        return int(code)
    print(f"[OK] {args.cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())