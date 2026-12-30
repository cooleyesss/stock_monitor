# -*- coding: utf-8 -*-
"""做T档位更新方式对比(2026-12-28): 开盘定一次(定点) vs 按现价实时重算(实盘LV_LIVE_EN口径)
用法: python lab/tools/ttrade_liveplan_test.py
口径: 现行生产参数(SVM关闭+平开弃做关闭+2倍单腿+1/3底仓); 120日5分钟K 与 8日1分钟K 各跑一遍
实时口径: 每根bar后, 现价相对上次基准变动>=防抖阈值才重算(镜像 runner.apply_live_levels)
只读: 不读写实盘状态与成交流水
"""
import sys

sys.path.insert(0, r"d:\trae_projects\stock_monitor")

from ttrade import bt_ttrade as bt  # noqa: E402
from lab.tools import ttrade_rules_test as h  # noqa: E402
from lab.tools import ttrade_audit_test as audit  # noqa: E402
from lab.tools import ttrade_m1_test as m1  # noqa: E402

PROD = {**audit.BASE, "flat_mode": "off"}       # 现行生产参数(SVM关闭由 ml=None 体现)


def live_fn(base, zone, use_levels=True, deb=None):
    """按现价实时重算; 刚重算的那根bar不触发"高抛区"卖出(镜像实盘: 重算用的就是当前价,
    同一轮现价不可能已经高于新算出的高抛下沿), 其余触发(VWAP乖离/滞涨/急拉)不受影响"""
    st = {"a": None, "p": None}
    deb = h.config.LV_LIVE_DEBOUNCE if deb is None else deb

    def f(px):
        if st["p"] and abs(px / st["a"] - 1) < deb:
            return st["p"]
        if use_levels:
            p = bt.plan_levels(base, px, zone)
        else:
            a = bt.plan_prices(base, px)
            p = {"lo2": a["lo2"], "hi1": a["hi1"], "stop": a["stop"], "sprd": a["sprd"]}
        if not p:
            return st["p"]
        st["a"], st["p"] = px, dict(p)
        return {**st["p"], "_reanchor": True}   # 仅本根bar: 屏蔽高抛区触发(不写回缓存)
    return f


def main():
    # ── 120日 5分钟K ──
    data5, cache = audit.load(120)
    audit.patch(cache, data5)
    days5 = sorted(set().union(*[set(v["days"]) for v in data5.values()]))
    print(f"5分钟K窗口: {days5[0]} ~ {days5[-1]} ({len(days5)}个交易日)")
    # ── 8日 1分钟K ──
    c1 = m1.fetch_m1()
    d1, _, days1 = m1.split(c1)
    daily = m1.daily_bars()
    orig = h.quotes.fetch_kline_bars

    def fake(code, klt=None, lmt=None):
        key = h.config.REGIME_INDEX_ALIAS if code == h.config.REGIME_INDEX_ALIAS else str(code)
        return daily[key] if str(klt) == "101" and key in daily else orig(code, klt, lmt)
    LV = {"chip": False}                 # 非空=启用价位驱动区间(不带筹码密集区)
    tests = [("定点·ATR公式", None, None),
             ("定点·价位驱动", LV, None),
             ("实时·ATR公式·防抖0.5%", None, dict(use_levels=False)),
             ("实时·价位驱动·防抖0.5%(现行)", LV, dict()),
             ("实时·价位驱动·防抖0.2%", LV, dict(deb=0.002)),
             ("实时·价位驱动·防抖2%", LV, dict(deb=0.02))]
    for title, data, days, bar in (("── 120日 5分钟K ──", data5, days5, 0),
                                   ("── 8日 1分钟K ──", d1, days1, 1)):
        print(title, flush=True)
        if bar == 1:
            bt.quotes.fetch_kline_bars = fake
        else:
            audit.patch(cache, data5)
        for tag, lc, lv in tests:
            r = dict(PROD)
            if lv is not None:
                _kw = lv
                r["live_plan_fn"] = (lambda base, zone, _kw=_kw:
                                     live_fn(base, zone, **_kw))
            if bar:
                r["bar_min"] = 1
            with audit.contextlib.redirect_stdout(audit.io.StringIO()):
                res, det, _ = bt.run_backtest(list(h.SHARES), h.SHARES, data=data,
                                             run_old_too=False, chip_cfg=audit.CHIP,
                                             ml_cfg=None, lunch_en=True,
                                             spike_cfg=audit.SPIKE, rules=r,
                                             levels_cfg=lc)
            m = h.metrics(res["NEW"], det["NEW"], days)
            m["res"] = res["NEW"]
            m["det"] = det["NEW"]
            print("  " + h.line(tag, m), flush=True)
            print("      按个股:",
                  {k: f"{v[0]}笔{v[1]:+,.0f}"
                   for k, v in sorted(audit.by_stock(m).items())}, flush=True)


if __name__ == "__main__":
    main()
