# -*- coding: utf-8 -*-
"""大盘多日形态判定(公共层, 2026-12-02): ttrade急拉高抛与quant市场环境信息层共用
(架构铁律: 两个业务子系统禁止跨子系统引用, phase判定沉到公共基础层单一来源)
phase四形态(指数日K近20日): uptrend单边涨 / downtrend单边跌 / rebound触底拉回 / range震荡"""

PHASE_CN = {"uptrend": "单边涨", "downtrend": "单边跌",
            "rebound": "触底拉回", "range": "震荡"}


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
