# -*- coding: utf-8 -*-
"""止损线告警(仅提醒不清仓): 破线告警一次, 收复1%解除
v3的网格回补+兜底即T腿风控, 底仓不动; 需清仓保护请关STRAT_V3_EN"""
from core.strategy import Action, Strategy
from ttrade.strategies import REGISTRY, base
from ttrade import account


@REGISTRY.register
class StopAlert(Strategy):
    name, label, order = "stop_alert", "止损线告警", 30

    def evaluate(self, ctx):
        stops = ctx.plan.get("stop_loss") or []
        if not stops:
            return []
        line = max(stops)
        skey = f"{ctx.code}|v3stop"
        if ctx.p <= line:
            if skey not in ctx.state["armed"]:
                return [Action("STOP_ALERT", line=line, skey=skey,
                               note=f"{account.fmt_price(ctx.p)}破止损线"
                                    f"{account.fmt_price(line)}(仅提醒, 不清仓)")]
            return []
        if ctx.p >= line * 1.01 and skey in ctx.state["armed"]:
            ctx.state["armed"].remove(skey)        # 收复1%解除(状态复位, 无需落账)
        return []

    def execute(self, ctx, actions):
        for a in actions:
            ctx.state["armed"].append(a.extra["skey"])
            print(f"[v3止损告警] {ctx.name} {account.fmt_price(ctx.p)} 破止损线"
                  f"{account.fmt_price(a.extra['line'])}(仅提醒, 不清仓)")
            base.notify_stop_alert(ctx.state, ctx.code, ctx.name, ctx.q,
                                   a.extra["line"], ctx.dry)
