# -*- coding: utf-8 -*-
"""大盘研判视图层(公共决策核, 2026-12-09)
=====================================================================
在 common.mkt_data 已构建的市场序列基础上, 做「多策略短期方向研判 + 当前形势结论」,
quant/ttrade 日报与看板共用同一份落盘结果(data/common/mkt_view.json)。

设计原则(对应经验教训):
  1) 波段/状态口径必须冻结为可计算规则: 本文件只引用已定义规则(index_phase/regime5)
     与基于截至当日收盘的指标, 不用单日涨跌替代波段;
  2) 不编造事件归因: 主线/承接只读取已落盘文件, 缺失则标注"暂不可用";
  3) 不参与自动交易决策: 输出纯研判信息, 不调用 quant/ttrade 交易插件落账;
  4) SVM/概率模型放在批3, 本文件的"策略会诊"为其提供特征与可读证据。

输出结构:
  asof / updated
  index_metrics: 上证指数当前关键读数
  strategies: 各策略对1/3/5日的方向会诊
  consensus: 各周期综合方向/强度/置信度
  situation: 当前形势一句话 + 三情景 + 关键价位带 + 失效条件
  notes: 数据完整性提示
"""
import datetime
import json
import math
import os

import config_common as config
from common import mkt_breadth, mkt_data, market

DIR = os.path.join(config.DATA_DIR, "common")
VIEW_FILE = os.path.join(DIR, "mkt_view.json")
HORIZONS = (1, 3, 5)
BULL_TH = 0.20
BEAR_TH = -0.20
CONF_HIGH = 0.50
CONF_MID = 0.30
WARMUP = 70                     # 指标预热最少根数
PRICE_LOOKBACK = 20


