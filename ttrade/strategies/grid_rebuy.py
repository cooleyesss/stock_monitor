# -*- coding: utf-8 -*-
"""网格回补(核心动作, 优先于开新腿): 未回补卖出腿分3档接回
v3: ML预测跌禁回补(不接飞刀), 未回补腿由eod_fallback尾盘兜底闭合
执行阶段按档位顺序逐档复核(实盘成交股数可能小于申请量, 影响后续档位可买量)"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY, base
from ttrade import account


def _allowed(ctx):
    return bool(ctx.leg and ctx.leg.get("qty", 0) > 0 and ctx.env["sprd"] > 0
                and not (ctx.mlp == 0 and config.V3_ML_BLOCK_GRID))


@REGISTRY.register
class GridRebuy(Strategy):
    name, label, order = "grid_rebuy", "网格回补", 40

    def evaluate(self, ctx):
        if not _allowed(ctx):
            return []
        leg, per = ctx.leg, self._per(ctx)
        grid_k = leg.get("grid_k", config.V3_GRID_K)   # 兼容旧腿(无grid_k默认三档)
        out = []
        for gi, k in enumerate(grid_k):
            if gi >= len(leg["fills"]) or leg["fills"][gi] or leg["qty"] <= 0:
                continue
            target = leg["sell_price"] - k * ctx.env["sprd"]
            if ctx.p <= target:
                out.append(Action("GRID_REBUY", side="BUY", qty=min(per, leg["qty"]),
                                  price=ctx.p, gi=gi, target=target,
                                  note=f"网格回补{gi + 1}档(目标{account.fmt_price(target)})"))
        return out

    @staticmethod
    def _per(ctx):
        leg = ctx.leg
        n = leg.get("grid_n", 3)                       # 小仓位半仓单档 n=1, 大仓位 n=3
        if n <= 1:
            return max(base.std_lot(leg["qty0"]), config.LOT_MIN)   # 单档一次接回全部
        return max(base.std_lot(leg["qty0"] // n), config.LOT_MIN) \
            if leg["qty0"] >= n * config.LOT_MIN else leg["qty0"]

    def execute(self, ctx, actions):
        if not actions or not _allowed(ctx):
            return
        leg, per = ctx.leg, self._per(ctx)
        grid_k = leg.get("grid_k", config.V3_GRID_K)
        for a in actions:
            gi = a.extra["gi"]
            if gi >= len(grid_k) or gi >= len(leg["fills"]) \
                    or leg["fills"][gi] or leg["qty"] <= 0:
                continue
            target = leg["sell_price"] - grid_k[gi] * ctx.env["sprd"]
            if ctx.p > target:
                continue
            want = min(per, leg["qty"])
            rec = base.do_buy(ctx.state, ctx.code, ctx.name, want, ctx.p,
                              note=f"网格回补{gi + 1}档(目标{account.fmt_price(target)})",
                              tags=f"v3回补{gi + 1}", dry=ctx.dry)
            if rec or ctx.dry:
                got = rec["qty"] if rec else want
                ctx.traded = True
                leg["fills"][gi] = True
                leg["qty"] = max(leg["qty"] - got, 0)
                print(f"[v3回补] {ctx.name} {gi + 1}档 {got}股@"
                      f"{account.fmt_price(ctx.p)} 剩余{leg['qty']}股未回补")
                base.notify_rebuy(ctx.state, ctx.code, ctx.name, ctx.q, leg, gi,
                                  rec or {"qty": got, "price": ctx.p},
                                  ctx.env, ctx.dry)
