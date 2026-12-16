# -*- coding: utf-8 -*-
"""做T区间驱动: 支撑/压力位+筹码密集区 (2026-12-13 用户指令)

背景: 原 t_plan 用纯ATR锚定(锚±0.35~0.9ATR)定价, 不含任何真实支撑/压力;
现改为用"支撑位/压力位/筹码密集区"直接生成低吸/高抛/止损, 喂给 v3 阀门
(plan 的 buy_low/buy_high/sell_low/sell_high/stop_loss 字段结构不变)。

价位候选(均取昨日已收盘日K, 无未来函数):
  支撑/压力统一候选池 = MA20 / 20日低 / 60日低 / 20日高 / 60日高 /
                        筹码密集区下沿 / 上沿
  锚下方最近的价位当低吸上限(支撑), 锚上方最近的价位当高抛下限(压力);
  价位距锚须在 MIN~NEAR×ATR 之间(太贴价无法做T, 太远日内难触达),
  否则回退 t_plan 的 ATR 档, 保证可成交。
  第二档(区间远端)取下一个候选, 仍超 FAR×ATR 则按 ATR 宽度收窄。
风险闸: 锚跌破 BOLL下轨-0.5ATR -> 低吸区置空(不接飞刀, 与t_plan同口径)

参数(见 config_ttrade.V3_LEVELS_EN / LV_*), 回测对比 t_plan 通过后才开启实盘接入。
"""
from ttrade import config_ttrade as config


def daily_levels(bars, chip_zone=None):
    """昨日已收盘日K -> 价位候选集合 {ma20,low20,low60,high20,high60,boll_lo,chip_lo,chip_hi}"""
    out = {"ma20": None, "low20": None, "low60": None,
           "high20": None, "high60": None, "boll_lo": None,
           "chip_lo": (chip_zone or {}).get("lo"),
           "chip_hi": (chip_zone or {}).get("hi")}
    if not bars:
        return out
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    if len(closes) >= 20:
        ma20 = sum(closes[-20:]) / 20
        sd = (sum((c - ma20) ** 2 for c in closes[-20:]) / 20) ** 0.5
        out.update(ma20=ma20, boll_lo=ma20 - 2 * sd,
                   low20=min(lows[-20:]), high20=max(highs[-20:]))
    if len(closes) >= 60:
        out.update(low60=min(lows[-60:]), high60=max(highs[-60:]))
    return out


def _uniq(vals):
    out = []
    for v in vals:
        if v and v > 0 and all(abs(v - x) > 1e-6 for x in out):
            out.append(v)
    return out


def plan(anchor, atr, levels, near_a=None, far_a=None, break_guard=True):
    """由价位生成做T区间; 返回 t_plan 行同名字段 dict, 数据不足返回 None
    anchor=竞价价(实盘)/当日开盘价(回测); atr=ATR14"""
    near_a = config.LV_NEAR_A if near_a is None else near_a
    far_a = config.LV_FAR_A if far_a is None else far_a
    if not (anchor and anchor > 0 and atr and atr > 0):
        return None
    near, far = near_a * atr, far_a * atr
    min_d = config.LV_MIN_A * atr
    pool = _uniq([levels.get(k) for k in
                  ("ma20", "low20", "low60", "high20", "high60",
                   "chip_lo", "chip_hi")])
    below = sorted((x for x in pool if x < anchor), reverse=True)   # 由近到远
    above = sorted(x for x in pool if x > anchor)
    sup = next((x for x in below if min_d <= anchor - x <= near), None)
    if sup:
        buy_high = sup
        deeper = [x for x in below if buy_high - x >= 0.1 * atr
                  and buy_high - x <= far]
        buy_low = deeper[0] if deeper else max(
            buy_high - (config.TP_BUY_FAR - config.TP_BUY_NEAR) * atr, anchor - far)
    else:
        buy_high = anchor - config.TP_BUY_NEAR * atr
        buy_low = anchor - config.TP_BUY_FAR * atr
    res = next((x for x in above if min_d <= x - anchor <= near), None)
    if res:
        sell_low = res
        higher = [x for x in above if x - sell_low >= 0.1 * atr
                  and x - sell_low <= far]
        sell_high = higher[0] if higher else min(
            sell_low + (config.TP_SELL_FAR - config.TP_SELL_NEAR) * atr, anchor + far)
    else:
        sell_low = anchor + config.TP_SELL_NEAR * atr
        sell_high = anchor + config.TP_SELL_FAR * atr
    buy_low = min(buy_low, buy_high - 0.01)          # 保证 低吸下限<上限
    sell_high = max(sell_high, sell_low + 0.01)      # 保证 高抛上限>下限
    lo = levels.get("boll_lo")
    if break_guard and lo and anchor < lo - config.TP_BREAK_ATR * atr:
        buy_low = buy_high = None                    # 破位不接飞刀
    stop_base = buy_low if buy_low else anchor - far
    return {"buy_low": round(buy_low, 2) if buy_low else None,
            "buy_high": round(buy_high, 2) if buy_high else None,
            "sell_low": round(sell_low, 2),
            "sell_high": round(sell_high, 2),
            "stop_loss": round(stop_base - config.TP_STOP_A * atr, 2),
            "min_spread": round(max(0.15, config.TP_SPRD_A * atr), 2)}


def describe(anchor, levels, plan_d):
    """生成计划说明(价位来源), 供 t_plan 说明列/日志"""
    if not plan_d:
        return "价位不足(锚/ATR缺失), 沿用ATR档"
    sup = plan_d.get("buy_high")
    res = plan_d.get("sell_low")
    src = []
    for name, key in (("MA20", "ma20"), ("20日低", "low20"), ("60日低", "low60"),
                      ("密集区下沿", "chip_lo"), ("20日高", "high20"),
                      ("60日高", "high60"), ("密集区上沿", "chip_hi")):
        v = levels.get(key)
        if not v:
            continue
        if sup and abs(v - sup) < 0.005:
            src.append(f"支撑={name} {v:.2f}")
        elif res and abs(v - res) < 0.005:
            src.append(f"压力={name} {v:.2f}")
    buy_txt = ("{:.2f}~{:.2f}".format(plan_d["buy_low"], plan_d["buy_high"])
               if plan_d.get("buy_low") else "置空")
    return (f"价位驱动(锚{anchor:.2f}): 低吸{buy_txt}, "
            f"高抛{plan_d['sell_low']}~{plan_d['sell_high']}, "
            f"止损{plan_d['stop_loss']}; " + ("; ".join(src) or "全部回退ATR档"))
