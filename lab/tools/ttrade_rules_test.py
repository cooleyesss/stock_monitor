# -*- coding: utf-8 -*-
"""T侧v3改进规则隔离回测(2026-12-08): 半年窗口(近120交易日), 现行v3为基线, 规则逐条单独开启对比
用法: python lab/tools/ttrade_rules_test.py [--days 120] [--refresh]
数据: baostock 5分钟K + 日线(前复权), 缓存 D:\\trae_projects\\_bt_tmp\\ttrade_rules_m5.json
只读: 不读写实盘状态/成交流水(tstate不导入); 规则开关见 bt_ttrade.run_new 的 rules 说明
基线 = bt_ttrade对现行v3的镜像(筹码滞涨+午盘重预测+急拉高抛+SVM方向闸门)
注意: SVM用bt_ttrade的周频重训模型(生产为日频重训+新闻特征, 口径近似)"""
import argparse
import contextlib
import datetime
import io
import json
import os
import sys

sys.path.insert(0, r"d:\trae_projects\stock_monitor")
import baostock as bs

from common import quotes
from ttrade import bt_ttrade as bt
from ttrade import config_ttrade as config

CACHE = r"D:\trae_projects\_bt_tmp\ttrade_rules_m5.json"
SHARES = {"603169": 10000, "600557": 3600, "300207": 500, "600480": 5700,
          "300455": 3100, "600879": 1600, "002009": 500}   # 2026-12-08持仓快照


def _bs_code(c):
    return ("sh." if c[0] in "56" else "sz.") + c


def bs_bars(bc, freq, start, end):
    """baostock K线 -> bt统一格式{dt,open,close,high,low,vol,amount}"""
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock登录失败: {lg.error_msg}")
    try:
        rs = bs.query_history_k_data_plus(
            bc, f"{'date' if freq == 'd' else 'time'},open,high,low,close,volume,amount",
            start_date=start, end_date=end, frequency=freq, adjustflag="3")
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        if not rows:
            raise RuntimeError(f"baostock K线为空 {bc} {rs.error_code} {rs.error_msg}")
        out = []
        for r in rows:
            try:
                ts, o, h, l, c, v, a = (r[0], float(r[1]), float(r[2]), float(r[3]),
                                        float(r[4]), float(r[5]), float(r[6] or 0))
            except (IndexError, ValueError):
                continue
            dt = ts if freq == "d" else f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}"
            out.append({"dt": dt, "open": o, "close": c, "high": h, "low": l,
                        "vol": v, "amount": a})
        return out
    finally:
        bs.logout()


def load_data(days, refresh=False):
    cache = {} if refresh or not os.path.exists(CACHE) else json.load(
        open(CACHE, encoding="utf-8"))
    end = datetime.date.today().isoformat()
    for c in list(SHARES) + ["999999"]:
        m5k, dk = f"m5_{c}", f"d_{c}"
        if cache.get(m5k) and cache.get(dk) and not refresh:
            continue
        bc = "sh.000001" if c == "999999" else _bs_code(c)
        cache[m5k] = bs_bars(bc, "5", "2026-05-15", end) if c != "999999" else []
        cache[dk] = bs_bars(bc, "d", "2024-06-01", end)
        json.dump(cache, open(CACHE, "w", encoding="utf-8"))
        print(f"[数据] {c}: 5分钟{len(cache[m5k])}根 日线{len(cache[dk])}根", flush=True)
    data = {}
    for c in SHARES:
        cnt = {}
        for b in cache[f"m5_{c}"]:
            cnt[b["dt"][:10]] = cnt.get(b["dt"][:10], 0) + 1
        full = sorted(d for d, n in cnt.items() if n >= 48)[-days:]
        data[c] = {"m5": [b for b in cache[f"m5_{c}"] if b["dt"][:10] in full],
                   "days": full}
    return data, cache


def metrics(res, detail, days):
    m = bt.metrics(res, detail, days)
    ps = [p for d in days for p in res.get(d, [])]
    m["max_loss"] = min((p["pnl"] for p in ps), default=0.0)
    m["n_sell"] = sum(1 for _, _, _, ts, _ in detail
                      for t in ts if t["tag"] == "新反T卖")
    m["n_upstop"] = sum(1 for _, _, _, ts, _ in detail
                        for t in ts if t["tag"] == "新上行止损")
    return m


def line(tag, m):
    return (f"{tag:<22}配对{m['n']:4d} 胜率{m['win_rate']:3.0f}% 净{m['pnl']:+10,.2f} "
            f"单笔最大亏{m['max_loss']:+9,.2f} 反T卖{m['n_sell']:3d} "
            f"腿{m['n_leg']:4d} 夏普{m['sharpe']:.3f}")


