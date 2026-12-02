# -*- coding: utf-8 -*-
"""做T策略v3: 编排器(2026-12-02重构为插件架构)
=========================================================================
v3 = 反T为主 + 网格回补 + 环境过滤 + 收盘兜底 + SVM日频方向指导
(基础编排 2026-10-30 用户需求回测验证, 原名v2; 2026-11-13 并入SVM方向指导升级为v3周频,
 2026-11-16 SVM改日频+新闻特征, 2026-11-17 全局v2标识统一更名为v3)

背景(数据诊断): 旧策略15个交易日61笔成交仅3对当日回补(回补率≈6%), 三大根因:
  ① T+1死锁: "先买后卖"正T的买入腿当日制度性不可卖, 48条腿挂起
  ② 低吸区接飞刀: BOLL下轨+0.1ATR就接, 止损线仅低0.5ATR, 下跌中继反复触发
  ③ 止损清仓后无任何回补通道(兰石10-30低吸5.43踩止损线5.43即典型)

v3规则(与bt_ttrade.py回测口径一致):
  ① 反T为主: 高抛卖昨仓(高抛区 或 VWAP上乖离≥2%且收阳) -> 网格分档回补
     (卖价下方0.5/1.0/1.5×间距各接1/3) -> 14:45未回补部分现价兜底闭合
  ② 环境过滤: 竞价平开±1%弃做 / 单边下跌日(gap≤-2%或弱势股低开)禁正T / 14:40后不开新腿
  ③ 正T谨慎: 仅VWAP深乖离-2% + 近3根5分钟不创新低 + 收阳 才接, 且隔日开盘出场
  ④ 止损改告警: v3的网格回补+兜底即T腿风控, 底仓不动; 需清仓保护请关STRAT_V3_EN

回测(2026-10-22~10-30, 6只持仓股): 旧4对+1,696.47(止损2次) / 新40对+3,993.76
(回补率≈80%, 零止损, 费304<494); 已知偏差: 回测窗口偏空利于反T兜底, 单边上涨市兜底会小亏。

插件架构: 每条规则是 ttrade/strategies/ 下一个独立插件(可单独调用, 见 run_strategy.py),
本文件只负责按固定顺序编排(顺序即依赖):
    spike_sell -> [无T区且无急拉则返回] -> ML方向/当日环境
    -> carry_exit -> stop_alert -> [载入当前腿] -> grid_rebuy -> eod_fallback
    -> reverse_t_open -> t_buy_open -> 未成交原因记录

状态字段: state["v3_env"](当日环境) / state["v3_legs"](未回补卖出腿) /
         state["v3_carry"](正T隔日腿, 跨日保留) / state["v3_last_open"](开腿冷却) /
         state["v3_spike_peak"](急拉峰顶) / state["v3_idle"](未成交原因)
回退: config.STRAT_V3_EN=False 即回退v1(区间+量化投票+AI守门), v3字段由rollover清理。
挂接: strategy.check_signal 顶部(STRAT_V3_EN=True时完全接管, 不与v1同日双跑)。
"""
from ttrade import config_ttrade as config
from ttrade import ml_guide
from ttrade.strategies import REGISTRY
from ttrade.strategies import base
from ttrade.strategies.context import Ctx

_ROUND_ORDER = ("carry_exit", "stop_alert")          # 载入当前腿之前
_AFTER_LEG_ORDER = ("grid_rebuy", "eod_fallback")    # 载入当前腿之后
_OPEN_ORDER = ("reverse_t_open", "t_buy_open")       # 开新腿(最后)


def _run(name, ctx):
    return REGISTRY.get(name).run(ctx)


def prepare_ctx(state, code, plan, q, now, dry=False, regime=None):
    """单股单轮的前置步骤(编排器与run_strategy.py单独调用共用):
    分钟数据派生 -> 急拉峰顶跟踪 -> 无T区且无急拉则返回None -> ML方向/当日环境"""
    ctx = Ctx(state, code, plan, q, now, dry, regime)
    _run("spike_sell", ctx)          # 急拉峰顶跟踪+回落确认(先于"无T区"拦截)
    if "sell_low" not in plan and "buy_low" not in plan and not ctx.spike:
        base.note_idle(state, code, ctx.name, "无T区计划(未生成做T区间)", now)
        return None                  # 无T区且无急拉, 无事可做
    # v3 SVM日频方向指导(2026-11-16改日频): 交易日9:00重训
    #   1=预测涨(禁反T卖, 保上行) / 0=预测跌(禁正T+禁网格回补, 反T照卖) / None=无指导
    ctx.mlp = (ml_guide.day_pred(code, ctx.td)
               if getattr(config, "V3_ML_EN", False) else None)
    ctx.env = base.env_of(state, code, plan, q, now)
    return ctx


def v3_check(state, code, plan, q, now, dry=False, regime=None):
    """v3策略单股单轮检查(编排器); 完全接管该股本轮T动作(v1逻辑不再执行)。
    单独运行某条规则: python run_strategy.py ttrade <插件名> --code <代码> [--dry]"""
    ctx = prepare_ctx(state, code, plan, q, now, dry, regime)
    if ctx is None:
        return True
    for name in _ROUND_ORDER:
        _run(name, ctx)
    ctx.load_leg()                                   # 当前未回补卖出腿 / T+1可卖股数
    for name in _AFTER_LEG_ORDER:
        _run(name, ctx)
    for name in _OPEN_ORDER:
        _run(name, ctx)
    if ctx.traded:
        state.setdefault("v3_idle", {}).pop(code, None)
    else:                                            # 未成交原因记录(零成交日日报用)
        base.note_idle(state, code, ctx.name, base.idle_why(
            state, code, plan, ctx.env, ctx.p, ctx.vwap, ctx.dev, ctx.late,
            ctx.leg, ctx.n_legs, ctx.avail, ctx.lot, now, ctx.pt_today,
            ctx.hot, ctx.stable, ctx.bull,
            chip_ctx={"inside": ctx.inside, "inside_block": ctx.ib},
            ml=ctx.mlp), now)
    return True
