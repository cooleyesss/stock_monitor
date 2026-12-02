# -*- coding: utf-8 -*-
"""
市场环境五态引擎(独立策略文件, 2026-11-24)
====================================
由 lab/regime5.py 实验模块转正: 每日收盘用上证指数判定市场环境态,
次日生效, 替代"上证收盘 vs MA20"二值门控(quant/engine.py::_mkt_gate)。

回测结论(bt_quant_v3 --regime5, 286交易日 2025-08-27~2026-11-04):
  MA20基线 +133.93%/MDD-16.2% | 五态 +224.24%/MDD-16.2% | 无门控 +36.53%/-48.8%
  增益全部来自2026-03暴跌段: 超卖->首阳企稳->修复的提前放行(MA20门控
  在反弹初期持续拦截, 踏空超跌反弹); 7月/10月阴跌段(5日跌幅不足-6%)
  两个引擎均保持拦截 = 急跌抄底、阴跌观望。

五态定义(状态机逐日推进, 严格无未来函数):
  STRONG    收盘>MA20                          -> 放行趋势买入(=现行MA20上方)
  WEAK      收盘<MA20, 非超卖族                 -> 拦截(=现行MA20下方)
  OVERSOLD  5日累计跌幅≤-6% 或 BIAS20≤-7%      -> 拦截趋势买入, 抄底观察
  STABILIZE 超卖后首阳/跌速放缓(限STAB_TIMEOUT日) -> 放行(回测管线全放行;
                                                生产BUY_SCALP抄底试探用)
  RECOVERY  企稳后连续N日反弹收复MA5(限REC_TIMEOUT日) -> 放行趋势买入

失败保护(防状态蔓延): 企稳/修复各限时5个交易日, 到期未升级降级WEAK;
收复MA20回归STRONG; 企稳/修复中单日再跌≥2%重回OVERSOLD。
数据缺失/指标未就绪 -> None, 调用方fail-open(同现行_mkt_gate哲学)。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---- 判定参数(全局统一, 不逐段调参防过拟合) ----
OS_R5_TH = -0.06          # 超卖: 5日累计跌幅阈值
OS_BIAS20_TH = -0.07      # 超卖: 收盘距MA20乖离阈值
REC_UP_DAYS = 2           # 修复确认: 企稳后连续N日收盘上行
STAB_TIMEOUT = 5          # 企稳期限: 5个交易日未达RECOVERY降级WEAK(反弹失败)
REC_TIMEOUT = 5           # 修复期限: 5个交易日未收复MA20降级WEAK(修复失败)
REBREAK_TH = -0.02        # 再破位: 企稳/修复中单日跌幅≤-2%重回OVERSOLD
SCALP_TRIAL_ALLOC = None  # 抄底试探仓位比例(None=回测定参后启用, 0~1)

_CN = {"STRONG": "强势", "WEAK": "弱势", "OVERSOLD": "超卖",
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
            return {"state": "OVERSOLD", "reason": "企稳后再破位"
                    f"({r1*100:+.1f}%)", "age": 0}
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

    # ---- 常规态: MA20位置(与现行二值门控同口径) ----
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


def gate_ok_of(r):
    """环境态 -> 新开仓放行(回测/生产统一映射)
    STRONG/RECOVERY=放行趋势买入; STABILIZE=放行抄底试探仓;
    WEAK/OVERSOLD=拦截; 回测管线无trend/scalp之分时按全放行处理"""
    if r is None:
        return True            # fail-open(同现行_mkt_gate)
    return r["state"] in ("STRONG", "STABILIZE", "RECOVERY")


def scalp_ok_of(r):
    """环境态 -> 超跌抄底放行(仅STABILIZE/RECOVERY, 生产BUY_SCALP用)"""
    if r is None:
        return False           # 抄底属主动动作, 数据缺失不放行(fail-closed)
    return r["state"] in ("STABILIZE", "RECOVERY")


def gate(idx_bars, rep_date):
    """生产门控入口(engine._mkt_gate引用): 指数日K -> (放行bool, 说明文字)
    口径与_mkt_gate完全一致: 过滤<=rep_date的bar, 不足40根放行(fail-open),
    整段推进状态机取最新态; 说明含状态名+理由, 供日报/日志展示"""
    bars = [b for b in (idx_bars or []) if b["dt"][:10] <= (rep_date or "9999-99-99")]
    if len(bars) < 40:          # MA20+超卖族状态机收敛的最小预热窗口
        return True, f"指数日K不足{len(bars)}根, 五态门控放行"
    regs = regime_series([b["close"] for b in bars])
    r = regs[-1]
    ok = gate_ok_of(r)
    c = bars[-1]["close"]
    desc = (f"五态[{_CN[r['state']]}] 上证收{c:.2f} {r['reason']}"
            + ("" if ok else ", 暂停新开仓"))
    return ok, desc


if __name__ == "__main__":
    # 离线自检: 上证指数近300日状态分段+超卖族明细(每日可跑查看当前环境态)
    from common import quotes
    bars = quotes.fetch_kline_bars("999999", 101, 300) or []
    closes = [b["close"] for b in bars]
    dates = [b["dt"][:10] for b in bars]
    regs = regime_series(closes)
    print(f"上证指数 {dates[0]} ~ {dates[-1]} ({len(closes)}根)")
    print("── 状态分段 ──")
    seg_start = 0
    for i in range(1, len(dates) + 1):
        s_prev = regs[seg_start]["state"] if regs[seg_start] else "N/A"
        s_cur = regs[i]["state"] if i < len(regs) and regs[i] else None
        if i == len(regs) or s_cur != s_prev:
            n = i - seg_start
            print(f"  {dates[seg_start]} ~ {dates[i-1]} ({n:3d}日) "
                  f"{_CN.get(s_prev, s_prev)}")
            seg_start = i
    ok, desc = gate(bars, dates[-1])
    print(f"── 当前门控: {'放行' if ok else '拦截'} | {desc} ──")
