# -*- coding: utf-8 -*-
"""收盘兜底(反T闭合纪律): 到V3_CLOSE_EOD未回补的卖出腿按现价全部买回"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY, base
from ttrade import account


@REGISTRY.register
class EodFallback(Strategy):
    name, label, order = "eod_fallback", "收盘兜底闭合", 50

    def evaluate(self, ctx):
        leg = ctx.leg
        if not (ctx.eod and leg and leg.get("qty", 0) > 0):
            return []
        return [Action("EOD_FALLBACK", side="BUY", qty=leg["qty"], price=ctx.p,
                       note=f"收盘兜底回补({config.V3_CLOSE_EOD}反T闭合纪律)")]

    def execute(self, ctx, actions):
        leg = ctx.leg
        for a in actions:
            rec = base.do_buy(ctx.state, ctx.code, ctx.name, leg["qty"], ctx.p,
                              note=a.note, tags="v3兜底", dry=ctx.dry)
            if rec:
                leg["qty"] = max(leg["qty"] - rec["qty"], 0)
                ctx.traded = True
                print(f"[v3兜底] {ctx.name} 买回{rec['qty']}股@"
                      f"{account.fmt_price(ctx.p)} 腿剩余{leg['qty']}股")
                base.notify_fallback(ctx.state, ctx.code, ctx.name, ctx.q,
                                     rec, leg, ctx.dry)
            elif not ctx.dry:
                print(f"[v3兜底] {ctx.name} 现金不足买不回{leg['qty']}股, 下轮重试")
