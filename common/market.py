# -*- coding: utf-8 -*-
"""大盘诊断公共策略(公共基础层): ttrade与quant共用的唯一大盘口径
(架构铁律: 两个业务子系统禁止跨子系统引用, 大盘判定沉到公共层单一来源)
三个视角:
  ①多日形态 phase     index_phase      指数日K近20日: uptrend/downtrend/rebound/range
  ②日内三态 state     intraday_state   上证涨跌幅+分时均线: good/neutral/bad(ttrade低吸否决/买分加成)
  ③五态门控 regime5   regime_series    上证日K状态机: STRONG/WEAK/OVERSOLD/STABILIZE/RECOVERY(quant新开仓门控)
统一入口 diagnose() 把三者合成一份, 两个子系统和各自日报都读这一份"""
import config_common as config

PHASE_CN = {"uptrend": "单边涨", "downtrend": "单边跌",
            "rebound": "触底拉回", "range": "震荡"}


# ================= ① 多日形态 =================
def index_phase(dk):
    """dk: 指数日K bar列表(时间升序); 不足20根或缺失返回'range'降级
    uptrend:   近10日累计≥+5%  -> ttrade急拉高抛back放宽(防卖飞)
    downtrend: 近10日累计≤-5%
    rebound:   20日低点在近3~10日内且回升≥3%(贴前高处冲高回落高发, back收紧)
    range:     其余(默认)"""
    if not dk or len(dk) < 20:
        return "range"
    cl = [float(b["close"]) for b in dk[-20:]]
    ret10 = cl[-1] / cl[-10] - 1
    lo20 = min(cl)
    dist_from_lo = len(cl) - 1 - cl.index(lo20)
    rebound = cl[-1] / lo20 - 1
    if ret10 >= 0.05:
        return "uptrend"
    if ret10 <= -0.05:
        return "downtrend"
    if 3 <= dist_from_lo <= 10 and rebound >= 0.03:
        return "rebound"
    return "range"


# ================= ② 日内三态 =================
def vwap_of(bars):
    """分时VWAP: 累计额/(累计量*100); 无量/无数据返回None"""
    if not bars:
        return None
    cv = sum(b["vol"] for b in bars)
    ca = sum(b["amount"] for b in bars)
    if cv <= 0 or ca <= 0:
        return None
    return ca / (cv * 100.0)


def intraday_state(index_quote, index_bars_today, index_dk=None):
    """大盘日内择时(上证指数): 三态 good/neutral/bad + 多日形态phase
    bad: 指数≤REGIME_BAD_PCT 或 (≤REGIME_BAD_VWAP_PCT且跌破指数分时均线VWAP) -> 低吸一票否决
    good: ≥REGIME_GOOD_PCT且站上分时均线 -> 买方向阈值降REGIME_BONUS
    指数数据缺失 -> neutral(降级不拦截)"""
    if not index_quote:
        return {"state": "neutral", "phase": "range",
                "reason": "大盘数据缺失, 不拦截"}
    pct = index_quote.get("pct", 0) or 0
    p = index_quote.get("price")
    vwap = vwap_of(index_bars_today or [])
    below = vwap is not None and p is not None and p < vwap
    phase = index_phase(index_dk)
    ph_cn = PHASE_CN[phase]
    if pct <= config.REGIME_BAD_PCT or (
            pct <= config.REGIME_BAD_VWAP_PCT and below):
        why = f"上证{pct:+.2f}%"
        if pct > config.REGIME_BAD_PCT:
            why += "(跌破分时均线)"
        return {"state": "bad", "phase": phase,
                "reason": f"{why}, 低吸暂缓[多日形态:{ph_cn}]"}
    if pct >= config.REGIME_GOOD_PCT and not below:
        return {"state": "good", "phase": phase,
                "reason": f"上证{pct:+.2f}%站上分时均线[多日形态:{ph_cn}]"}
    return {"state": "neutral", "phase": phase,
            "reason": f"上证{pct:+.2f}%[多日形态:{ph_cn}]"}


