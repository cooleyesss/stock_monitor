# -*- coding: utf-8 -*-
"""隔日正T腿开盘出场(T+1已解禁, rollover已清today_bought)
昨买腿注入今日台账(2026-11-10): 否则今日总览把隔日T当"多卖未回补", 隔日利润进不了今日金额"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY, base
from ttrade import account


@REGISTRY.register
class CarryExit(Strategy):
    name, label, order = "carry_exit", "隔日T开盘出场", 20

    def evaluate(self, ctx):
        leg_c = ctx.state.setdefault("v3_carry", {}).get(ctx.code)
        if not (leg_c and leg_c.get("date") != ctx.td):
            return []
        qty = base.std_lot(min(leg_c.get("qty", 0), ctx.shares))
        if qty < config.LOT_MIN:
            return [Action("CARRY_SKIP", note=f"隔日T腿{leg_c.get('qty')}股可卖不足, 顺延至下轮",
                           leg=leg_c)]
        exit_px = (ctx.td_bars[0]["open"]
                   if ctx.td_bars and ctx.td_bars[0].get("open") else ctx.p)
        return [Action("CARRY_EXIT", side="SELL", qty=qty, price=exit_px,
                       note=f"隔日T出场(昨买{account.fmt_price(leg_c['price'])})",
                       leg=leg_c)]

    def execute(self, ctx, actions):
        for a in actions:
            leg_c = a.extra["leg"]
            ctx.state.setdefault("v3_carry", {}).pop(ctx.code, None)   # 先摘除防出场失败后重复进入
            if a.kind == "CARRY_SKIP":
                print(f"[v3] {ctx.name} 隔日T腿{leg_c.get('qty')}股可卖不足, 顺延至下轮")
                continue
            rec = base.do_sell(ctx.state, ctx.code, ctx.name, a.qty, a.price,
                               note=a.note, tags="v3隔日T", dry=ctx.dry)
            if rec:
                rec["yday_buy"] = leg_c["price"]   # 昨买价: 日报T腿配对明细用(隔日独立配对)
                ctx.traded = True
                account.inject_carry_buy(ctx.state, ctx.code, rec["qty"],
                                         leg_c["price"], ctx.dry)
                base.notify_carry_exit(ctx.state, ctx.code, ctx.name, ctx.q,
                                       rec, leg_c, ctx.dry)
