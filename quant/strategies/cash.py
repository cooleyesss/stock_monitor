# -*- coding: utf-8 -*-
"""资金归集(逐字迁自quant/engine.py): 清仓子账户现金归集入选股池
"""



def _sweep_cash(state):
    """清仓子账户现金归集入选股池(守护: 带未成交BUY挂单的不归集,
    防止日K缺失当天买入资金被误归集导致次日买入取消)"""
    for code, a in state["accounts"].items():
        if a["sh"] == 0 and a["cash"] > 0 and not a.get("pending"):
            state["pool_cash"] = state.get("pool_cash", 0.0) + a["cash"]
            a["cash"] = 0.0


# ================= 插件封装 =================
from core.strategy import Action, Strategy  # noqa: E402
from quant.strategies import REGISTRY  # noqa: E402


@REGISTRY.register
class Cash(Strategy):
    name, label, order = "cash", "资金归集", 10

    def sweep(self, ctx):
        _sweep_cash(ctx.state)

    def evaluate(self, ctx):
        cs = [c for c, a in ctx.state["accounts"].items()
              if a["sh"] == 0 and a["cash"] > 0 and not a.get("pending")]
        return [Action("SWEEP_CASH", note=f"归集{len(cs)}个空仓子账户现金入池: {cs}")] if cs else []

    def execute(self, ctx, actions):
        self.sweep(ctx)