# ================= ③ 五态门控(regime5, 2026-11-24由lab实验转正) =================
# 回测结论(bt_quant_v3 --regime5, 286交易日 2025-08-27~2026-11-04):
#   MA20基线 +133.93%/MDD-16.2% | 五态 +224.24%/MDD-16.2% | 无门控 +36.53%/-48.8%
#   增益全部来自2026-03暴跌段: 超卖->首阳企稳->修复的提前放行(MA20门控
#   在反弹初期持续拦截, 踏空超跌反弹); 7月/10月阴跌段(5日跌幅不足-6%)
#   两个引擎均保持拦截 = 急跌抄底、阴跌观望。
# 五态定义(状态机逐日推进, 严格无未来函数):
#   STRONG    收盘>MA20                          -> 放行趋势买入(=MA20上方)
#   WEAK      收盘<MA20, 非超卖族                 -> 拦截(=MA20下方)
#   OVERSOLD  5日累计跌幅≤-6% 或 BIAS20≤-7%      -> 拦截趋势买入, 抄底观察
#   STABILIZE 超卖后首阳/跌速放缓(限STAB_TIMEOUT日) -> 放行
#   RECOVERY  企稳后连续N日反弹收复MA5(限REC_TIMEOUT日) -> 放行趋势买入
# 失败保护: 企稳/修复各限时5个交易日, 到期未升级降级WEAK; 收复MA20回归STRONG;
# 企稳/修复中单日再跌≥2%重回OVERSOLD。数据缺失 -> None, 调用方fail-open。

# ---- 判定参数(全局统一, 不逐段调参防过拟合; 冻结值, 勿改) ----
OS_R5_TH = -0.06          # 超卖: 5日累计跌幅阈值
OS_BIAS20_TH = -0.07      # 超卖: 收盘距MA20乖离阈值
REC_UP_DAYS = 2           # 修复确认: 企稳后连续N日收盘上行
STAB_TIMEOUT = 5          # 企稳期限: 5个交易日未达RECOVERY降级WEAK(反弹失败)
REC_TIMEOUT = 5           # 修复期限: 5个交易日未收复MA20降级WEAK(修复失败)
REBREAK_TH = -0.02        # 再破位: 企稳/修复中单日跌幅≤-2%重回OVERSOLD
SCALP_TRIAL_ALLOC = None  # 抄底试探仓位比例(None=回测定参后启用, 0~1)

R5_CN = {"STRONG": "强势", "WEAK": "弱势", "OVERSOLD": "超卖",
         "STABILIZE": "超卖企稳", "RECOVERY": "修复确认"}


def _sma(vals, i, w):
    """截至i(含)的w日均线; 数据不足返回None"""
    if i + 1 < w:
        return None
    return sum(vals[i - w + 1:i + 1]) / w


def regime_at(closes, i, prev):
    """第i日的环境态(只用截至i的数据, prev=前一日状态dict或None)
    返回 {"state": 五态, "reason": 说明, "age": 超卖族已持续天数} 或 None(数据不足)"""
    c = closes[i]
    ma20 = _sma(closes, i, 20)
    ma5 = _sma(closes, i, 5)
    if ma20 is None:
        return None
    bias20 = c / ma20 - 1
    r5 = c / closes[i - 5] - 1 if i >= 5 else 0.0
    r1 = c / closes[i - 1] - 1 if i >= 1 else 0.0
    prev_state = (prev or {}).get("state")
    age = (prev or {}).get("age", 0)

    # ---- 超卖族状态机(OVERSOLD/STABILIZE/RECOVERY), 优先于MA20位置 ----
    if r5 <= OS_R5_TH or bias20 <= OS_BIAS20_TH:
        return {"state": "OVERSOLD", "reason":
                f"5日{r5*100:+.1f}%/BIAS20{bias20*100:+.1f}% 超卖观察", "age": 0}
    if prev_state == "OVERSOLD":
        first_yang = c > closes[i - 1]
        prev_drop = (closes[i - 1] / closes[i - 2] - 1) if i >= 2 else 0.0
        slowdown = prev_drop < 0 and r1 > prev_drop / 2
        if first_yang or slowdown:
            return {"state": "STABILIZE",
                    "reason": "超卖后首阳" if first_yang else "超卖后跌速放缓",
                    "age": 1}
    if prev_state in ("STABILIZE", "RECOVERY"):
        if r1 <= REBREAK_TH:
            return {"state": "OVERSOLD", "reason": f"企稳后再破位({r1*100:+.1f}%)",
                    "age": 0}
        if c > ma20:
            return {"state": "STRONG", "reason": f"收复MA20({ma20:.0f})", "age": 0}
        ups = (i >= REC_UP_DAYS and all(
            closes[i - k] > closes[i - k - 1] for k in range(REC_UP_DAYS)))
        if prev_state == "STABILIZE":
            if ups and ma5 is not None and c > ma5:
                return {"state": "RECOVERY",
                        "reason": f"连续{REC_UP_DAYS}日反弹收复MA5", "age": 1}
            if age >= STAB_TIMEOUT:
                return {"state": "WEAK", "reason":
                        f"企稳{age}日未修复, 降级观望", "age": 0}
            return {"state": "STABILIZE", "reason": "企稳延续", "age": age + 1}
        # RECOVERY
        if age >= REC_TIMEOUT:
            return {"state": "WEAK", "reason":
                f"修复{age}日未收复MA20, 降级观望", "age": 0}
        return {"state": "RECOVERY", "reason": "修复延续", "age": age + 1}

    # ---- 常规态: MA20位置(与二值门控同口径) ----
    if c > ma20:
        return {"state": "STRONG", "reason": f"收{c:.0f}>MA20({ma20:.0f})",
                "age": 0}
    return {"state": "WEAK", "reason": f"收{c:.0f}<MA20({ma20:.0f})", "age": 0}


