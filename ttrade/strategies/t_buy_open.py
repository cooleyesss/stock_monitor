# -*- coding: utf-8 -*-
"""正T开腿(超跌反弹确认): 非单边下跌/平开日, VWAP深乖离+近3根5分钟不创新低+收阳, 隔日开盘出场
  + 密集区下沿=强支撑, 触下沿时乖离门槛放宽(V3_VWAP_DEV -> V3_SUPPORT_DEV)
  + 午盘重预测联动(2026-11-23, lunch 11:31写入state["lunch_shape"]):
      上午确认单边下跌 -> 下午禁正T(不接飞刀); 探底回升 -> 乖离门槛放宽"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY, base
from ttrade import account


def _dev_need(ctx):
    dev_need = config.V3_SUPPORT_DEV if (ctx.chip_en and ctx.lower) else config.V3_VWAP_DEV
    if ctx.lunch_shape == "v_recover":
        dev_need = min(dev_need, config.V3_LUNCH_PT_DEV_VR)
    return dev_need


@REGISTRY.register
class TBuyOpen(Strategy):
    name, label, order = "t_buy_open", "正T开腿", 70

    def evaluate(self, ctx):
        carry = ctx.state.setdefault("v3_carry", {})
        ctx.pt_today = bool(carry.get(ctx.code)
                            and carry[ctx.code].get("date") == ctx.td)
        env = ctx.env
        dev_need = _dev_need(ctx)
        if not ("buy_low" in ctx.plan and not ctx.late and not ctx.eod
                and not env["flat"] and not env["one_way_dn"] and not ctx.pt_today
                and not (ctx.lunch_shape == "down" and config.V3_LUNCH_PT_BLOCK_DOWN)
                and not (ctx.mlp == 0 and config.V3_ML_BLOCK_PT)   # v3: 预测跌周禁正T(不接飞刀)
                and not (ctx.ib and ctx.inside)              # 密集区内部禁做(默认关)
                and ctx.vwap and ctx.dev <= -dev_need and ctx.stable and ctx.bull
                and ctx.lot >= config.LOT_MIN and ctx.is_cool("buy")):
            return []
        return [Action("BUY", side="BUY", qty=ctx.lot, price=ctx.p,
                       note=self._note(ctx))]

    @staticmethod
    def _note(ctx):
        return (f"正T(超跌企稳: VWAP乖离{ctx.dev * 100:+.1f}%,"
                f"{'密集区下沿支撑' if (ctx.chip_en and ctx.lower) else '标准阈值'}"
                + (", 午盘探底回升放宽" if ctx.lunch_shape == "v_recover"
                   and ctx.dev > -config.V3_VWAP_DEV else "")
                + ", 隔日开盘出场)")

    def execute(self, ctx, actions):
        a = actions[0]
        rec = base.do_buy(ctx.state, ctx.code, ctx.name, ctx.lot, ctx.p,
                          note=a.note, tags="v3正T", dry=ctx.dry)
        if rec or ctx.dry:
            got = rec["qty"] if rec else ctx.lot
            ctx.traded = True
            carry = ctx.state.setdefault("v3_carry", {})
            carry[ctx.code] = {"date": ctx.td, "name": ctx.name, "price": ctx.p, "qty": got}
            ctx.state.setdefault("v3_last_open", {})[f"{ctx.code}|buy"] = \
                ctx.now.strftime("%H:%M:%S")
            print(f"[v3正T] {ctx.name} 买入{got}股@{account.fmt_price(ctx.p)} "
                  f"(乖离{ctx.dev * 100:+.1f}%), 次日开盘出场")
            base.notify_pt(ctx.state, ctx.code, ctx.name, ctx.q,
                           carry[ctx.code], ctx.dev, ctx.dry)
