# -*- coding: utf-8 -*-
"""MA10趋势破位退出(v2.5, 趋势腿): 收盘跌破MA10清仓; 仅在PICK_V3_EXIT非"chand"时启用
(回测: MA10紧退出-6.5%~-11%/MDD-40%+, 已被吊灯止损取代)"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class ExitMA10(adaptive.Rule):
    name, label, order = "exit_ma10", "MA10趋势破位", 30

    def enabled(self, ctx):
        return bool(ctx.st["sh_tr"] and not (
            config.PICK_V3_EN and config.PICK_V3_EXIT == "chand"))

    def evaluate(self, ctx):
        if ctx.cl < ctx.ma10:
            return {"act": "SELL", "reason": "趋势破位", "level": round(ctx.ma10, 4)}
        return None
