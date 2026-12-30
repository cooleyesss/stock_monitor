# -*- coding: utf-8 -*-
"""T侧反T改进隔离回测(2026-12-28): 超跌禁反T + 上行止损, 半年窗口(120交易日)
用法: python lab/tools/ttrade_oversold_test.py [--days 120]
数据/镜像/指标全部复用 lab/tools/ttrade_rules_test.py(baostock 5分钟K缓存)
只读: 不读写实盘状态与成交流水
基线 = 现行生产参数镜像(筹码滞涨+午盘重预测+急拉高抛+SVM方向闸门+单腿2倍量+1/3底仓保护)
说明: 成本按"全部非盈利"处理(无逐日成本), 底仓保护全程生效, 与生产略有出入
"""
import argparse
import contextlib
import io
import sys

sys.path.insert(0, r"d:\trae_projects\stock_monitor")

from ttrade import bt_ttrade as bt  # noqa: E402
from lab.tools import ttrade_rules_test as h  # noqa: E402


def run(data, days, rules):
    chip = {"pct": h.config.V3_CHIP_PCT, "days": h.config.V3_CHIP_DAYS,
            "float_mult": h.config.V3_CHIP_FLOAT_MULT, "stall_n": h.config.V3_STALL_N,
            "stall_dev": h.config.V3_STALL_DEV, "support_dev": h.config.V3_SUPPORT_DEV,
            "edge": h.config.V3_CHIP_EDGE, "inside_block": h.config.V3_INSIDE_BLOCK}
    spike = {"pct": h.config.V3_SPIKE_PCT, "dev": 3.0, "min_pct": 2.5, "bars": 4,
             "back": h.config.V3_SPIKE_BACK}
    with contextlib.redirect_stdout(io.StringIO()):
        res, det, _ = bt.run_backtest(
            list(h.SHARES), h.SHARES, data=data, run_old_too=False, chip_cfg=chip,
            ml_cfg={"block_buy": "all", "block_sell": True}, lunch_en=True,
            spike_cfg=spike, rules=rules)
    return h.metrics(res["NEW"], det["NEW"], days), det["NEW"], res["NEW"]


def by_stock(det):
    """反T类配对盈亏按个股汇总(剔除隔日T)"""
    out = {}
    for _, _, nm, ts, _ in det:
        for p in bt.fifo_pairs(ts):
            if "隔日T" in (p.get("tag") or ""):
                continue
            a = out.setdefault(nm, [0, 0.0])
            a[0] += 1
            a[1] += p["pnl"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()
    # 只读本地缓存(baostock 为IP黑名单, 不联网); 缓存截至其最后构建日
    import json
    import os
    if not os.path.exists(h.CACHE):
        raise SystemExit(f"缺少5分钟K缓存: {h.CACHE}")
    cache = json.load(open(h.CACHE, encoding="utf-8"))
    data = {}
    for c in h.SHARES:
        cnt = {}
        for b in cache[f"m5_{c}"]:
            cnt[b["dt"][:10]] = cnt.get(b["dt"][:10], 0) + 1
        full = sorted(d for d, n in cnt.items() if n >= 48)[-a.days:]
        data[c] = {"m5": [b for b in cache[f"m5_{c}"] if b["dt"][:10] in full],
                   "days": full}
    days = sorted(set().union(*[set(v["days"]) for v in data.values()]))
    print(f"回测窗口: {days[0]} ~ {days[-1]} ({len(days)}个交易日)")

    orig = h.quotes.fetch_kline_bars

    def fake(code, klt=None, lmt=None):
        key = "999999" if code == h.config.REGIME_INDEX_ALIAS else str(code)
        if str(klt) == "101" and f"d_{key}" in cache:
            return cache[f"d_{key}"]
        if str(klt) == "5" and key in data:
            return data[key]["m5"]
        return orig(code, klt, lmt)
    bt.quotes.fetch_kline_bars = fake
    bt._ML["daily"] = {c: {"bars": cache[f"d_{c}"]} for c in h.SHARES}

    base = {"lot_mult": 2.0, "base_keep": 1.0 / 3, "profit_free": True}
    old = {"lot_mult": 1.0}
    tests = [("基线·现行生产参数", base),
             ("参照·旧参数(单腿1倍量)", old)]
    for x in (0.05, 0.08, 0.10):
        tests.append((f"超跌禁反T(近3日跌≥{x:.0%})", {**base, "oversold_block": x}))
    tests.append(("超跌禁反T-5%·急拉豁免", {**base, "oversold_block": 0.05,
                                        "os_allow_spike": True}))
    for k in (0.5, 1.0, 1.5):
        tests.append((f"上行止损k={k}", {**base, "up_stop": k}))
    for x in (0.05, 0.08):
        for k in (1.0, 1.5):
            tests.append((f"超跌-({x:.0%})+上行止损k={k}",
                          {**base, "oversold_block": x, "up_stop": k}))
    rows = []
    for tag, r in tests:
        m, det, _ = run(data, days, r)
        rows.append((tag, m))
        print(h.line(tag, m), flush=True)
        if tag.startswith("基线"):
            print("  基线反T配对·按个股:",
                  {k: f"{v[0]}笔 {v[1]:+,.0f}元" for k, v in by_stock(det).items()},
                  flush=True)
    best = max(rows, key=lambda z: z[1]["pnl"])[0]
    m, det, _ = run(data, days, dict(tests[[t for t, _ in rows].index(best)][1]))
    print(f"  {best} 反T配对·按个股:",
          {k: f"{v[0]}笔 {v[1]:+,.0f}元" for k, v in by_stock(det).items()})


if __name__ == "__main__":
    main()
