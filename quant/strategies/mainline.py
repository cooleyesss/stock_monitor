# -*- coding: utf-8 -*-
"""主线优先选股(2026-12-03 用户需求: 主线确认后, 选股优先在主线中选择)
主线判定在公共层 common/theme.py(收盘后计算并落盘); 本插件只做一件事:
读取最近一次已确认的主线成分股, 给 picker.select 的结果打标并调整入选顺序。
规则:
  - 只调整"过门槛候选"内部的先后: 主线内候选排在主线外候选前面, 组内仍按多因子分从高到低;
    极端标的沉底规则不变(极端的主线内标的仍排在非极端之后); 入选TopK按此顺序重新选取
  - 门槛/打分/大盘门控/持股上限等一律不变; 主线内没有过门槛候选时, 结果与接入前完全一致
  - 主线判定收盘后更新, 次日选股生效(主线是数周级别的现象, 滞后一日无实质影响)
开关: config_common.THEME_PICK_EN(需 THEME_EN); 任一关闭或主线未确认 -> 原行为"""
import config_quant as config
from core.strategy import Action, Strategy
from common import theme
from quant import picker
from quant.strategies import REGISTRY


def apply(res, held=None, cool_dates=None, topk=None):
    """给picker.select的结果打标(in_main)并按"主线内优先"重选picks; 主线未确认时原样返回
    重选口径与picker一致: 过门槛候选中剔除持仓/冷却, 极端标的沉底, 非极端优先取TopK"""
    names, codes = theme.picks()
    if not (config.THEME_EN and config.THEME_PICK_EN and names and codes):
        return res
    held, cool_dates = set(held or ()), cool_dates or {}
    for p in res.get("passing", []):
        p["in_main"] = p["code"] in codes
    elig = [p for p in res.get("passing", []) if p["code"] not in held
            and not picker._cooling(p.get("bars"), cool_dates.get(p["code"]),
                                    config.PICK_COOLDOWN)]
    elig.sort(key=_key)
    topk = topk or config.PICK_TOPK
    res["picks"] = ([p for p in elig if not p.get("extreme")][:topk] or elig[:topk])
    res["mainline"] = names
    return res


def _key(x):
    """主线优先的排序键: 极端沉底 -> 主线内优先 -> 多因子分从高到低(无主线标记时与原排序等价)"""
    return (x.get("extreme", False), not x.get("in_main", False),
            -(x.get("score") if x.get("score") is not None else x.get("mom", 0.0)))


def select(held=None, cool_dates=None, rep_date=None):
    """picker.select的主线优先包装(quant内所有选股入口统一走这里)
    rep_date: 透传给picker做数据日期守卫(仅接受末根日K==报告日的标的)"""
    return apply(picker.select(held=held, cool_dates=cool_dates, rep_date=rep_date),
                 held, cool_dates)


@REGISTRY.register
class Mainline(Strategy):
    name, label, order = "mainline", "主线优先选股(读公共层主线判定)", 22

    @staticmethod
    def run_select(ctx):
        return select()

    def evaluate(self, ctx):
        res = self.run_select(ctx)
        ml = res.get("mainline")
        out = []
        for p in res.get("picks", []):
            out.append(Action("PICK", note=f"{p['name']}({p['code']}) 综合分{p.get('score')} "
                                           f"{'★主线内' if p.get('in_main') else '主线外'}"
                                           f" 板块[{p.get('board_name', '')}]"))
        head = (f"主线[{']、['.join(ml)}]已确认, 过门槛候选优先主线内标的; " if ml
                else "主线未确认或优先开关关闭, 选股顺序与主线无关; ")
        out.insert(0, Action("MAINLINE", note=head + f"候选{res.get('cand_n')}只"))
        return out

    def execute(self, ctx, actions):
        ctx.scan = self.run_select(ctx)
