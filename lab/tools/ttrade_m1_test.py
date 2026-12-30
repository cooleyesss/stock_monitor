# -*- coding: utf-8 -*-
"""T侧 1分钟K线回测(2026-12-28): 新浪1分钟K(单次上限1970根≈7个完整交易日)
用法: python lab/tools/ttrade_m1_test.py
对照: 同一份1分钟数据 -> 原生1分钟跑一遍, 再聚合成5分钟跑一遍, 只差K线粒度
信号口径: 1分钟模式下滞涨/企稳/收阳按5分钟聚合(镜像生产ctx.bars5), VWAP与成交按1分钟
局限: baostock被拉黑/腾讯1分钟仅最近640根/东财深度接口断连, 深度1分钟历史暂不可得
只读: 不读写实盘状态与成交流水
"""
import collections
import contextlib
import io
import json
import os
import sys
import time

import requests

sys.path.insert(0, r"d:\trae_projects\stock_monitor")

from ttrade import bt_ttrade as bt  # noqa: E402
from lab.tools import ttrade_rules_test as h  # noqa: E402
from lab.tools import ttrade_audit_test as audit  # noqa: E402

M1_CACHE = r"D:\trae_projects\_bt_tmp\ttrade_m1_sina.json"
K180 = r"d:\trae_projects\stock_monitor\data\cache\kline180"


def _sym(c):
    return ("sh" if c[0] in "56" else "sz") + c


def fetch_m1(force=False):
    cache = {} if force or not os.path.exists(M1_CACHE) else json.load(
        open(M1_CACHE, encoding="utf-8"))
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}
    for c in h.SHARES:
        if cache.get(c):
            continue
        u = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
             f"?symbol={_sym(c)}&scale=1&ma=no&datalen=1970")
        raw = requests.get(u, headers=hdr, timeout=15).json()
        cache[c] = [{"dt": x["day"], "open": float(x["open"]), "high": float(x["high"]),
                     "low": float(x["low"]), "close": float(x["close"]),
                     "vol": float(x.get("volume") or 0), "amount": 0.0} for x in raw]
        print(f"[1分钟] {c}: {len(cache[c])}根 {cache[c][0]['dt']} ~ {cache[c][-1]['dt']}",
              flush=True)
        time.sleep(0.6)
    json.dump(cache, open(M1_CACHE, "w", encoding="utf-8"))
    return cache


def split(cache):
    """-> (1分钟data, 5分钟data, 完整交易日列表); 只保留完整交易日(当日每5分钟一根满48根)"""
    d1, d5, days_all = {}, {}, set()
    for c, bars in cache.items():
        byday = collections.OrderedDict()
        for b in bars:
            b["amount"] = b["vol"] * (b["open"] + b["close"] + b["high"] + b["low"]) / 4
            byday.setdefault(b["dt"][:10], []).append(b)
        full = sorted(d for d, v in byday.items() if len(v) >= 230)   # 新浪每日238根
        d1[c] = {"m5": [b for d in full for b in byday[d]], "days": full}
        agg = []
        for d in full:
            v = byday[d]
            for i in range(0, len(v) - len(v) % 5, 5):
                g = v[i:i + 5]
                agg.append({"dt": g[0]["dt"], "open": g[0]["open"], "close": g[-1]["close"],
                            "high": max(x["high"] for x in g),
                            "low": min(x["low"] for x in g),
                            "vol": sum(x["vol"] for x in g),
                            "amount": sum(x["amount"] for x in g)})
        d5[c] = {"m5": agg, "days": full}
        days_all |= set(full)
    return d1, d5, sorted(days_all)


def daily_bars():
    """日线用 kline180 本地缓存(覆盖到最新交易日); 字段统一为 vol"""
    out = {}
    for c in list(h.SHARES) + [h.config.REGIME_INDEX_ALIAS]:
        p = os.path.join(K180, f"101_{c}.json")
        if not os.path.exists(p):
            continue
        bars = json.load(open(p, encoding="utf-8")).get("bars") or []
        out[c] = [{"dt": b["dt"], "open": float(b["open"]), "close": float(b["close"]),
                   "high": float(b["high"]), "low": float(b["low"]),
                   "vol": float(b.get("vol") or b.get("volume") or 0),
                   "amount": float(b.get("amount") or 0)} for b in bars if b.get("dt")]
    return out


def main():
    cache = fetch_m1()
    d1, d5, days = split(cache)
    daily = daily_bars()
    print(f"回测窗口: {days[0]} ~ {days[-1]} ({len(days)}个交易日), 每日1分钟K线"
          f"{len(d1[list(d1)[0]]['m5']) // max(1, len(days))}根")
    orig = h.quotes.fetch_kline_bars

    def fake(code, klt=None, lmt=None):
        key = h.config.REGIME_INDEX_ALIAS if code == h.config.REGIME_INDEX_ALIAS else str(code)
        if str(klt) == "101" and key in daily:
            return daily[key]
        return orig(code, klt, lmt)
    bt.quotes.fetch_kline_bars = fake
    bt._ML["daily"] = {c: {"bars": daily[c]} for c in h.SHARES if c in daily}

    def go(data, bar_min, **kw):
        rules = dict(kw.pop("rules", audit.BASE))
        if bar_min == 1:
            rules["bar_min"] = 1
        return audit.run(data, days, rules=rules, **kw)

    nml = dict(ml=None)
    tests = [("基线·现行生产参数", {}),
             ("关闭SVM方向指导", nml),
             ("关闭SVM+关闭正T", {**nml, "rules": {**audit.BASE, "no_pt": True}}),
             ("关闭SVM+关闭急拉高抛", {**nml, "spike": None}),
             ("关闭SVM+取消平开弃做", {**nml, "rules": {**audit.BASE, "flat_mode": "off"}}),
             ("超跌禁反T(-5%)", {"rules": {**audit.BASE, "oversold_block": 0.05}})]
    for tag, kw in tests:
        m5 = go(d5, 5, **{k: (dict(v) if isinstance(v, dict) else v) for k, v in kw.items()})
        m1 = go(d1, 1, **{k: (dict(v) if isinstance(v, dict) else v) for k, v in kw.items()})
        print("  %-18s | 5分钟: %s | 1分钟: %s" % (tag, h.line("", m5), h.line("", m1)),
              flush=True)


if __name__ == "__main__":
    main()
