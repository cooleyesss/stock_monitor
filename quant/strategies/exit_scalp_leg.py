# -*- coding: utf-8 -*-
"""scalp腿退出(v2.2): 收盘回中轨止盈 / 收盘破信号低点止损(冷却3日) / 持有满8日超时"""
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class ExitScalpLeg(adaptive.Rule):
    name, label, order = "exit_scalp_leg", "scalp腿止盈止损超时", 40

    def enabled(self, ctx):
        return not ctx.st["sh_tr"]

    def evaluate(self, ctx):
        st, pc = ctx.st, ctx.pc
        if pc >= ctx.mid:
            return {"act": "SELL", "reason": "止盈", "level": round(ctx.mid, 4)}
        if pc <= st["sig_low"]:
            st["cool"] = 3
            return {"act": "SELL", "reason": "止损",
                    "level": round(st["sig_low"], 4) if st["sig_low"] > 0 else None}
        if st["hold_d"] >= 8:
            return {"act": "SELL", "reason": "超时"}
        return None
