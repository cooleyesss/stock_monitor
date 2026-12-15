# -*- coding: utf-8 -*-
"""时间成本退出(time stop)参数回测
口径: 当前量化账户标的池 / 180日窗口 / 每只独立子账户 / run_ps_stock 无未来函数
基线: 现行v2.5阶梯止损 + 阶梯移动止盈(不带时间退出)
对比: 在基线上叠加 time_stop_d / time_stop_gain(持有D日仍未出现G涨幅 -> 离场)
用法: python lab/tools/time_stop_bt.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from backtest.daily import run_ps_stock                      # noqa: E402
from backtest.quant_bt import build_uni, load_pool            # noqa: E402

BASE = {"trail_tiers": [(0.30, 0.15), (0.15, 0.10), (0.0, 0.06)],
        "stop_tiers": [(0.50, 1.10), (0.25, 1.03), (0.0, 0.88)]}

GRID = [
    ("基线(无时间退出)", {}),
    ("20日/5%", {"time_stop_d": 20, "time_stop_gain": 0.05}),
    ("15日/5%", {"time_stop_d": 15, "time_stop_gain": 0.05}),
    ("20日/3%", {"time_stop_d": 20, "time_stop_gain": 0.03}),
    ("20日/8%", {"time_stop_d": 20, "time_stop_gain": 0.08}),
    ("15日/10%", {"time_stop_d": 15, "time_stop_gain": 0.10}),
    ("25日/5%", {"time_stop_d": 25, "time_stop_gain": 0.05}),
    ("30日/5%", {"time_stop_d": 30, "time_stop_gain": 0.05}),
]

# 第二轮: 放宽/关闭均线退出, 检验时间成本能否独立补位(减少"割在回调"的均线误杀)
GRID2 = [
    ("MA10(基线)", {"ma_n": 10}),
    ("MA20", {"ma_n": 20}),
    ("MA20+时间20/5", {"ma_n": 20, "time_stop_d": 20, "time_stop_gain": 0.05}),
    ("MA20+时间15/5", {"ma_n": 20, "time_stop_d": 15, "time_stop_gain": 0.05}),
    ("无均线", {"ma_exit": False}),
    ("无均线+时间20/5", {"ma_exit": False, "time_stop_d": 20, "time_stop_gain": 0.05}),
    ("无均线+时间15/5", {"ma_exit": False, "time_stop_d": 15, "time_stop_gain": 0.05}),
    ("无均线+时间30/5", {"ma_exit": False, "time_stop_d": 30, "time_stop_gain": 0.05}),
]


def _run(uni, codes, pool, grid, title):
    print(f"\n=== {title} ===")
    rows = []
    for label, extra in grid:
        dyn = dict(BASE)
        dyn.update(extra)
        per, hit = {}, 0
        for c in codes:
            r = run_ps_stock(uni, c, 100000.0, dyn=dyn)
            per[c] = r
            hit += sum(1 for o in r["ops"] if o.get("reason", "").startswith("时间成本"))
        n = len(per)
        ret = sum(v["return"] for v in per.values()) / n if n else 0.0
        mdd = sum(v["mdd"] for v in per.values()) / n if n else 0.0
        rows.append((label, ret, mdd, hit, per))

    base_ret = rows[0][1]
    print(f"{'组别':<20}{'等权收益':>10}{'Δ收益':>9}{'等权MDD':>10}"
          f"{'时间退出次数':>13}{'总交易':>8}")
    print("-" * 74)
    for label, ret, mdd, hit, per in rows:
        trades = sum(v["trades"] for v in per.values())
        print(f"{label:<20}{ret:>9.2%}{ret - base_ret:>+9.2%}{mdd:>10.2%}"
              f"{hit:>13}{trades:>8}")
    return rows


def main():
    pool = load_pool()
    uni, rng = build_uni(pool, lmt=500)
    codes = [p["code"] for p in pool if p["code"] in uni]
    print(f"样本 {len(codes)} 只 / 区间 {rng[0]} ~ {rng[1]}")

    rows = _run(uni, codes, pool, GRID, "第一轮: 现有均线体系下叠加时间成本")
    _run(uni, codes, pool, GRID2, "第二轮: 放宽/关闭均线退出, 检验时间成本独立价值")

    # 个股明细: 时间退出影响最大的标的(相对基线收益差)
    print("\n个股明细(收益: 基线 -> 20日/5%  /  15日/5%)")
    print("-" * 74)
    b, d20, d15 = rows[0][4], rows[1][4], rows[2][4]
    name = {p["code"]: p["name"] for p in pool}
    for c in sorted(codes, key=lambda x: d20[x]["return"] - b[x]["return"]):
        print(f"{name.get(c, c)}({c})  {b[c]['return']:>8.2%} -> "
              f"{d20[c]['return']:>8.2%} / {d15[c]['return']:>8.2%}")


if __name__ == "__main__":
    main()