def run(data, days, rules):
    chip = {"pct": config.V3_CHIP_PCT, "days": config.V3_CHIP_DAYS,
            "float_mult": config.V3_CHIP_FLOAT_MULT, "stall_n": config.V3_STALL_N,
            "stall_dev": config.V3_STALL_DEV, "support_dev": config.V3_SUPPORT_DEV,
            "edge": config.V3_CHIP_EDGE, "inside_block": config.V3_INSIDE_BLOCK}
    spike = {"pct": config.V3_SPIKE_PCT, "dev": 3.0, "min_pct": 2.5, "bars": 4,
             "back": config.V3_SPIKE_BACK}
    with contextlib.redirect_stdout(io.StringIO()):
        res, det, _ = bt.run_backtest(
            list(SHARES), SHARES, data=data, run_old_too=False, chip_cfg=chip,
            ml_cfg={"block_buy": "all", "block_sell": True}, lunch_en=True,
            spike_cfg=spike, rules=rules)
    return metrics(res["NEW"], det["NEW"], days)


def ml_hit(cache, data):
    """规则⑤: SVM方向逐日命中率(周频重训, 特征截至昨日; 判对=5日后涨跌与预测一致 / 次日涨跌一致)"""
    stat = {0: [0, 0, 0], 1: [0, 0, 0]}          # 预测 -> [样本, 对5日, 对次日]
    for c in SHARES:
        cl = {b["dt"]: b["close"] for b in cache[f"d_{c}"]}
        ds = [b["dt"] for b in cache[f"d_{c}"]]
        for d in data[c]["days"]:
            p = bt.ml_pred(c, d)
            if p is None or d not in cl:
                continue
            i = ds.index(d)
            if i + 5 >= len(ds):
                continue
            s = stat[p]
            s[0] += 1
            s[1] += cl[ds[i + 5]] > cl[d]
            s[2] += cl[ds[i + 1]] > cl[d]
    for p, (n, h5, h1) in stat.items():
        if n:
            print(f"  预测{'涨' if p else '跌'}: {n}个股票日 | 5日方向命中{h5 / n * 100:.0f}% "
                  f"| 次日方向命中{h1 / n * 100:.0f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    data, cache = load_data(args.days, args.refresh)
    days = sorted(set().union(*[set(v["days"]) for v in data.values()]))
    print(f"回测窗口: {days[0]} ~ {days[-1]} ({len(days)}个交易日)")

    # 日线/5分钟K全部走缓存(绕开东财故障): 仅本脚本进程内替换
    orig = quotes.fetch_kline_bars

    def fake(code, klt=None, lmt=None):
        key = "999999" if code == config.REGIME_INDEX_ALIAS else str(code)
        if str(klt) == "101" and f"d_{key}" in cache:
            return cache[f"d_{key}"]
        if str(klt) == "5" and key in data:
            return data[key]["m5"]
        return orig(code, klt, lmt)
    bt.quotes.fetch_kline_bars = fake
    bt._ML["daily"] = {c: {"bars": cache[f"d_{c}"]} for c in SHARES}

    base = run(data, days, None)
    base_eq = run(data, days, {})
    assert (base["n"], round(base["pnl"], 2)) == (base_eq["n"], round(base_eq["pnl"], 2)), \
        "开关全关与基线不一致!"
    print(line("基线(现行v3镜像)", base))
    tests = [("①上行止损k=1.0", {"up_stop": 1.0}),
             ("①上行止损k=0.5", {"up_stop": 0.5}),
             ("①上行止损k=1.5", {"up_stop": 1.5}),
             ("②强势股禁反T", {"strong_block": True}),
             ("③取消平开弃做", {"flat_mode": "off"}),
             ("③平开日只做反T", {"flat_mode": "pt_only"}),
             ("④急拉近涨停不卖", {"no_limit_sell": True}),
             ("④急拉分批卖", {"spike_half": True})]
    rows = []
    for tag, r in tests:
        m = run(data, days, r)
        rows.append((tag, m))
        print(line(tag, m), flush=True)
    print("── 组合 ──")
    for tag, r in [("①+③只反T", {"up_stop": 1.0, "flat_mode": "pt_only"}),
                   ("①+②+③只反T", {"up_stop": 1.0, "strong_block": True,
                                  "flat_mode": "pt_only"})]:
        print(line(tag, run(data, days, r)), flush=True)
    print("── 规则⑤ SVM方向逐日命中率 ──")
    ml_hit(cache, data)


if __name__ == "__main__":
    main()
