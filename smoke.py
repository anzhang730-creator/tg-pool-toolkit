"""smoke.py — 不联网的端到端自检: 建库/状态机/代理池/导出/发货 API。

    python smoke.py
全部通过打印 SMOKE OK; 任一断言失败抛异常并退出码 1。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["DELIVER_SECRET"] = "smoke-secret"
os.environ["DELIVER_BASE"] = "http://127.0.0.1:8000"
os.environ.setdefault("FIVESIM_TOKEN", "smoke-token")
os.environ.setdefault("SMS_PROVIDER", "5sim")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

checks: list[str] = []



def ok(label: str) -> None:
    checks.append(label)
    print(f"  [ok] {label}")


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="tgpool-smoke-"))
    db_path = str(workdir / "shop.db")

    print("[1] config")
    from config import CFG, pick_device
    # api_id 允许 6 / 2040 等官方标识, 只校验是正整数且哈希非空
    assert isinstance(CFG.api_id, int) and CFG.api_id > 0
    assert len(CFG.api_hash) >= 16
    dev = pick_device("ID")
    assert set(dev) >= {"device_model", "system_version", "app_version"}
    ok("config/pick_device")

    print("[2] db + 状态机")
    from db import DB
    db = DB(db_path)
    db.ensure_group(1, "test", 0, 25.0)
    db.add_attempt("+6200000001", "indonesia", "1.2.3.4:1080", "ok", None)
    aid = db.save_account("+6200000001", "SESSION_HEX", json.dumps(dev), "indonesia",
                          twofa="TG2FA123456", cost=0.3,
                          proxy=json.dumps({"scheme": "socks5", "host": "1.2.3.4", "port": 1080}))
    assert aid > 0
    db.save_account("+6200000002", "S2", json.dumps(dev), "indonesia")
    db.promote_fresh(0)  # hours=0 -> 立刻推进
    assert db.get_account("+6200000002")["state"] == "warming"
    db.set_state("+6200000002", "ready")
    row = db.lease_ready(1)
    assert row and row["phone"] in {"+6200000001", "+6200000002"}
    assert db.get_account(row["phone"])["state"] == "sold"
    assert db.counts_by_state()["sold"] == 1
    ok("db 状态机 fresh->warming->ready->sold")

    print("[3] 代理池 + 冷却")
    from pool import Cooldown, ProxyPool, load_phones, parse_proxy_line
    proxy_file = workdir / "proxies.txt"
    proxy_file.write_text(
        "# comment\n1.2.3.4:1080:u:p:indonesia\n1.2.3.5:1080:u:p:indonesia:http\n",
        encoding="utf-8")
    p = parse_proxy_line("1.2.3.6:1080:u:p:india:http")
    assert p["scheme"] == "http" and p["port"] == 1080
    pool = ProxyPool(db, CFG)
    loaded = pool.load(proxy_file)
    assert loaded == {"indonesia": 2}, loaded
    picked = pool.pick("indonesia")
    assert picked and picked["host"] in {"1.2.3.4", "1.2.3.5"}
    cd = Cooldown(str(workdir / "cooldown.json"))
    cd.add("+6200000001", 0)
    assert "+6200000001" in cd.due()
    cd.purge()
    phones = workdir / "phones.txt"
    phones.write_text("+6200000003\nindonesia,+6200000004\n# x\n", encoding="utf-8")
    assert load_phones(phones) == ["+6200000003", "+6200000004"]
    ok("pool/ProxyPool/Cooldown/load_phones")

    print("[4] 接码抽象")
    from sms import SmsOrder, SmsError, SmsProvider, get_provider
    prov = get_provider("5sim")
    assert hasattr(prov, "buy") and hasattr(prov, "wait_code")
    hero = get_provider("herosms")
    assert isinstance(hero, SmsProvider) and type(hero).__name__ == "HeroSms"
    hero._api_key = ""          # 缺 key 时立即失败, 不发起网络请求
    try:
        asyncio.run(hero.buy("indonesia"))
        raise AssertionError("hero 缺 key 应当抛 SmsError")
    except SmsError as exc:
        assert "missing api_key" in str(exc), exc
    from sms_hero import _COUNTRY_IDS
    assert _COUNTRY_IDS["indonesia"] == 6 and _COUNTRY_IDS["usa"] == 187
    ok("sms 工厂 + hero-sms 契约/国家表")

    print("[5] worker/warmer/tdata 导入")
    import warmer
    import worker
    import tdata
    assert warmer.next_stage(int(time.time()) - 7 * 3600, "warming", 7) == 1
    assert warmer.next_stage(int(time.time()) - 30 * 3600, "warming", 30) == 2
    assert worker.build_device("indonesia")["lang_code"]
    assert tdata.ui_texts("en")["next"]
    ok("worker/warmer/tdata 模块可导入, 阶段函数正确")

    print("[6] 导出 + 发货")
    from export import export_ready
    db.save_account("+6200000005", "S5", json.dumps(dev), "indonesia", state="ready")
    summary = export_ready(db, 1, 10, workdir / "export")
    assert summary["count"] >= 1, summary
    assert (workdir / "export" / "manifest-1.json").is_file()

    import deliver
    from fastapi.testclient import TestClient
    os.environ["DELIVER_DB_PATH"] = db_path
    os.environ["DELIVER_DOWNLOAD_DIR"] = str(workdir / "dl")
    with TestClient(deliver.app) as client:
        r = client.post("/api/deliver", json={
            "secret": "smoke-secret", "goods_id": 1,
            "order_no": "SMOKE-1", "contact": "buyer"})
        body = r.json()
        assert r.status_code == 200 and body["code"] == 1, body
        url = body["data"]["download"].split("/dl/")[1]
        assert client.post("/api/deliver", json={
            "secret": "smoke-secret", "goods_id": 1,
            "order_no": "SMOKE-1", "contact": "buyer"}).json()["code"] == 0
        dl = client.get(f"/dl/{url}")
        assert dl.status_code == 200 and len(dl.content) > 100, (dl.status_code, len(dl.content))
        assert client.get(f"/dl/{url}").status_code == 410          # 一次性令牌
        assert client.post("/api/deliver", json={
            "secret": "bad", "goods_id": 1, "order_no": "X", "contact": "c"}).status_code == 401
        assert client.post("/api/stock", json={"goods_id": 1}).json()["code"] == 1
        assert client.get("/health").json()["code"] == 1
    ok("export + deliver(发货/下载/一次性/鉴权/库存/健康)")

    print("[7] 命令行入口")
    import run
    parser = run.build_parser()
    for argv in (["init"], ["stats"], ["recheck"],
                 ["register", "--n", "1", "--country", "indonesia"],
                 ["warm", "--stage", "1", "--limit", "1"],
                 ["export", "--goods", "1", "--out", str(workdir / "e2")]):
        args = parser.parse_args(argv)
        assert callable(args.func)
    ok("run.py 子命令解析")

    print(f"\nSMOKE OK ({len(checks)} checks)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"\nSMOKE FAIL: {exc}")
        raise