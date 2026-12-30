# -*- coding: utf-8 -*-
"""ttrade v3 全策略审计回测(2026-12-28): 逐项开关对照, 半年窗口(120交易日)
用法: python lab/tools/ttrade_audit_test.py [--days 120]
只读: 不读写实盘状态与成交流水; 数据复用 lab/tools/ttrade_rules_test.py 的本地缓存
基线 = 现行生产参数镜像; 成本按"全部非盈利"处理(无逐日成本), 底仓保护全程生效
"""
import argparse
import collections
import contextlib
import io
import json
import os
import sys

sys.path.insert(0, r"d:\trae_projects\stock_monitor")

from ttrade import bt_ttrade as bt  # noqa: E402
from lab.tools import ttrade_rules_test as h  # noqa: E402


def load(days):
    if not os.path.exists(h.CACHE):
        raise SystemExit(f"缺少5分钟K缓存: {h.CACHE}")
    cache = json.load(open(h.CACHE, encoding="utf-8"))
    data = {}
    for c in h.SHARES:
        cnt = collections.Counter(b["dt"][:10] for b in cache[f"m5_{c}"])
        full = sorted(d for d, n in cnt.items() if n >= 48)[-days:]
        data[c] = {"m5": [b for b in cache[f"m5_{c}"] if b["dt"][:10] in full],
                   "days": full}
    return data, cache


def patch(cache, data):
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


CHIP = {"pct": h.config.V3_CHIP_PCT, "days": h.config.V3_CHIP_DAYS,
        "float_mult": h.config.V3_CHIP_FLOAT_MULT, "stall_n": h.config.V3_STALL_N,
        "stall_dev": h.config.V3_STALL_DEV, "support_dev": h.config.V3_SUPPORT_DEV,
        "edge": h.config.V3_CHIP_EDGE, "inside_block": h.config.V3_INSIDE_BLOCK}
SPIKE = {"pct": h.config.V3_SPIKE_PCT, "dev": 3.0, "min_pct": 2.5, "bars": 4,
         "back": h.config.V3_SPIKE_BACK}
ML = {"block_buy": "all", "block_sell": True}
BASE = {"lot_mult": 2.0, "base_keep": 1.0 / 3, "profit_free": True}


def run(data, days, rules=None, ml=ML, spike=SPIKE, chip=CHIP):
    with contextlib.redirect_stdout(io.StringIO()):
        res, det, _ = bt.run_backtest(
            list(h.SHARES), h.SHARES, data=data, run_old_too=False, chip_cfg=chip,
            ml_cfg=ml, lunch_en=True, spike_cfg=spike, rules=dict(rules or BASE))
    m = h.metrics(res["NEW"], det["NEW"], days)
    m["res"], m["det"] = res["NEW"], det["NEW"]
    return m


def by_stock(m):
    out = {}
    for _, _, nm, ts, _ in m["det"]:
        for p in bt.fifo_pairs(ts):
            a = out.setdefault(nm, [0, 0.0])
            a[0] += 1
            a[1] += p["pnl"]
    return out


def half(m, days):
    ps = m["res"]
    return (sum(p["pnl"] for d in days[:60] for p in ps.get(d, [])),
            sum(p["pnl"] for d in days[60:] for p in ps.get(d, [])))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()
    data, cache = load(a.days)
    patch(cache, data)
    days = sorted(set().union(*[set(v["days"]) for v in data.values()]))
    print(f"回测窗口: {days[0]} ~ {days[-1]} ({len(days)}个交易日)")
    R1 = {"oversold_block": 0.05}
    one = {"lot_mult": 1.0}
    tests = [
        ("基线·现行生产参数", {}),
        ("R1 超跌禁反T(-5%)", R1),
        ("单腿改回1倍量", one),
        ("R1+单腿1倍量", {**R1, **one}),
        ("关闭正T(只做反T)", {"no_pt": True}),
        ("R1+关闭正T", {**R1, "no_pt": True}),
        ("R1+单腿1倍+关闭正T", {**R1, **one, "no_pt": True}),
    ]
    out = {}
    for tag, r in tests:
        out[tag] = run(data, days, r)
    sw = [("关闭SVM方向指导", dict(ml=None)),
          ("SVM只保留·预测涨禁反T", dict(ml={"block_buy": None, "block_sell": True})),
          ("SVM只保留·预测跌禁买入", dict(ml={"block_buy": "all", "block_sell": False})),
          ("关闭急拉高抛", dict(spike=None)),
          ("关闭筹码滞涨", dict(chip=None)),
          ("取消平开弃做", dict(chip={**CHIP, "stall_dev": CHIP["stall_dev"]},
                                spike=SPIKE, rules={**BASE, "flat_mode": "off"}))]
    for tag, kw in sw:
        out[tag] = run(data, days, **kw)
    for tag, m in out.items():
        print(h.line(tag, m), "| 前半%+.0f 后半%+.0f" % half(m, days), flush=True)
    b, c = out["基线·现行生产参数"], out["R1+单腿1倍+关闭正T"]
    for nm, m in (("基线", b), ("R1+单腿1倍+关闭正T", c)):
        print(f"  {nm} 按个股:",
              {k: f"{v[0]}笔{v[1]:+,.0f}" for k, v in sorted(by_stock(m).items())})
    # ── 第二轮: 以"关闭SVM"为新基线, 检验其余开关在其之上是否仍成立 ──
    print("── 第二轮: 基线=关闭SVM方向指导 ──")
    nml = dict(ml=None)
    t2 = [("新基线·关闭SVM", nml),
          ("  +R1超跌禁反T", {**nml, "rules": {**BASE, "oversold_block": 0.05}}),
          ("  +关闭正T", {**nml, "rules": {**BASE, "no_pt": True}}),
          ("  +关闭急拉高抛", {**nml, "spike": None}),
          ("  +取消平开弃做", {**nml, "rules": {**BASE, "flat_mode": "off"}}),
          ("  +单腿改回1倍量", {**nml, "rules": {**BASE, "lot_mult": 1.0}}),
          ("  +关闭筹码滞涨", {**nml, "chip": None}),
          ("  +R1+关闭正T", {**nml, "rules": {**BASE, "oversold_block": 0.05,
                                          "no_pt": True}}),
          ("  +R1+关闭正T+关闭急拉", {**nml, "spike": None,
                                 "rules": {**BASE, "oversold_block": 0.05,
                                           "no_pt": True}}),
          ("  +R1+关闭正T+取消平开弃做", {**nml,
                                   "rules": {**BASE, "oversold_block": 0.05,
                                             "no_pt": True, "flat_mode": "off"}})]
    for tag, kw in t2:
        kw = dict(kw)
        r = kw.pop("rules", None)
        m = run(data, days, r, **kw)
        print(h.line(tag, m), "| 前半%+.0f 后半%+.0f" % half(m, days), flush=True)


if __name__ == "__main__":
    main()
