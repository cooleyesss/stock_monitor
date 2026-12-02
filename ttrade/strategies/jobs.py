# -*- coding: utf-8 -*-
"""ttrade定时任务类策略插件: 做T计划生成 / 午间重估 / ML方向指导 / 新闻雷达
这四个不是每轮信号检查, 而是按时间窗口触发的独立任务(窗口与"每日一次"仍由ttrade/runner.py调度)。
这里把它们登记为插件, 使 run_strategy.py 可以单独调用; execute直接调用各自模块, dry透传(不落账)。
模块实现未改动: tplan_gen.py / auction.py / lunch.py / ml_guide.py / news_radar.py"""
from datetime import time as dtime

from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY


class JobStrategy(Strategy):
    """定时任务插件基类: evaluate给出任务说明, execute调用对应模块"""
    order = 900
    desc = ""

    def evaluate(self, ctx):
        return [Action("JOB", note=f"{self.label}: {self.desc}")]


@REGISTRY.register
class PlanGen(JobStrategy):
    name, label = "plan_gen", "做T计划生成"
    desc = "9:26集合竞价后生成当日做T计划写入t_plan(TPLAN_GEN_EN=False时仅竞价微调)"

    def enabled(self, ctx):
        return (ctx.now.weekday() < 5
                and in_window(ctx.now, dtime(9, 25), dtime(9, 30), end_inclusive=True))

    def execute(self, ctx, actions):
        if getattr(config, "TPLAN_GEN_EN", False):
            from ttrade import tplan_gen
            tplan_gen.generate_daily_plan(now=ctx.now, dry=ctx.dry)
        else:                      # 回退: 仅竞价微调模式
            from ttrade import auction as au
            au.auto_update_tplan(now=ctx.now, dry=ctx.dry)


@REGISTRY.register
class LunchShift(JobStrategy):
    name, label = "lunch_shift", "午间重估"
    desc = "11:31按上午形态调整下午做T区间/T量并写回t_plan"

    def enabled(self, ctx):
        return (getattr(config, "LUNCH_REPREDICT_EN", True)
                and ctx.now.weekday() < 5
                and dtime(11, 30) < ctx.now.time() < dtime(13, 0))   # 与runner同口径(两端不含)

    def execute(self, ctx, actions):
        from ttrade import lunch
        lunch.repredict(ctx.state, ctx.now, ctx.dry)


@REGISTRY.register
class MlGuide(JobStrategy):
    name, label = "ml_guide", "SVM日频方向指导"
    desc = "9:00重训SVM(3个月日线+隔夜新闻分) -> 今日各持仓方向, 供v3开腿闸门读取"

    def enabled(self, ctx):
        return (ctx.now.weekday() < 5
                and in_window(ctx.now, dtime(9, 0), dtime(9, 28)))

    def execute(self, ctx, actions):
        from ttrade import ml_guide
        ml_guide.train_day(ctx.state, ctx.tplan, ctx.now, ctx.dry)


@REGISTRY.register
class NewsRadar(JobStrategy):
    name, label = "news_radar", "新闻雷达"
    desc = "8:45隔夜快讯汇总 -> LLM板块/持仓打分 -> 微信推送(只观察不交易)"

    def enabled(self, ctx):
        return (ctx.now.weekday() < 5
                and in_window(ctx.now, dtime(8, 40), dtime(9, 10)))

    def execute(self, ctx, actions):
        from ttrade import news_radar
        news_radar.morning_brief(ctx.now, ctx.state, ctx.tplan, ctx.dry)


class JobCtx:
    """定时任务上下文: state/now/dry/t_plan(与runner传入的参数一致)"""

    def __init__(self, state, now, dry=False, tplan=None):
        self.state, self.now, self.dry, self.tplan = state, now, dry, tplan or {}


def in_window(now, t_start, t_end, end_inclusive=False):
    """now的时间是否落在窗口内(与runner.py调度窗口同口径, 默认含起点不含终点)"""
    t = now.time()
    return (t_start <= t <= t_end) if end_inclusive else (t_start <= t < t_end)
