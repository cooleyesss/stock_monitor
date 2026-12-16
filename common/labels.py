# -*- coding: utf-8 -*-
"""日级量价标签(信息层, 不参与交易决策)

2026-12-15 口径:
  - 标准量比 = 当日量 / 前5个交易日均量(不含当日), 与主流行情软件收盘口径一致
  - 5日/20日均量 = 当日及前4/19个交易日均量(含当日), 与MA(VOL,N)一致
  - 多类别标签可同时存在; daily_label保留单主标签入口, 兼容旧调用方
  - 输入bars为日K序列, 末根=待判定交易日(需≥21根, 调用方负责剔除形成中bar)
"""

LABELS = ("放量下跌", "缩量新高", "放量滞涨", "量能萎缩")


# ============ 盘中实时量价标签(2026-12-14, 口径对齐市面) ============
# 与日级标签(收盘确认, 滞后)互补: 用实时涨跌幅 + 量比(vr, 已按开市时间归一化)
# 仅作盘中预警, 未收盘不确认; 任一核心字段缺失返回None
# 量比分档对齐证券之星/上海证券报口径:
#   极度缩量<0.5 / 缩量0.5~0.8 / 正常0.8~1.5 / 温和放量1.5~2.5 / 明显放量2.5~5 / 剧烈放量≥5
# 涨跌分界: |pct|≥3% 大涨/大跌, 1%≤|pct|<3% 上涨/下跌, 介于其间 横盘
INTRA_VOL_EXTREME_DN = 0.5   # 极度缩量
INTRA_VOL_DN = 0.8           # 缩量
INTRA_VOL_NORMAL = 1.5       # 正常上限 / 温和放量起点
INTRA_VOL_MID = 2.5          # 明显放量起点
INTRA_VOL_HIGH = 5.0         # 剧烈放量起点
INTRA_PCT_BIG = 3.0          # |涨跌幅|≥此值 = 大涨/大跌
INTRA_PCT_MID = 1.0          # |涨跌幅|≥此值 = 上涨/下跌, 介于其间 = 横盘
INTRA_LABELS = (
    "剧烈放量大涨", "剧烈放量上涨", "剧烈放量大跌", "剧烈放量下跌", "放量滞涨",
    "明显放量大涨", "明显放量上涨", "明显放量大跌", "明显放量下跌",
    "温和放量大涨", "温和放量上涨", "温和放量大跌", "温和放量下跌",
    "量价齐升", "量价齐跌", "横盘整理",
    "量缩价涨", "量缩价跌", "缩量整理",
    "极度缩量上涨", "极度缩量下跌", "极度缩量整理",
)


def intraday_label(pct, vr):
    """盘中实时量价标签(单一输出, 互斥).
    pct = 实时涨跌幅(%); vr = 量比(已时间归一化).
    pct 或 vr 缺失/无效时返回 None."""
    if not isinstance(vr, (int, float)) or vr <= 0:
        return None
    if not isinstance(pct, (int, float)):
        return None
    big_up, up = pct >= INTRA_PCT_BIG, pct >= INTRA_PCT_MID
    big_dn, dn = pct <= -INTRA_PCT_BIG, pct <= -INTRA_PCT_MID

    def _vol_tag(prefix):
        if big_up:  return prefix + "放量大涨"
        if up:      return prefix + "放量上涨"
        if big_dn:  return prefix + "放量大跌"
        if dn:      return prefix + "放量下跌"
        return "放量滞涨"                       # 横盘(放量但价不动)

    if vr >= INTRA_VOL_HIGH:                    # 剧烈放量(≥5)
        return _vol_tag("剧烈")
    if vr >= INTRA_VOL_MID:                     # 明显放量(2.5~5)
        return _vol_tag("明显")
    if vr >= INTRA_VOL_NORMAL:                  # 温和放量(1.5~2.5)
        return _vol_tag("温和")
    if vr >= INTRA_VOL_DN:                      # 正常量(0.8~1.5)
        if up:      return "量价齐升"
        if dn:      return "量价齐跌"
        return "横盘整理"
    if vr >= INTRA_VOL_EXTREME_DN:              # 缩量(0.5~0.8)
        if up:      return "量缩价涨"
        if dn:      return "量缩价跌"
        return "缩量整理"
    # 极度缩量(<0.5)
    if up:      return "极度缩量上涨"
    if dn:      return "极度缩量下跌"
    return "极度缩量整理"


