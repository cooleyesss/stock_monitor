# -*- coding: utf-8 -*-
"""v2趋势站上买入(空仓, 仅PICK_V3_EN=False的v2回退模式生效):
收盘>MA20且MA5>MA10, 收盘>MA60, MA20上行, 10日动量>2%"""
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class BuyTrend(adaptive.Rule):
    name, label, order = "buy_trend", "v2趋势站上买入", 20

    def evaluate(self, ctx):
        if ctx.up_ok:
            return {"act": "BUY_TREND", "reason": "趋势站上"}
        return None
