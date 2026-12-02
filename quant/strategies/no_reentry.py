# -*- coding: utf-8 -*-
"""v3空仓不自动重入(2026-11-04回测重构): 入场只走调仓日选股挂单(与回测口径一致),
卖出回款当日由engine归集入选股池, 待调仓日重新分配; PICK_V3_EN=False时回退v2自动买入"""
import config_quant as config
from core import adaptive
from quant.strategies import REGISTRY


@REGISTRY.register
class NoReentry(adaptive.Rule):
    name, label, order = "no_reentry", "v3空仓不自动重入", 10

    def enabled(self, ctx):
        return bool(config.PICK_V3_EN)

    def evaluate(self, ctx):
        return adaptive.BLOCK