def _volume_state(vr):
    """标准量比的市面常见六档分档(非交易所官方标准)"""
    if vr < INTRA_VOL_EXTREME_DN:
        return "极度缩量"
    if vr < INTRA_VOL_DN:
        return "缩量"
    if vr < INTRA_VOL_NORMAL:
        return "正常量"
    if vr < INTRA_VOL_MID:
        return "温和放量"
    if vr < INTRA_VOL_HIGH:
        return "明显放量"
    return "剧烈放量"


def daily_labels(bars):
    """末根已收盘日K的全量标签; 不同类别可同时命中, 同组互斥项只出一个.

    groups: 特殊信号 / 基础量价 / 量能状态 / 量能趋势 / 趋势位置 / 量价关系
    metrics保留原始判定值, 便于看板复核; 无有效数据时各字段为空。
    """
    out = {"primary": None, "all": [], "groups": {}, "metrics": {}}
    if not bars or len(bars) < 21:
        return out
    cur, prev = bars[-1], bars[:-1]
    vol = cur.get("vol") or 0
    pc, cc = prev[-1].get("close"), cur.get("close")
    if vol <= 0 or not pc or not cc:
        return out
    v5 = sum((b.get("vol") or 0) for b in prev[-5:]) / 5.0
    if v5 <= 0:
        return out
    vr = vol / v5                         # 标准量比(不含当日基准)
    pct = (cc / pc - 1) * 100.0
    # 主流均量线MA(VOL,N): 含当日; 昨日值用于判断金叉/死叉
    ma5 = sum((b.get("vol") or 0) for b in bars[-5:]) / 5.0
    ma20 = sum((b.get("vol") or 0) for b in bars[-20:]) / 20.0
    ma5_prev = sum((b.get("vol") or 0) for b in bars[-6:-1]) / 5.0
    ma20_prev = sum((b.get("vol") or 0) for b in bars[-21:-1]) / 20.0
    if ma5 <= 0 or ma20 <= 0 or ma20_prev <= 0:
        return out
    q = ma5 / ma20
    hi20 = max((b.get("high") or 0) for b in prev[-20:])
    lo20 = min((b.get("low") or 0) for b in prev[-20:]
               if (b.get("low") or 0) > 0)
    new_high = cc >= hi20
    new_low = bool(lo20) and cc <= lo20

    special = []
    if vr >= 1.5 and pct <= -3.0:
        special.append("放量下跌")
    if new_high and vr < 0.85:
        special.append("缩量新高")
    if vr >= 1.2 and 0 <= pct <= 1.0:
        special.append("放量滞涨")
    if q < 0.75:
        special.append("量能萎缩")

    position = []
    if new_high:
        if vr >= 1.5:
            position.append("放量突破")
        elif vr < 0.8:
            position.append("缩量突破")
        else:
            position.append("20日新高")
    if new_low:
        if vr >= 1.5:
            position.append("放量跌破")
        elif vr < 0.8:
            position.append("缩量新低")
        else:
            position.append("20日新低")

    trend = []
    if ma5 > ma20:
        trend.append("短期量能强于中期")
    elif ma5 < ma20:
        trend.append("短期量能弱于中期")
    if ma5 > ma20 and ma5_prev <= ma20_prev:
        trend.append("均量线金叉")
    elif ma5 < ma20 and ma5_prev >= ma20_prev:
        trend.append("均量线死叉")

    relation = []
    prev_vol = prev[-1].get("vol") or 0
    if prev_vol > 0:
        if pct > 0 and vol < prev_vol:
            relation.append("价涨量减")
        elif pct < 0 and vol > prev_vol:
            relation.append("价跌量增")

    groups = {}
    if special:
        groups["特殊信号"] = special
    base = intraday_label(pct, vr)
    if base:
        groups["基础量价"] = [base]
    groups["量能状态"] = [_volume_state(vr)]
    if trend:
        groups["量能趋势"] = trend
    if position:
        groups["趋势位置"] = position
    if relation:
        groups["量价关系"] = relation
    all_labels = [x for items in groups.values() for x in items]
    primary = special[0] if special else (position[0] if position else base)
    out.update({
        "primary": primary, "all": all_labels, "groups": groups,
        "metrics": {"date": (cur.get("dt") or "")[:10], "pct": round(pct, 2),
                    "vol_ratio": round(vr, 2), "ma5_vol": round(ma5, 1),
                    "ma20_vol": round(ma20, 1), "ma5_ma20": round(q, 3)},
    })
    return out


def daily_label(bars):
    """兼容旧调用方: 返回主标签; 全量分组标签使用daily_labels"""
    return daily_labels(bars)["primary"]
