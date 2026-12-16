# -*- coding: utf-8 -*-
"""盘中实时破位监控(2026-12-15 用户规则)
规则1: 盘中破止损位, 持续N分钟未拉回 -> 当天卖出
规则2: 盘中破阶梯止盈位(按当前浮盈档位的回撤线), 持续N分钟未拉回 -> 当天卖出
规则3/4: 前一日破位后拉回 -> 次日再破(止损/止盈), 确认时间缩短到 INTRADAY_FAST_MIN
口径: 止损/止盈线完全复用 config.STOP_TIERS / TRAIL_TIERS, 与EOD退出同源;
      hmax 用盘中实时价更新(更保护利润); 跌停封死时跳过并每日只提示一次。
状态(挂在子账户上, 随 quant_state.json 落盘):
  acct["_ibrk"]      = {"stop": {"d":日期,"s":"HH:MM"}, "trail": {...}}  当日破位计时
  acct["_ibrk_prev"] = {"d":日期, "k":"stop"|"trail"}                     破位后拉回, 供次日缩短确认
"""
import config_quant as config

LIMIT_MAIN, LIMIT_GEM, LIMIT_BJ, LIMIT_ST = 0.10, 0.20, 0.30, 0.05


def _m(t):
    h, mm = t.split(":")
    return int(h) * 60 + int(mm)


def limit_down_px(code, name, last_close):
    """按板块/ST规则算跌停价(四舍五入到分); 无昨收返回None"""
    if not last_close or last_close <= 0:
        return None
    if "ST" in (name or "").upper():
        lim = LIMIT_ST
    elif code.startswith(("300", "301", "688", "689")):
        lim = LIMIT_GEM
    elif code.startswith(("4", "8", "920")):
        lim = LIMIT_BJ
    else:
        lim = LIMIT_MAIN
    return round(last_close * (1 - lim), 2)


def lines(acct, px):
    """返回 (止损线, 止盈线, 止损档说明, 止盈档说明); 与EOD退出同源
    止损: STOP_TIERS 按"期间最高浮盈"档位取成本倍数线
    止盈: TRAIL_TIERS 按档位取 hmax 回撤线(用盘中实时 hmax)"""
    ent = acct.get("entry_px") or acct.get("cost") or 0.0
    if ent <= 0:
        return None, None, "", ""
    hmax = max(acct.get("hmax") or ent, px or ent, ent)
    pfh = hmax / ent - 1
    stop, stop_cn = ent * 0.88, "默认-12%"
    for th, ln in config.DYN_STOP_TIERS:
        if pfh >= th:
            stop, stop_cn = ent * ln, f"最高浮盈{pfh * 100:.0f}%档→成本×{ln:.2f}"
            break
    trail, trail_cn = None, ""
    for th, mult in config.DYN_TRAIL_TIERS:
        if pfh >= th:
            trail = ent * mult
            trail_cn = f"最高浮盈{pfh * 100:.0f}%档→成本×{mult:.2f}(锁利{(mult - 1) * 100:.0f}%)"
            break
    return stop, trail, stop_cn, trail_cn


def chand_line(bars, today=None):
    """吊灯线: 最近N日最高收盘 - k*ATR14 (与 exit_chandelier 同源)
    bars 兼容两种格式: list[[日期,开,收,高,低,量,额]] 或 list[dict](quotes返回);
    盘中最后一根未完成K线剔除"""
    if not bars:
        return None

    def gv(b, i, k):
        return b.get(k) if isinstance(b, dict) else b[i]

    def dt(b):
        return str(b.get("dt") if isinstance(b, dict) else b[0])[:10]

    if today and dt(bars[-1]) == today:
        bars = bars[:-1]
    n = getattr(config, "PICK_V3_CHAND_N", 22)
    k = getattr(config, "PICK_V3_CHAND_K", 2.0)
    if len(bars) < n + 14:
        return None
    closes = [gv(b, 2, "close") for b in bars]
    highs = [gv(b, 3, "high") for b in bars]
    lows = [gv(b, 4, "low") for b in bars]
    trs = []
    for i in range(1, len(bars)):
        pc = closes[i - 1]
        trs.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    atr = sum(trs[-14:]) / 14.0
    return max(closes[-n:]) - k * atr


def evaluate(acct, px, today, hhmm, chand=None):
    """判定一只持仓: 返回 (act, reason, level) 或 None
    三条线与EOD同源, 按敏感度排序: 吊灯 > 阶梯止盈 > 阶梯止损
    副作用: 维护 acct["_ibrk"] 计时与 acct["_ibrk_prev"] 拉回标记"""
    if not px or px <= 0:
        return None
    stop, trail, stop_cn, trail_cn = lines(acct, px)
    if stop is None:
        return None
    brk = acct.get("_ibrk") or {}
    if brk.get("_d") != today:          # 跨日清空当日计时
        brk = {"_d": today}
    prev = acct.get("_ibrk_prev") or {}
    now_m = _m(hhmm)
    # 14:40 之后不再新开计时(避免刚破位就到收盘, 留给次日)
    can_start = hhmm < config.INTRADAY_JUDGE_HHMM
    res = None
    seq = []
    if chand:
        seq.append(("chand", chand, "吊灯止损"))
    seq.append(("trail", trail, "阶梯止盈·" + trail_cn))
    seq.append(("stop", stop, "阶梯止损·" + stop_cn))
    for kind, line, cn in seq:
        if line is None:
            continue
        key = kind
        if px < line:
            if not brk.get(key):
                if not can_start:
                    continue
                brk[key] = {"d": today, "s": hhmm}
                continue
            # 前一日破位后拉回(规则3/4): 次日再破 -> 更短确认
            fast = (prev.get("d") and prev.get("d") < today and prev.get("k") == kind)
            need = config.INTRADAY_FAST_MIN if fast else config.INTRADAY_CONFIRM_MIN
            held = now_m - _m(brk[key]["s"])
            if held >= need:
                tag = "二次破位" if fast else "首次破位"
                res = ("SELL", f"盘中{tag}破{cn}线{line:.2f}持续{held}分钟未拉回", line)
                break
        else:
            if brk.get(key):            # 拉回: 清计时并留痕供次日缩短确认
                brk.pop(key, None)
                acct["_ibrk_prev"] = {"d": today, "k": kind}
            elif prev.get("d") and prev.get("d") < today and prev.get("k") == kind:
                acct["_ibrk_prev"] = {}  # 次日未再破, 清除历史标记
    acct["_ibrk"] = brk
    return res


def is_limit_down(code, name, px, last_close):
    """跌停封死: 现价触及跌停价(留1分容差)"""
    ld = limit_down_px(code, name, last_close)
    return ld is not None and px <= ld + 0.011
