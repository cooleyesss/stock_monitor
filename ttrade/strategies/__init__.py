# -*- coding: utf-8 -*-
"""ttrade策略插件注册表: 各插件模块在本包导入时完成登记(按执行顺序排列导入)"""
from core.registry import Registry  # noqa: F401

REGISTRY = Registry("ttrade")

from . import (  # noqa: E402,F401  (导入即注册; 顺序=编排器调用顺序)
    spike_sell,        # 急拉峰顶跟踪+回落确认(写ctx.spike, 卖出并入反T开腿)
    carry_exit,        # 隔日正T腿开盘出场
    stop_alert,        # 止损线告警
    grid_rebuy,        # 网格回补
    eod_fallback,      # 收盘兜底闭合
    reverse_t_open,    # 反T开腿(高抛区/VWAP乖离/滞涨/急拉)
    t_buy_open,        # 正T开腿(超跌企稳, 隔日出场)
    jobs,              # 定时任务类: 做T计划生成/午间重估/ML方向指导/新闻雷达
)
