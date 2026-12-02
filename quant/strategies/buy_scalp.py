# -*- coding: utf-8 -*-
"""v2超跌买入(空仓, 仅PICK_V3_EN=False的v2回退模式生效): 非上升趋势且j>=20
止损冷却(3日)递减 -> (恐慌保险丝放行后) 超跌: 收盘回到N日低点上方且当日最低破过低点、RSI<40、
收阳、5日跌幅未超过-12%, 开盘距信号低点≥0.3ATR -> BUY_SCALP(带need确认位)
v2.2规则A 冰点左侧(ICE_LEFT_EN): 市场连续冰点+个股超卖未崩 -> 左侧半仓(受保险丝约束)"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class BuyScalp(adaptive.Rule):
    name, label, order = "buy_scalp", "v2超跌/冰点左侧买入", 40

    def enabled(self, ctx):
        return not ctx.up_reg and ctx.j >= 20

    def evaluate(self, ctx):
        st, bars, j, o = ctx.st, ctx.bars, ctx.j, ctx.o
        if st["cool"] > 0:
            st["cool"] -= 1
            return None
        cl, pc, rsi, atr, lo = ctx.cl, ctx.pc, ctx.rsi, ctx.atr, ctx.lo
        deep, why, sig = False, "", 0.0
        if not ctx.panic:
            deep = cl > lo and bars[j]["low"] < lo and rsi < 40
            if not (pc > bars[j]["open"]):
                deep = False
            if (cl / ctx.closes[j - 5] - 1) < -0.12:
                deep = False
            if deep and o is not None and (o - bars[j]["low"]) < 0.3 * atr:
                deep = False                 # 开盘距信号低点不足0.3ATR, 放弃(与回测同式)
            if deep:
                why, sig = "超跌", bars[j]["low"]
            # v2.2规则A: 市场连续冰点+个股超卖未崩 -> 左侧半仓(受保险丝约束)
            if not deep and config.ICE_LEFT_EN and ctx.mkt_cl:
                mkt_cl = ctx.mkt_cl
                k0 = j - config.ICE_MKT_DAYS
                mkt_ice = False
                if k0 >= 0:
                    dn = sum(1 for k in range(k0 + 1, j + 1)
                             if mkt_cl[k] < mkt_cl[k - 1])
                    cum = mkt_cl[j] / mkt_cl[k0] - 1
                    mkt_ice = dn >= config.ICE_MKT_DAYS or cum <= config.ICE_MKT_DROP
                stk_ok = (rsi < config.ICE_RSI
                          and (cl / ctx.closes[j - 5] - 1) >= config.ICE_STK_DROP5
                          and pc < bars[j - 1]["close"])
                if mkt_ice and stk_ok \
                        and (o is None or (o - bars[j]["low"]) >= 0.3 * atr):
                    deep, why, sig = True, "冰点左侧", bars[j]["low"]
        if deep:
            return {"act": "BUY_SCALP", "reason": why, "sig_low": sig,
                    "need": round(sig + 0.3 * atr, 4)}
        return None
