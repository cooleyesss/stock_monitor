# -*- coding: utf-8 -*-
"""quant策略插件包: 进出场规则 + 日频流程各阶段
导入本包即完成两件事:
  ① 把进出场规则登记到 core.adaptive 的规则插槽(decide按顺序询问)
  ② 把全部策略登记到本包REGISTRY(run_strategy.py 可单独调用任一策略)"""
from core.registry import Registry  # noqa: F401

REGISTRY = Registry("quant")

from . import (  # noqa: E402,F401  (进出场规则: 顺序=decide询问顺序)
    exit_tier_trail,     # 阶梯移动止盈
    exit_tier_stop,      # 阶梯止损
    exit_chandelier,     # 吊灯止损(v3默认退出)
    exit_ma10,           # MA10趋势破位(v2.5退出, PICK_V3_EXIT非chand时)
    exit_replace,        # 时间成本替换(满仓时横盘持仓让位, 2026-12-15方案B)
    exit_scalp_leg,      # scalp腿止盈/止损/超时
    no_reentry,          # v3空仓不自动重入
    buy_trend,           # v2趋势站上买入
    exit_panic_fuse,     # 恐慌日保险丝(次日不接飞刀)
    buy_scalp,           # v2超跌/冰点左侧买入
)
from . import context  # noqa: F401,E402  (Ctx: 日频引擎上下文)

# 日频流程各阶段(引擎编排顺序: entry -> cash/rebalance -> pool)
from . import (  # noqa: E402,F401
    entry,               # 次日信号执行(推进子账户)
    cash,                # 资金归集
    rebalance,           # 调仓触发与建仓
    pool,                # 候选观察池
    market_gate,         # 新开仓大盘门控(建仓时由rebalance读取)
    universe,            # 扫描宇宙(行业板->成分股; picker调用)
    pick,                # 六因子选股(picker冻结内核的插件封装)
    mainline,            # 主线优先选股(读公共层common/theme.py的主线判定)
    qianlong,            # 潜龙战法选股(首板试盘→放量断板→缩量守线→A/B买点)
)

# 登记到公共决策核的规则插槽(core不import quant, 由本包主动登记; 可被实验策略覆盖/追加)
from core import adaptive  # noqa: E402

for _n in ("exit_tier_trail", "exit_tier_stop", "exit_chandelier", "exit_ma10",
           "exit_scalp_leg", "exit_replace"):
    adaptive.register(REGISTRY.get(_n), "exit")
for _n in ("no_reentry", "buy_trend", "exit_panic_fuse", "buy_scalp"):
    adaptive.register(REGISTRY.get(_n), "entry")