# ================= 通用读写 =================
def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _dump(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[大盘研判] 缓存写入失败 {os.path.basename(path)}: {e}")


# ================= 指标计算(只用到i为止, 无未来函数) =================
def _sma(vals, i, w):
    if i + 1 < w:
        return None
    return sum(vals[i - w + 1:i + 1]) / w


def _slope(vals, i, w):
    if i + 1 < w or w < 2:
        return None
    a, b = vals[i - w + 1], vals[i]
    if a <= 0:
        return None
    return b / a - 1


def _ret(vals, i, w):
    if i < w or vals[i - w] <= 0:
        return None
    return vals[i] / vals[i - w] - 1


def _rsi(closes, i, w=14):
    if i < w:
        return None
    gains, losses = 0.0, 0.0
    for k in range(i - w + 1, i + 1):
        d = closes[k] - closes[k - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    tot = gains + losses
    return 50.0 if tot == 0 else 100 * gains / tot


def _ema(vals, span):
    if not vals:
        return []
    a = 2.0 / (span + 1.0)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out


def _macd(closes, i):
    if i < 35:
        return None, None, None
    e12 = _ema(closes[:i + 1], 12)
    e26 = _ema(closes[:i + 1], 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = _ema(dif, 9)
    return dif[-1], dea[-1], 2 * (dif[-1] - dea[-1])


def _kdj(highs, lows, closes, i, n=9):
    if i < n - 1:
        return None, None, None
    hh = max(highs[i - n + 1:i + 1])
    ll = min(lows[i - n + 1:i + 1])
    rsv = 50.0 if hh == ll else 100 * (closes[i] - ll) / (hh - ll)
    k = d = 50.0
    # 从i-n+1逐步递推到i(纯历史), 避免未来信息
    ks, ds = [50.0], [50.0]
    for j in range(1, n):
        hi = max(highs[i - n + 1:i - n + 1 + j + 1])
        lo = min(lows[i - n + 1:i - n + 1 + j + 1])
        r = 50.0 if hi == lo else 100 * (closes[i - n + 1 + j] - lo) / (hi - lo)
        ks.append((2 / 3) * ks[-1] + (1 / 3) * r)
        ds.append((2 / 3) * ds[-1] + (1 / 3) * ks[-1])
    k, d = ks[-1], ds[-1]
    j = 3 * k - 2 * d
    return k, d, j


def _atr(highs, lows, closes, i, w=14):
    if i < w:
        return None
    trs = []
    for k in range(i - w + 1, i + 1):
        tr = max(highs[k] - lows[k],
                 abs(highs[k] - closes[k - 1]),
                 abs(lows[k] - closes[k - 1]))
        trs.append(tr)
    return sum(trs) / w


def _fmt_pct(v, nd=2):
    return f"{v * 100:+.{nd}f}%" if isinstance(v, (int, float)) else "-"


def _clip(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


# ================= 取某一日的统一指标快照 =================
def _asof_index(res, name="上证指数"):
    bars = (res.get("index") or {}).get(name) or []
    return [b for b in bars if str(b["dt"])[:10] <= res.get("asof", "9999-99-99")]


def index_metrics(res, i=None):
    """上证指数截至i的统一指标快照; i=None取最后一根"""
    bars = _asof_index(res)
    if not bars:
        return {}
    i = len(bars) - 1 if i is None else min(i, len(bars) - 1)
    if i < WARMUP:
        return {}
    closes = [float(b["close"]) for b in bars[:i + 1]]
    highs = [float(b["high"]) for b in bars[:i + 1]]
    lows = [float(b["low"]) for b in bars[:i + 1]]
    amts = [float(b.get("amount") or 0) for b in bars[:i + 1]]
    c = closes[i]
    ma5 = _sma(closes, i, 5)
    ma10 = _sma(closes, i, 10)
    ma20 = _sma(closes, i, 20)
    ma60 = _sma(closes, i, 60)
    dif, dea, hist = _macd(closes, i)
    k, d, j = _kdj(highs, lows, closes, i)
    flow_by = {str(r["dt"])[:10]: r for r in (res.get("flow") or [])}
    br_by = {r["dt"]: r for r in (res.get("breadth") or [])}
    dt = str(bars[i]["dt"])[:10]
    flow = flow_by.get(dt)
    br = br_by.get(dt)
    amt20 = _sma(amts, i, 20)
    r10 = _ret(closes, i, 10)
    r20 = _ret(closes, i, 20)
    return {
        "dt": dt, "close": c, "open": float(bars[i]["open"]),
        "high": float(bars[i]["high"]), "low": float(bars[i]["low"]),
        "amount": amts[i] / 1e8,
        "ret1": _ret(closes, i, 1), "ret5": _ret(closes, i, 5),
        "ret10": r10, "ret20": r20,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "ma20_slope5": _slope([_sma(closes, k, 20) or 0 for k in range(i + 1)],
                              i, 5) if i >= 24 else None,
        "ma60_slope5": _slope([_sma(closes, k, 60) or 0 for k in range(i + 1)],
                              i, 5) if i >= 64 else None,
        "bias20": c / ma20 - 1 if ma20 else None,
        "above_ma20": c > ma20 if ma20 else None,
        "above_ma60": c > ma60 if ma60 else None,
        "rsi14": _rsi(closes, i, 14),
        "macd_dif": dif, "macd_dea": dea, "macd_hist": hist,
        "kdj_k": k, "kdj_d": d, "kdj_j": j,
        "atr14": _atr(highs, lows, closes, i, 14),
        "nh20": c >= max(highs[-20:]), "nl20": c <= min(lows[-20:]),
        "amt_ratio": amts[i] / amt20 if amt20 else None,
        "flow": flow, "breadth": br,
        "truth": mkt_breadth.get(dt),
        "phase": market.index_phase(bars[:i + 1]),
        "regime5": market.regime_series(closes)[-1] if len(closes) >= 40 else None,
    }


# ================= 策略会诊: 每个策略返回1/3/5日方向 =================
def _vote(name, score1, score3, score5, reason, confidence="mid", metrics=None):
    def dirn(s):
        if s >= BULL_TH:
            return "bull"
        if s <= BEAR_TH:
            return "bear"
        return "neutral"
    scores = {1: score1, 3: score3, 5: score5}
    return {
        "name": name, "scores": {str(h): round(scores[h], 3) for h in HORIZONS},
        "directions": {str(h): dirn(scores[h]) for h in HORIZONS},
        "confidence": confidence, "reason": reason,
        "metrics": metrics or {},
    }


def _conf(complete, score):
    a = abs(score)
    if complete and a >= CONF_HIGH:
        return "high"
    if complete and a >= CONF_MID:
        return "mid"
    return "low"


def trend_vote(m):
    if not m:
        return _vote("趋势", 0, 0, 0, "指数数据不足", "low")
    ma20, ma60 = m.get("ma20"), m.get("ma60")
    s20, s60 = m.get("ma20_slope5"), m.get("ma60_slope5")
    complete = all(x is not None for x in (ma20, ma60, s20, s60))
    score = 0.0
    if ma20 and ma60:
        score += 0.30 if ma20 > ma60 else -0.30
        score += 0.20 if m.get("close") > ma20 else -0.20
    if s20 is not None:
        score += _clip(s20 * 12, -0.25, 0.25)
    if s60 is not None:
        score += _clip(s60 * 8, -0.15, 0.15)
    r5, r10 = m.get("ret5"), m.get("ret10")
    if r5 is not None and r10 is not None:
        score += _clip((r5 + r10) * 1.5, -0.15, 0.15)
    base = _clip(score)
    close_vs = "站上" if m.get("above_ma20") else "跌破"
    ma20_vs = "高于" if (ma20 and ma60 and ma20 > ma60) else "低于"
    reason = (f"收盘{m['close']:.0f}{close_vs}MA20({ma20:.0f}), "
              f"MA20{ma20_vs}MA60({ma60:.0f}), "
              f"MA20斜率{_fmt_pct(s20)}, MA60斜率{_fmt_pct(s60)}, 5日{_fmt_pct(r5)}")
    return _vote("趋势", base, base, _clip(base * 0.9), reason, _conf(complete, base),
                 {"ret5": r5, "ret10": r10, "bias20": m.get("bias20")})


def phase_vote(m):
    if not m or not m.get("phase"):
        return _vote("多日形态", 0, 0, 0, "形态数据不足", "low")
    ph = m["phase"]
    mapping = {"uptrend": (0.45, 0.55, 0.50), "downtrend": (-0.45, -0.55, -0.50),
               "rebound": (0.35, 0.25, 0.10), "range": (0.05, 0.0, -0.05)}
    s1, s3, s5 = mapping.get(ph, (0, 0, 0))
    reason = market.PHASE_CN.get(ph, ph)
    return _vote("多日形态", s1, s3, s5, reason, _conf(True, s3), {"phase": ph})


def regime_vote(m):
    if not m or not m.get("regime5"):
        return _vote("市场状态", 0, 0, 0, "五态数据不足", "low")
    st = m["regime5"]["state"]
    mapping = {"STRONG": (0.35, 0.55, 0.45), "RECOVERY": (0.45, 0.30, 0.20),
               "STABILIZE": (0.25, 0.10, -0.05), "WEAK": (-0.20, -0.35, -0.30),
               "OVERSOLD": (-0.35, -0.30, 0.10)}
    s1, s3, s5 = mapping.get(st, (0, 0, 0))
    reason = f"{market.R5_CN.get(st, st)}: {m['regime5'].get('reason', '')}"
    return _vote("市场状态", s1, s3, s5, reason, _conf(True, s3), {"state": st})


def momentum_vote(m):
    if not m:
        return _vote("动量与超买超卖", 0, 0, 0, "动量数据不足", "low")
    rsi, dif, dea, hist, j = [m.get(k) for k in
                              ("rsi14", "macd_dif", "macd_dea", "macd_hist", "kdj_j")]
    complete = all(x is not None for x in (rsi, dif, dea, hist, j))
    score = 0.0
    # 趋势分层: 站上MA20时超买可持续, 不机械反向
    above = bool(m.get("above_ma20"))
    if rsi is not None:
        if above:
            if 55 <= rsi <= 75:
                score += 0.25
            elif rsi > 80:
                score -= 0.10
            elif rsi < 45:
                score -= 0.10
        else:
            if rsi < 30:
                score += 0.15
            elif rsi > 65:
                score -= 0.20
            else:
                score -= 0.05
    if hist is not None:
        score += _clip(hist / 50, -0.25, 0.25)
    if j is not None:
        score += _clip((j - 50) / 120, -0.15, 0.15)
    base = _clip(score)
    reason = (f"RSI14={rsi:.1f}, MACD柱={hist:+.3f}, KDJ-J={j:.1f}, "
              f"{'MA20上方(超买可持续)' if above else 'MA20下方(超买需谨慎)'}")
    return _vote("动量与超买超卖", base, _clip(base * 1.1), _clip(base * 0.8),
                 reason, _conf(complete, base),
                 {"rsi14": rsi, "macd_hist": hist, "kdj_j": j})


def volume_capital_vote(m):
    if not m:
        return _vote("量价与资金", 0, 0, 0, "量价资金数据不足", "low")
    flow = m.get("flow") or {}
    amt = m.get("amount")
    amt_ratio = m.get("amt_ratio")
    main = flow.get("main")
    main_pct = flow.get("main_pct")
    complete = all(x is not None for x in (amt_ratio, main, main_pct))
    score = 0.0
    if main is not None:
        score += _clip(main / 3e10, -0.35, 0.35)
    if main_pct is not None:
        score += _clip(main_pct / 8, -0.20, 0.20)
    if amt_ratio is not None and m.get("ret1") is not None:
        if m["ret1"] > 0 and amt_ratio > 1:
            score += 0.10
        elif m["ret1"] < 0 and amt_ratio > 1.1:
            score -= 0.10
    base = _clip(score)
    reason = (f"主力净额{(main or 0) / 1e8:+.1f}亿, 主力净占比{main_pct or 0:+.2f}%, "
              f"成交额为20日均量{amt_ratio:.2f}倍")
    return _vote("量价与资金", base, _clip(base * 1.05), _clip(base * 0.7),
                 reason, _conf(complete, base),
                 {"main": main, "main_pct": main_pct, "amt_ratio": amt_ratio})


def breadth_vote(m):
    br = (m or {}).get("breadth") or {}
    tr = (m or {}).get("truth") or {}
    if not br and not tr:
        return _vote("市场宽度", 0, 0, 0, "宽度数据不可用", "low")
    # 上涨占比优先用 iFinD 全市场真值(沪+深), 缺失时退回本地样本
    up = None
    src = "本地样本"
    if isinstance(tr.get("up"), (int, float)) and isinstance(tr.get("down"), (int, float)):
        tot = tr["up"] + tr["down"] + (tr.get("flat") or 0)
        if tot > 0:
            up = tr["up"] / tot
            src = "全市场"
    if up is None:
        up = br.get("up_ratio", 0.5)
    ma = br.get("ma20_ratio", 0.5)
    nh, nl = br.get("nh20", 0), br.get("nl20", 0)
    n = br.get("n", 0)
    complete = n >= mkt_data.BREADTH_MIN_N
    score = 0.0
    score += _clip((up - 0.5) * 2.2, -0.35, 0.35)
    score += _clip((ma - 0.5) * 1.8, -0.30, 0.30)
    if n:
        score += _clip((nh - nl) / n * 4, -0.15, 0.15)
    base = _clip(score)
    reason = (f"上涨占比{up * 100:.1f}%({src}), MA20上方{ma * 100:.1f}%, "
              f"20日新高/新低{nh}/{nl}, 本地样本{n}只"
              + ("(样本偏窄)" if br.get("narrow") else ""))
    return _vote("市场宽度", base, _clip(base * 1.05), _clip(base * 0.85),
                 reason, _conf(complete, base), br)


def sentiment_vote(m):
    br = (m or {}).get("breadth") or {}
    tr = (m or {}).get("truth") or {}
    if not br and not tr:
        return _vote("短线情绪", 0, 0, 0, "情绪数据不可用", "low")
    # 涨停/跌停家数优先用 iFinD 真值(沪+深), 缺失时退回本地日K近似
    zt = tr.get("zt") if isinstance(tr.get("zt"), (int, float)) else br.get("zt", 0)
    dtc = (tr.get("dt_cnt") if isinstance(tr.get("dt_cnt"), (int, float))
           else br.get("dt_cnt", 0))
    src = "全市场" if isinstance(tr.get("zt"), (int, float)) else "本地近似"
    lb = br.get("lb_max", 0)
    up = br.get("up_ratio", 0.5)
    if isinstance(tr.get("up"), (int, float)) and isinstance(tr.get("down"), (int, float)):
        tot = tr["up"] + tr["down"] + (tr.get("flat") or 0)
        if tot > 0:
            up = tr["up"] / tot
    n = br.get("n", 0)
    complete = n >= mkt_data.BREADTH_MIN_N
    score = 0.0
    score += _clip((zt - dtc) / 120.0 * 1.0, -0.30, 0.30)
    score += _clip((up - 0.5) * 1.5, -0.20, 0.20)
    # 连板高度代表情绪延续性: 3-6板偏强, 突然断板需谨慎
    if lb >= 5:
        score += 0.10
    elif lb <= 2 and zt < 30:
        score -= 0.08
    base = _clip(score)
    reason = (f"涨停{zt}/跌停{dtc}({src}), 连板高度{lb}, 上涨占比{up * 100:.1f}%")
    return _vote("短线情绪", base, _clip(base * 1.0), _clip(base * 0.6),
                 reason, _conf(complete, base),
                 {"zt": zt, "dt_cnt": dtc, "lb_max": lb, "n": n})


def multi_index_vote(res, asof):
    idx = res.get("index") or {}
    names = [n for n, _ in mkt_data.INDEXES if n in idx]
    if len(names) < 3:
        return _vote("多指数协同", 0, 0, 0, "指数覆盖不足", "low")
    rows = []
    for n in names:
        bars = [b for b in idx[n] if str(b["dt"])[:10] <= asof]
        if len(bars) < 25:
            return _vote("多指数协同", 0, 0, 0, "指数历史不足", "low")
        closes = [float(b["close"]) for b in bars]
        r1 = closes[-1] / closes[-2] - 1
        r5 = closes[-1] / closes[-6] - 1
        above20 = closes[-1] > sum(closes[-20:]) / 20
        rows.append((n, r1, r5, above20))
    up5 = sum(1 for _, _, r, _ in rows if r > 0)
    all_above = all(x[3] for x in rows)
    score = 0.0
    score += _clip((up5 / len(rows) - 0.5) * 2, -0.25, 0.25)
    score += 0.15 if all_above else (-0.15 if not any(x[3] for x in rows) else 0)
    # 风险偏好: 成长/小盘强于权重 => 风险偏好回升
    rel = {n: r5 for n, _, r5, _ in rows}
    if "创业板指" in rel and "上证指数" in rel:
        score += _clip((rel["创业板指"] - rel["上证指数"]) * 3, -0.15, 0.15)
    base = _clip(score)
    reason = ", ".join(f"{n}5日{r5 * 100:+.1f}%" for n, _, r5, _ in rows)
    return _vote("多指数协同", base, _clip(base * 1.1), _clip(base * 0.9),
                 reason, _conf(True, base),
                 {"up5_count": up5, "all_above_ma20": all_above})


def mainline_vote(asof):
    """只读已落盘主线/承接文件; 最新文件日期≠asof时降级为中性, 不重算"""
    try:
        from common import theme, succession
    except Exception:
        return _vote("主线与承接", 0, 0, 0, "主线模块不可用", "low")
    th = theme.current()
    sc = succession.current()
    if not th or str(th.get("date", ""))[:10] != asof:
        return _vote("主线与承接", 0, 0, 0, f"主线结果无{asof}快照", "low")
    score = 0.0
    parts = []
    if th.get("confirmed"):
        score += 0.30
        parts.append("主线已确认:" + "、".join(r.get("name", "") for r in th.get("main", [])[:3]))
    else:
        score -= 0.10
        parts.append("主线未确认")
    if sc and str(sc.get("date", ""))[:10] == asof:
        r = sc.get("result") or {}
        if r.get("lead"):
            score += 0.15
            parts.append("存在领涨板块承接")
        if r.get("exhaust"):
            score -= 0.20
            parts.append("旧龙衰竭")
        if r.get("leader"):
            score += 0.10
            parts.append("新龙头出现")
    base = _clip(score)
    return _vote("主线与承接", _clip(base * 0.7), base, _clip(base * 0.9),
                 "; ".join(parts) or "主线无明确信号", _conf(True, base),
                 {"theme_confirmed": bool(th.get("confirmed")),
                  "succession": (sc or {}).get("result", {})})


def strategy_votes(res, m=None):
    """全部策略会诊; m=None时取最新asof"""
    asof = res.get("asof")
    m = m or index_metrics(res)
    votes = [
        trend_vote(m), phase_vote(m), regime_vote(m), momentum_vote(m),
        volume_capital_vote(m), breadth_vote(m), sentiment_vote(m),
        multi_index_vote(res, asof), mainline_vote(asof),
    ]
    return votes


# ================= 综合、情景与落盘 =================
_CONF_W = {"high": 1.0, "mid": 0.6, "low": 0.3}
_DIR_CN = {"bull": "看多", "neutral": "中性", "bear": "看空"}


def _dir_cn(s):
    return _DIR_CN.get(s, s)


def consensus(votes):
    """综合共识: 置信度加权强度 + 净一致度
    一致度 = |Σw·s| / Σw·|s| (方向净额/毛额), 避免"多数看多但共识落在中性"时
    一致度被误算成接近0(2026-12-09 修正)"""
    out = {}
    for h in HORIZONS:
        hs = str(h)
        ws, gross, totw = 0.0, 0.0, 0.0
        for v in votes:
            w = _CONF_W.get(v.get("confidence", "mid"), 0.5)
            s = v["scores"][hs]
            ws += s * w
            gross += abs(s) * w
            totw += w
        score = ws / totw if totw else 0.0
        direction = "bull" if score >= BULL_TH else ("bear" if score <= BEAR_TH else "neutral")
        agree = (abs(ws) / gross) if gross > 0 else 0.0
        out[str(h)] = {"direction": direction, "score": round(score, 3),
                       "agreement": round(agree, 2),
                       "confidence": _conf(agree >= 0.6, score)}
    return out


def _levels(bars, m):
    if not bars or not m:
        return {}
    c = m["close"]
    atr = m.get("atr14")
    recent = bars[-PRICE_LOOKBACK:]
    support = min(float(b["low"]) for b in recent)
    resistance = max(float(b["high"]) for b in recent)
    prev_close = bars[-2]["close"] if len(bars) >= 2 else c
    return {
        "close": c, "prev_close": prev_close,
        "support_20d": support, "resistance_20d": resistance,
        "atr14": atr,
        "expected_range": [round(c - (atr or c * 0.01), 2),
                            round(c + (atr or c * 0.01), 2)] if atr else None,
        "dist_to_support": c / support - 1 if support else None,
        "dist_to_resistance": resistance / c - 1 if c else None,
    }


def _scenarios(m, votes, cons, levels):
    c = (m or {}).get("close")
    bull = [v["name"] for v in votes if v["directions"]["3"] == "bull"]
    bear = [v["name"] for v in votes if v["directions"]["3"] == "bear"]
    neutral = [v["name"] for v in votes if v["directions"]["3"] == "neutral"]
    s3 = cons.get("3", {})
    bias = s3.get("direction", "neutral")
    atr = (levels or {}).get("atr14")
    half = atr or ((m or {}).get("close") or 0) * 0.01
    base = {
        "label": "基准情景",
        "direction": bias,
        "horizon": "1~3个交易日",
        "view": (f"指数围绕MA20({(m or {}).get('ma20', 0):.0f})附近整理"
                 f"(偏离{_fmt_pct((m or {}).get('bias20'))}), "
                 f"预期波动区间约{c - half:.0f}~{c + half:.0f}点(±{_fmt_pct(half / c)})"),
        "trigger": ("震荡延续: 未放量突破20日压力, 也未跌破20日支撑; "
                    "宽度与资金没有形成一致方向"),
    }
    optimistic = {
        "label": "乐观情景",
        "direction": "bull",
        "view": (f"放量突破20日压力{levels['resistance_20d']:.0f}附近, "
                 "上涨家数占比维持高位, 主力净流入继续为正"),
        "trigger": "看多策略(" + "、".join(bull[:3]) + ")继续占优且达成一致",
    }
    cautious = {
        "label": "谨慎情景",
        "direction": "bear",
        "view": (f"跌破20日支撑{levels['support_20d']:.0f}附近, 宽度快速恶化, "
                 "主力净流出扩大"),
        "trigger": "看空策略(" + "、".join(bear[:3]) + ")扩散, 或出现多指数同步走弱",
    }
    return {"bull": bull, "bear": bear, "neutral": neutral,
            "scenarios": [optimistic, base, cautious]}


def _invalidation(m, levels):
    if not m or not levels:
        return []
    return [
        f"若收盘跌破20日支撑{levels['support_20d']:.0f}且上涨家数占比低于40%, 则偏多判断作废",
        f"若放量突破20日压力{levels['resistance_20d']:.0f}但主力净流出扩大, 视为假突破",
        f"若连板高度降至2板以下且跌停家数超过涨停家数, 情绪转弱优先",
    ]


def compute_view(res=None, refresh=False):
    res = res or (mkt_data.load() or mkt_data.build(refresh=refresh))
    if not res:
        return {"asof": "", "notes": ["市场数据不可用"], "strategies": []}
    m = index_metrics(res)
    votes = strategy_votes(res, m)
    cons = consensus(votes)
    bars = _asof_index(res)
    levels = _levels(bars, m)
    scen = _scenarios(m, votes, cons, levels)
    primary = cons.get("3", {}).get("direction", "neutral")
    bias_word = {"bull": "偏多", "neutral": "震荡中性", "bear": "偏空"}[primary]
    situation = (
        f"截至{res.get('asof')}, 大盘短期形势为【{bias_word}】。"
        f"五态={market.R5_CN.get((m.get('regime5') or {}).get('state'), '-')}, "
        f"多日形态={market.PHASE_CN.get(m.get('phase'), '-')}; "
        f"3日看多/看空策略数={len(scen['bull'])}/{len(scen['bear'])}, "
        f"宽度上涨占比={_fmt_pct((m.get('breadth') or {}).get('up_ratio'))}, "
        f"主力净额={(m.get('flow') or {}).get('main', 0) / 1e8:+.1f}亿。"
    )
    view = {
        "asof": res.get("asof"),
        "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "index_metrics": {k: v for k, v in m.items() if k not in ("flow", "breadth")},
        "flow": m.get("flow"), "breadth": m.get("breadth"),
        "strategies": votes, "consensus": cons,
        "levels": levels, "situation": situation,
        "scenario": scen, "invalidation": _invalidation(m, levels),
        "notes": res.get("notes", []),
    }
    _dump(VIEW_FILE, view)
    return view


def load():
    v = _load(VIEW_FILE)
    if not v or not v.get("asof"):
        return None
    return v if v["asof"] >= mkt_data._expected_last_date().isoformat() else None


def view(asof=None):
    """对外统一入口(供 quant/ttrade 日报与看板调用):
    优先读当日缓存, 缺失或asof不符则重算; 数据层不可用时返回 None(调用方降级)"""
    v = load()
    if v and (asof is None or v.get("asof") == asof):
        return v
    try:
        return compute_view()
    except Exception as e:
        print(f"[大盘研判] 生成失败: {str(e)[:80]}")
        return v


# ================= 自检打印 =================
def _print_table(view):
    print(f"\n== 大盘研判(asof={view.get('asof')}) ==")
    print(view.get("situation", ""))
    cons = view.get("consensus", {})
    print("\n综合结论:")
    for h in HORIZONS:
        c = cons.get(str(h), {})
        print(f"  未来{h}日: {_dir_cn(c.get('direction'))} "
              f"强度{c.get('score'):+.2f} 一致度{c.get('agreement'):.0%} "
              f"置信度{c.get('confidence')}")
    print(f"\n{'策略':<14}{'1日':>7}{'3日':>7}{'5日':>7}{'置信':>6}  依据")
    for v in view.get("strategies", []):
        s = v["scores"]
        print(f"{v['name']:<14}"
              f"{_dir_cn(v['directions']['1']):>7}"
              f"{_dir_cn(v['directions']['3']):>7}"
              f"{_dir_cn(v['directions']['5']):>7}"
              f"{v['confidence']:>6}  {v['reason']}")
    lv = view.get("levels") or {}
    if lv:
        print(f"\n关键价位: 收盘{lv.get('close'):.0f} 20日支撑{lv.get('support_20d'):.0f} "
              f"20日压力{lv.get('resistance_20d'):.0f} ATR14={lv.get('atr14'):.1f} "
              f"预期区间{lv.get('expected_range')}")
    for s in (view.get("scenario") or {}).get("scenarios", []):
        print(f"\n[{s['label']}] {s['view']}\n  触发: {s['trigger']}")
    if view.get("invalidation"):
        print("\n失效条件:")
        for x in view["invalidation"]:
            print(f"  - {x}")
    if view.get("notes"):
        print("\n数据提示: " + "; ".join(view["notes"]))


def main():
    import argparse
    ap = argparse.ArgumentParser(description="大盘研判视图自检")
    ap.add_argument("--refresh", action="store_true", help="强制重建数据层")
    a = ap.parse_args()
    view = compute_view(refresh=a.refresh)
    _print_table(view)
    print(f"\n缓存: {VIEW_FILE}")


if __name__ == "__main__":
    main()
