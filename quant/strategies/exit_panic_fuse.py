# -*- coding: utf-8 -*-
"""恐慌日保险丝(v2.2, 空仓阶段): 暴跌(单日≤-7%)或放量长阴(量>3×5日均量且≤-4%)次日不接飞刀
只拦超跌买入, 不影响趋势买入(趋势规则在它之前询问); 命中写ctx.panic供诊断"""
from core import adaptive
from quant.strategies import REGISTRY


def _panic(ctx):
    bars, ind, j = ctx.bars, ctx.ind, ctx.j
    yret = ctx.pc / bars[j - 1]["close"] - 1
    v5a = sum(ind["vol"][j - 5:j]) / 5
    return yret <= -0.07 or (v5a > 0 and ind["vol"][j] > 3 * v5a and yret <= -0.04)


@REGISTRY.register
class ExitPanicFuse(adaptive.Rule):
    name, label, order = "exit_panic_fuse", "恐慌日保险丝", 30

    def enabled(self, ctx):
        # 与v2原实现同序: 仅在"非上升趋势且j>=20且不在止损冷却中"时才计算保险丝
        return not ctx.up_reg and ctx.j >= 20 and ctx.st["cool"] <= 0

    def evaluate(self, ctx):
        ctx.panic = _panic(ctx)
        return adaptive.BLOCK if ctx.panic else None
