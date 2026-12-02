# -*- coding: utf-8 -*-
"""六因子选股(冻结内核, 只包装不改): 硬过滤 -> 趋势内回调门槛 -> z-score打分(v3五因子/v5+行业分位) -> TopK
内核实现全部在 quant/picker.py(v3于2026-10-20回测定版, v5打分2026-11-19定版), 本插件只做插件化封装"""
from core.strategy import Action, Strategy
from quant import picker
from quant.strategies import REGISTRY


@REGISTRY.register
class Pick(Strategy):
    name, label, order = "pick", "六因子选股(冻结内核)", 25

    @staticmethod
    def run_select(ctx):
        """全市场扫描选股(耗时: 逐候选取日K); 不写任何状态"""
        return picker.select(deadline=None)

    def evaluate(self, ctx):
        res = self.run_select(ctx)
        out = []
        for p in res.get("picks", []):
            out.append(Action("PICK", note=f"{p['name']}({p['code']}) 综合分{p.get('score')} "
                                           f"动量{p.get('mom', 0) * 100:+.1f}% "
                                           f"板块[{p.get('board_name', '')}]"))
        if not out:
            out.append(Action("PICK", note=res.get("note") or "本轮无入选"
                               or f"候选{res.get('cand_n')}只, 过门槛{len(res.get('passing', []))}只"))
        return out

    def execute(self, ctx, actions):
        ctx.scan = self.run_select(ctx)
