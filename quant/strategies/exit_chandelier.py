# -*- coding: utf-8 -*-
"""吊灯止损(LeBeau, v3默认退出, PICK_V3_EXIT="chand"): N日最高收盘-k×ATR14
替代MA10紧退出(回测: MA10退出-6.5%~-11%/MDD-40%+, 吊灯+126%/MDD-11.6%);
level供runner 14:30纪律重估(现价收回吊灯线上方则取消卖出)"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


def _chand_on():
    return bool(config.PICK_V3_EN and config.PICK_V3_EXIT == "chand")


@REGISTRY.register
class ExitChandelier(adaptive.Rule):
    name, label, order = "exit_chandelier", "吊灯止损", 30

    def enabled(self, ctx):
        return bool(ctx.st["sh_tr"] and _chand_on())

    def evaluate(self, ctx):
        n, k = config.PICK_V3_CHAND_N, config.PICK_V3_CHAND_K
        j = ctx.j
        if j >= n - 1 and ctx.atr:
            stop = max(ctx.closes[j - n + 1:j + 1]) - k * ctx.atr
            if ctx.cl < stop:
                return {"act": "SELL", "reason": "吊灯止损", "level": round(stop, 4)}
        return None
