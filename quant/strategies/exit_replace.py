# -*- coding: utf-8 -*-
"""时间成本替换退出(2026-12-15 用户方案B)
rebalance 在"仓位已满 + 候选池有更强标的"时, 给最弱的横盘持仓打 replace_out 标记;
本规则读取标记 -> 卖出(次日开盘成交), 让资金回到选股池给新机会。
不平白卖出: 没有更强候选就继续持有。
"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class ExitReplace(adaptive.Rule):
    name, label, order = "exit_replace", "时间成本替换", 44

    def enabled(self, ctx):
        return bool(config.REPLACE_EN and ctx.st["sh_tr"]
                    and ctx.st.get("replace_out"))

    def evaluate(self, ctx):
        info = ctx.st.pop("replace_out", None)
        if not info:
            return None
        return {"act": "SELL", "reason": f"时间成本替换({info.get('reason', '')})"}
