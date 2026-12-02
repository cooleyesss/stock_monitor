# -*- coding: utf-8 -*-
"""quant策略公共小件: ST判定 / 特别好机会判定(逐字迁自quant/engine.py)
"""
import config_quant as config


def _is_st(name):
    """死规则(2026-10-21 用户): 一切ST股(含*ST/SST等, 名称含ST) 选股与买入均排除"""
    return "ST" in (name or "").upper()

def _is_hot(e):
    """特别好机会判定(2026-11-10 用户规则: 非常好的机会可忽略调仓日和冷却期):
    v3=候选池多因子分>=PICK_HOT_V3_SCORE; v2.5=20日动量>=PICK_HOT_MOM"""
    if config.PICK_V3_EN:
        return e.get("score") is not None and e["score"] >= config.PICK_HOT_V3_SCORE
    return e.get("mom", 0.0) >= config.PICK_HOT_MOM
