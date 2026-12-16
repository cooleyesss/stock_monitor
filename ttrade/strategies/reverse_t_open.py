# -*- coding: utf-8 -*-
"""反T开腿(卖昨仓): 高抛区 或 VWAP上乖离≥V3_VWAP_DEV且5分钟收阳
  + 滞涨形态且(触密集区上沿 或 乖离≥V3_STALL_DEV)也开腿(涨不动先卖; V3_CHIP_STALL_EN=False时无效)
  + 盘中急拉高抛(ctx.spike, 来自spike_sell) — 平开弃做日急拉破例兑现(豁免flat/ML保上行)
限制: 尾盘闸后不开 / 单活跃腿(未闭合不开新腿) / 日上限V3_MAX_SELL / T+1可卖与T量≥1手 / 开腿冷却"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY, base
from ttrade import account


def _hot(ctx):
    """反T触发条件(急拉/高抛区/VWAP乖离/滞涨); 写回ctx.hot供未成交原因诊断"""
    hot = ("sell_low" in ctx.plan and ctx.p >= ctx.plan["sell_low"]) or ctx.spike
    if not hot and ctx.vwap and ctx.bars5:
        hot = (ctx.dev >= config.V3_VWAP_DEV and ctx.bull)
    stall_hot = (not hot and ctx.chip_en and ctx.stall and not (ctx.ib and ctx.inside)
                 and (ctx.upper or (ctx.vwap and ctx.dev >= config.V3_STALL_DEV)))
    if stall_hot:
        hot = True
    ctx.hot, ctx.stall_hot = hot, stall_hot
    return hot, stall_hot


@REGISTRY.register
class ReverseTOpen(Strategy):
    name, label, order = "reverse_t_open", "反T开腿", 60

    def evaluate(self, ctx):
        hot, stall_hot = _hot(ctx)
        env = ctx.env
        if not (hot and not ctx.late and not ctx.eod
                and (not env["flat"] or ctx.spike)
                and (not (ctx.mlp == 1 and config.V3_ML_BLOCK_RT) or ctx.spike)  # 急拉豁免ML保上行
                and not (ctx.ib and ctx.inside)              # 密集区内部禁做(默认关)
                and (not ctx.leg or ctx.leg.get("qty", 0) <= 0)     # 单活跃腿: 未闭合不开新腿
                and ctx.n_legs < config.V3_MAX_SELL
                and ctx.avail >= config.LOT_MIN and ctx.lot >= config.LOT_MIN
                and ctx.is_cool("sell")):
            return []
        # 小仓位票(占总资产<阈值): 卖半仓 + 单档回补(不分三层仓); 大仓位票保持1/3仓+三档网格
        # 单腿T量倍数(2026-12-13): 2.0 -> 大仓位1/3×2=2/3、小仓位1/2×2=满仓(受底仓保护截断)
        half = ctx.pos_ratio < config.V3_HALF_POS_THRESHOLD
        mult = getattr(config, "V3_LOT_MULT", 1.0)
        qty = base.std_lot((ctx.shares // 2 if half else ctx.lot) * mult)
        qty = min(qty, ctx.avail)
        # 底仓保护(2026-12-13): 非盈利票至少留 开盘持仓×V3_BASE_KEEP; 盈利票豁免
        base_keep = getattr(config, "V3_BASE_KEEP", 0.0)
        if base_keep > 0:
            cost = (ctx.pos or {}).get("cost")
            prof = bool(getattr(config, "V3_PROFIT_FREE", True)
                        and cost and ctx.p > cost)
            if not prof:
                bq = (ctx.env or {}).get("base_qty") or ctx.shares
                qty = min(qty, max(ctx.avail - base.std_lot(bq * base_keep), 0))
        if qty < config.LOT_MIN:
            return []                                # 底仓已锁住/无可卖量
        return [Action("SELL", side="SELL", qty=qty, price=ctx.p,
                       spike=ctx.spike, stall_hot=stall_hot, half=half)]

    @staticmethod
    def note(ctx, spike, stall_hot, levels, half):
        plan = "半仓单档回补" if half else "网格回补计划"
        if spike:
            head_note = (f"反T卖出(急拉高抛: 峰顶{account.fmt_price(ctx.peak)}回落"
                         f"{ctx.spike_back:.1f}%兑现[{ctx.regime.get('phase') or 'range'}]; ")
        elif stall_hot:
            head_note = "反T卖出(滞涨/密集区上沿兑现; "
        else:
            head_note = "反T卖出("
        return head_note + f"{plan}: {levels})"

    def execute(self, ctx, actions):
        a = actions[0]
        qty = a.qty
        half = bool(a.extra.get("half"))
        grid_k = (config.V3_GRID_K[0],) if half else config.V3_GRID_K   # 小仓位单档 / 大仓位三档
        levels = " / ".join(account.fmt_price(ctx.p - k * ctx.env["sprd"])
                            for k in grid_k)
        rec = base.do_sell(ctx.state, ctx.code, ctx.name, qty, ctx.p,
                           note=self.note(ctx, a.extra["spike"],
                                          a.extra["stall_hot"], levels, half),
                           tags="v3反T卖", dry=ctx.dry)
        if rec or ctx.dry:                               # dry也建腿(便于观察后续回补计划)
            ctx.traded = True
            ctx.state.setdefault("v3_spike_peak", {}).pop(ctx.code, None)   # 卖出后重置峰顶
            reason_parts = []
            if a.extra.get("spike"):
                reason_parts.append(f"急拉高抛(峰顶回落{ctx.spike_back:.1f}%)")
            elif a.extra.get("stall_hot"):
                reason_parts.append("滞涨/密集区上沿兑现")
            else:
                if "sell_low" in ctx.plan and ctx.p >= ctx.plan["sell_low"]:
                    reason_parts.append(f"高抛区到位({account.fmt_price(ctx.plan['sell_low'])}~{account.fmt_price(ctx.plan['sell_high'])})")
                if ctx.vwap and ctx.dev >= config.V3_VWAP_DEV:
                    reason_parts.append(f"VWAP上乖离{ctx.dev * 100:+.1f}%")
            if half:
                reason_parts.append(f"小仓位半仓单档(占总资产{ctx.pos_ratio * 100:.1f}%<{config.V3_HALF_POS_THRESHOLD * 100:.0f}%)")
            if ctx.env.get("gap") is not None:
                reason_parts.append(f"竞价gap{ctx.env['gap'] * 100:+.2f}%")
            if ctx.mlp == 1:
                reason_parts.append("ML预测涨(急拉豁免反T)")
            open_reason = " | ".join(reason_parts) if reason_parts else "反T卖出(标准触发)"
            ctx.leg = {"date": ctx.td, "name": ctx.name, "sell_price": ctx.p,
                       "qty": qty, "qty0": qty,
                       "fills": [False] * len(grid_k), "grid_n": len(grid_k),
                       "grid_k": list(grid_k), "half": half,
                       "n_legs": ctx.n_legs + 1,
                       "open_time": ctx.now.strftime("%H:%M:%S"),
                       "open_reason": open_reason}
            ctx.state.setdefault("v3_legs", {})[ctx.code] = ctx.leg
            ctx.state.setdefault("v3_last_open", {})[f"{ctx.code}|sell"] = \
                ctx.now.strftime("%H:%M:%S")
            print(f"[v3反T] {ctx.name} 卖出{qty}股@{account.fmt_price(ctx.p)} "
                  f"开腿(n_legs={ctx.leg['n_legs']}, {'半仓单档' if half else '三档网格'}) "
                  f"回补目标[{levels}]")
            base.notify_sell_open(ctx.state, ctx.code, ctx.name, ctx.q,
                                  ctx.leg, ctx.env, ctx.dry)
