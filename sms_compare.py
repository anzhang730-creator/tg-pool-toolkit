"""sms_compare.py — 扒各接码平台的 Telegram 公开报价, 找性价比最高的号源。

5sim 的 guest 接口免费且带"供应商 + 库存 + 成功率", 最能反映号段干净度:
    https://5sim.net/v1/guest/prices?product=telegram
    -> {"telegram": {"indonesia": {"virtual34": {"cost":..,"count":..,"rate":..}}}}

判读要点:
  rate(近 24h 成功率) 高 = 号段被反复用过但还能收码; rate 很低 = 烂段
  真正要的是 send_code 返回 SentCodeTypeSms, 这个脚本先按价格+成功率排出候选。
"""
from __future__ import annotations

import asyncio
import json
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131"}


def get_json(url: str, timeout: float = 30.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


async def main() -> int:
    data = get_json("https://5sim.net/v1/guest/prices?product=telegram")["telegram"]
    targets = ["indonesia", "philippines", "vietnam", "thailand", "malaysia",
               "india", "united kingdom", "usa", "germany", "kazakhstan", "kyrgyzstan"]
    print(f"{'国家':<16}{'供应商':<16}{'单价':>8}{'库存':>10}{'24h成功率':>10}")
    rows = []
    for country in targets:
        providers = data.get(country) or {}
        for name, info in providers.items():
            cost = info.get("cost")
            count = info.get("count") or 0
            rate = info.get("rate") or 0
            if cost is None or count <= 0:
                continue
            rows.append((country, name, cost, count, rate))

    # 按"单号成本 / 成功率"排, 成功率 0 的按极低处理
    def score(r):
        country, name, cost, count, rate = r
        eff = cost / (max(rate, 1) / 100.0)
        return eff

    rows.sort(key=score)
    for country, name, cost, count, rate in rows[:30]:
        print(f"{country:<16}{name:<16}{cost:>8.4f}{count:>10}{rate:>9.2f}%")

    with open(".build/5sim_prices.json", "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    print(f"\n共 {len(rows)} 条候选, 已存 .build/5sim_prices.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))