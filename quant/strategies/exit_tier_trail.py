# -*- coding: utf-8 -*-
"""阶梯移动止盈(趋势腿, v2.4): 先吸收当日收盘入hmax, 再按浮盈档位带宽判定回撤清仓
与回测run_ps_stock dyn实现逐句同构: hmax=max(hmax,pc)先于trail判定"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class ExitTierTrail(adaptive.Rule):
    name, label, order = "exit_tier_trail", "阶梯移动止盈", 10

    def enabled(self, ctx):
        return bool(config.DYN_TRAIL_EN and ctx.st["sh_tr"])

    def evaluate(self, ctx):
        st, pc = ctx.st, ctx.pc
        st["hmax"] = max(st.get("hmax", 0.0), pc)       # 峰值跟踪(每根收盘吸收)
        ent = st.get("entry_px") or st.get("cost") or 0.0   # 不含费入场价优先
        pfh = (st["hmax"] / ent - 1) if ent > 0 else 0.0    # 最高浮盈(只上不下)
        for _th, _t in config.DYN_TRAIL_TIERS:
            if pfh >= _th:
                line = ent * _t                             # 成本锁利线
                if pc <= line:
                    return {"act": "SELL", "reason": "锁利%.0f%%" % ((_t - 1) * 100),
                            "level": round(line, 4)}
                break
        return None
