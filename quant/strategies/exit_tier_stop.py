# -*- coding: utf-8 -*-
"""阶梯止损(v2.5, 趋势腿): 按持仓最高浮盈取档(只上不下), 收盘破线清仓
与回测run_ps_stock dyn.stop_tiers逐句同构: pfh=hmax/ent-1, 取档后破线即卖
依赖exit_tier_trail先更新hmax(规则顺序保证)"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class ExitTierStop(adaptive.Rule):
    name, label, order = "exit_tier_stop", "阶梯止损", 20

    def enabled(self, ctx):
        return bool(config.DYN_STOP_EN and ctx.st["sh_tr"] and
                    (ctx.st.get("entry_px") or ctx.st.get("cost") or 0.0) > 0)

    def evaluate(self, ctx):
        st, pc, ent = ctx.st, ctx.pc, ctx.st.get("entry_px") or ctx.st.get("cost") or 0.0
        pfh = st["hmax"] / ent - 1
        for _th, _ln in config.DYN_STOP_TIERS:
            if pfh >= _th:
                if pc < ent * _ln:
                    return {"act": "SELL", "reason": "阶梯止损",
                            "level": round(ent * _ln, 4)}
                break
        return None