def regime_series(closes):
    """整段推进: 返回与closes等长的状态list(头部数据不足为None)"""
    out = []
    prev = None
    for i in range(len(closes)):
        r = regime_at(closes, i, prev)
        out.append(r)
        prev = r
    return out


def regime5_ok(r):
    """环境态 -> 新开仓放行: STRONG/STABILIZE/RECOVERY放行; WEAK/OVERSOLD拦截;
    None(数据不足)=放行(fail-open)"""
    if r is None:
        return True
    return r["state"] in ("STRONG", "STABILIZE", "RECOVERY")


def regime5_scalp_ok(r):
    """环境态 -> 超跌抄底放行(仅STABILIZE/RECOVERY); None=不放行(主动动作fail-closed)"""
    if r is None:
        return False
    return r["state"] in ("STABILIZE", "RECOVERY")


def regime5_gate(idx_bars, rep_date):
    """quant新开仓门控: 指数日K -> (放行bool, 说明文字)
    过滤<=rep_date的bar, 不足40根放行(fail-open), 整段推进状态机取最新态"""
    bars = [b for b in (idx_bars or []) if b["dt"][:10] <= (rep_date or "9999-99-99")]
    if len(bars) < 40:          # MA20+超卖族状态机收敛的最小预热窗口
        return True, f"指数日K不足{len(bars)}根, 五态门控放行"
    r = regime_series([b["close"] for b in bars])[-1]
    ok = regime5_ok(r)
    c = bars[-1]["close"]
    desc = (f"五态[{R5_CN[r['state']]}] 上证收{c:.2f} {r['reason']}"
            + ("" if ok else ", 暂停新开仓"))
    return ok, desc


# ================= 统一入口 =================
def diagnose(index_quote, index_bars_today, index_dk):
    """一次给出三视角: {state, phase, regime5, reason}
    state/phase/reason=日内三态口径; regime5=最新五态dict(日K不足40根为None)
    index_dk应只含已收盘日K(无未来函数)"""
    res = dict(intraday_state(index_quote, index_bars_today, index_dk))
    dk = index_dk or []
    res["regime5"] = regime_series([b["close"] for b in dk])[-1] if len(dk) >= 40 \
        else None
    return res


if __name__ == "__main__":
    # 离线自检: 上证指数近300日五态分段 + 当前门控(日常查看当前环境态)
    from common import quotes
    bars = quotes.fetch_kline_bars(config.REGIME_INDEX_ALIAS, 101, 300) or []
    closes = [b["close"] for b in bars]
    dates = [b["dt"][:10] for b in bars]
    regs = regime_series(closes)
    print(f"上证指数 {dates[0]} ~ {dates[-1]} ({len(closes)}根)")
    print("── 五态分段 ──")
    seg_start = 0
    for i in range(1, len(dates) + 1):
        s_prev = regs[seg_start]["state"] if regs[seg_start] else "N/A"
        s_cur = regs[i]["state"] if i < len(regs) and regs[i] else None
        if i == len(regs) or s_cur != s_prev:
            n = i - seg_start
            print(f"  {dates[seg_start]} ~ {dates[i-1]} ({n:3d}日) "
                  f"{R5_CN.get(s_prev, s_prev)}")
            seg_start = i
    ok, desc = regime5_gate(bars, dates[-1])
    print(f"── 当前门控: {'放行' if ok else '拦截'} | {desc} ──")
