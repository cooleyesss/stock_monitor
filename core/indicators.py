# -*- coding: utf-8 -*-
"""策略指标库: MA/布林/RSI(Wilder)/ATR/高低点 + build_ind统一打包
回测(backtest.daily)与实盘信号(core.adaptive)共用同一实现, 保证零漂移
bars格式: list[dict] 含 close/high/low/vol 键(与东财K线输出一致)
"""
import math


# ================= 分时(分钟bar)通用指标 =================
# 2026-12-02自ttrade/vote.py上移为公共实现(vote内保留同名别名, 调用方不变)
def bars_of_day(bars, day):
    """取某交易日的分钟bar切片"""
    return [b for b in (bars or []) if b["dt"][:10] == day]


def vwap(bars_today):
    """当日VWAP与偏离σ: vwap=累计额/(累计量*100); σ=各bar典型价与vwap差的标准差
    返回(vwap, sigma); 无量/数据不足返回(None, None)"""
    if not bars_today:
        return None, None
    cv = sum(b["vol"] for b in bars_today)
    ca = sum(b["amount"] for b in bars_today)
    if cv <= 0 or ca <= 0:
        return None, None
    v = ca / (cv * 100.0)
    devs = [(b["high"] + b["low"] + b["close"]) / 3.0 - v for b in bars_today]
    mean = sum(devs) / len(devs)
    sigma = math.sqrt(sum((d - mean) ** 2 for d in devs) / len(devs))
    return v, sigma


def rsi_last(closes, period=6):
    """分钟RSI(Wilder平滑, 与quotes._rsi_series同算法), 返回最新值或None"""
    if len(closes) < period + 2:
        return None
    k = 1.0 / period
    ag = al = None
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0.0), max(-d, 0.0)
        ag = g if ag is None else g * k + ag * (1 - k)
        al = l if al is None else l * k + al * (1 - k)
    return 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)


def boll(closes, period, n):
    """布林带(分钟收盘): 返回(mid, upper, lower, bw)或None(数据不足)"""
    if len(closes) < period:
        return None
    seg = closes[-period:]
    mid = sum(seg) / period
    sd = math.sqrt(sum((c - mid) ** 2 for c in seg) / period)
    upper, lower = mid + n * sd, mid - n * sd
    bw = (upper - lower) / mid if mid > 0 else 0.0
    return mid, upper, lower, bw


def day_high_low(bars_today):
    """日内最高/最低"""
    if not bars_today:
        return None, None
    return (max(b["high"] for b in bars_today),
            min(b["low"] for b in bars_today))


def ema_last(values, n):
    """EMA最新值; 数据不足返回None"""
    if len(values) < n:
        return None
    e, k = None, 2.0 / (n + 1)
    for v in values:
        e = v if e is None else v * k + e * (1 - k)
    return e


def ema_series(values, n):
    """EMA完整序列(与quotes._ema_series同算法)"""
    out, e, k = [], None, 2.0 / (n + 1)
    for v in values:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def agg_bars(bars, k):
    """把连续k根1分钟bar合成一根(k<=1原样返回): 开=首根开/高=最高/低=最低/收=末根收/量额累加
    用于MACD降噪(MACD1M_AGG>1): 1分钟级金叉死叉抖动过频, 聚合后方向确认更稳"""
    if not bars or k <= 1:
        return bars
    out = []
    for i in range(0, len(bars), k):
        seg = bars[i:i + k]
        if not seg:
            continue
        out.append({"dt": seg[-1]["dt"], "open": seg[0]["open"],
                    "close": seg[-1]["close"],
                    "high": max(b["high"] for b in seg),
                    "low": min(b["low"] for b in seg),
                    "vol": sum(b.get("vol", 0.0) for b in seg),
                    "amount": sum(b.get("amount", 0.0) for b in seg)})
    return out


def macd_1m(bars_today, agg, fast, slow, signal):
    """分钟(或agg分钟聚合)MACD: 返回{dif,dea,hist,pdif,pdea,phist}或None
    bar不足(需 slow+signal+2 根)返回None -> 调用方弃权"""
    if not bars_today:
        return None
    bars = agg_bars(bars_today, agg)
    closes = [b["close"] for b in bars]
    if len(closes) < slow + signal + 2:
        return None
    dif = [f - s for f, s in zip(ema_series(closes, fast), ema_series(closes, slow))]
    dea = ema_series(dif, signal)
    hist = [d - s for d, s in zip(dif, dea)]
    return {"dif": dif[-1], "dea": dea[-1], "hist": hist[-1],
            "pdif": dif[-2], "pdea": dea[-2], "phist": hist[-2]}


def sma(vals, n):
    out, s = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def calc_boll(closes, n=20, k=2.0):
    mid, up, lo = [None] * len(closes), [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        seg = closes[i - n + 1:i + 1]
        m = sum(seg) / n
        sd = math.sqrt(sum((c - m) ** 2 for c in seg) / n)
        mid[i], up[i], lo[i] = m, m + k * sd, m - k * sd
    return mid, up, lo


def calc_rsi(closes, n=14):
    out = [None] * len(closes)
    if len(closes) < n + 1:
        return out
    k = 1.0 / n
    ag = al = None
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l = max(d, 0.0), max(-d, 0.0)
        ag = g if ag is None else g * k + ag * (1 - k)
        al = l if al is None else l * k + al * (1 - k)
        if i >= n:
            out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def calc_atr(bars, n=14):
    out = [None] * len(bars)
    trs, k, atr = [], 1.0 / n, None
    for i, b in enumerate(bars):
        pc = bars[i - 1]["close"] if i > 0 else b["close"]
        tr = max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc))
        trs.append(tr)
        if i == n:
            atr = sum(trs[1:n + 1]) / n
        elif i > n:
            atr = tr * k + atr * (1 - k)
        out[i] = atr
    return out


def hi_lo(closes, n):
    hi, lo = [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        seg = closes[i - n + 1:i + 1]
        hi[i], lo[i] = max(seg), min(seg)
    return hi, lo


def build_ind(bars):
    """打包全部指标: 下标与bars对齐, 前n-1根为None(未就绪)"""
    closes = [b["close"] for b in bars]
    vols = [b["vol"] for b in bars]
    mid, up, lo = calc_boll(closes, 20, 2.0)
    h20, l20 = hi_lo(closes, 20)
    vma5 = sma(vols, 5)
    vr = [None] * len(bars)
    for i in range(6, len(bars)):
        if vma5[i - 1]:
            vr[i] = vols[i - 1] / vma5[i - 1]
    return {"close": closes, "ma5": sma(closes, 5), "ma10": sma(closes, 10),
            "ma20": sma(closes, 20), "ma30": sma(closes, 30), "ma60": sma(closes, 60),
            "mid": mid, "up": up, "lo": lo,
            "rsi": calc_rsi(closes, 14), "atr": calc_atr(bars, 14),
            "h20": h20, "l20": l20, "vr": vr, "vol": vols}
