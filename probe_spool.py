"""probe_spool.py — smspool 价格探测 + 最便宜选项筛选。

API:
  GET  /request/balance?key=
  GET  /country/retrieve_all            -> [{ID,name,short_name,cc,region}]
  GET  /service/retrieve_all            -> [{ID,name}]
  GET  /request/price?key=&country=<short>&service=<name>
  买号 POST /purchase/create            (key,country,service,quantity)
  查码 GET  /request/check?key=&orderid=
  取消 POST /purchase/cancel            (key,orderid)   未收到码时可退
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request

K = os.environ.get("SMSPOOL_KEY", "")
BASE = "https://api.smspool.net"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131"}
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(path: str, **params) -> tuple[int, str]:
    params["key"] = K
    url = f"{BASE}{path}?" + urllib.parse.urlencode(params)
    try:
        with OP.open(urllib.request.Request(url, headers=UA), timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as exc:
        body = ""
        if hasattr(exc, "read"):
            try:
                body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
        return -1, f"{type(exc).__name__}: {body}"


def post(path: str, **data) -> tuple[int, str]:
    data["key"] = K
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=body, headers={
        **UA, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with OP.open(req, timeout=40) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as exc:
        text = ""
        if hasattr(exc, "read"):
            try:
                text = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
        return -1, f"{type(exc).__name__}: {text}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--countries", nargs="*", default=[
        "ID", "PH", "VN", "TH", "MY", "IN", "GB", "US", "BR", "MX", "ZA", "KE", "CA", "CL"])
    ap.add_argument("--service", default="Telegram")
    ap.add_argument("--top", type=int, default=25)
    a = ap.parse_args()

    st, body = get("/request/balance")
    print(f"余额: {body[:80]}")

    st, svc_body = get("/service/retrieve_all")
    services = json.loads(svc_body)
    match = [s for s in services if a.service.lower() in str(s.get("name", "")).lower()]
    print(f"服务匹配 {a.service!r}: {match[:5]}")

    st, c_body = get("/country/retrieve_all")
    countries = {c["short_name"]: c for c in json.loads(c_body)}
    print(f"国家数 {len(countries)}")

    rows = []
    for short in a.countries:
        st, p_body = get("/request/price", country=short, service=a.service)
        try:
            info = json.loads(p_body)
        except Exception:
            info = {"raw": p_body[:60]}
        cost = info.get("price") or info.get("cost")
        stock = info.get("quantity") or info.get("stock") or info.get("count")
        rows.append((short, cost, stock, info))

    print(f"\n{'国家':<6}{'单价':>10}{'库存':>10}")
    numeric = [r for r in rows if isinstance(r[1], (int, float))]
    numeric.sort(key=lambda r: float(r[1]))
    for short, cost, stock, info in numeric[: a.top]:
        print(f"{short:<6}{float(cost):>10.4f}{str(stock):>10}")
    bad = [r for r in rows if not isinstance(r[1], (int, float))]
    if bad:
        print("\n无报价/异常:", [(r[0], str(r[3])[:50]) for r in bad][:6])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())