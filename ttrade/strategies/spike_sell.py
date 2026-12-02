# -*- coding: utf-8 -*-
"""盘中急拉高抛·两段式(2026-12-02回测定版: pct7+低点拉升6%+回落确认1.5%)
第一段: 当日涨幅≥V3_SPIKE_PCT 或 现价相对当日低点拉升≥V3_SPIKE_LOW_PULL -> 记当日峰顶(日内最高)
第二段: 峰顶回落≥V3_SPIKE_BACK%(随大盘多日形态phase取V3_SPIKE_BACK_BY_PHASE)才卖(回落确认)
        —— 单边上涨日峰顶持续抬升不卖(防卖飞)
豁免: 无T区计划 / 平开弃做(flat) / ML预测涨禁反T(分钟级异尺度)
本插件只做峰顶跟踪与回落确认(结果写ctx.spike供反T开腿读取), 实际卖出由reverse_t_open执行
(dev/脉冲通道经21日窗口回测为负贡献, 已弃用)"""
from core.strategy import Action, Strategy
from ttrade import config_ttrade as config
from ttrade.strategies import REGISTRY
from ttrade import account


@REGISTRY.register
class SpikeSell(Strategy):
    name, label, order = "spike_sell", "盘中急拉高抛", 10

    def enabled(self, ctx):
        return bool(getattr(config, "V3_SPIKE_SELL_EN", False))

    def evaluate(self, ctx):
        st, code, q, p = ctx.state, ctx.code, ctx.q, ctx.p
        peak_st = st.setdefault("v3_spike_peak", {})
        peak = peak_st.get(code) or 0.0
        if not ctx.late and not ctx.eod:
            _hi = q.get("high") or 0
            if peak > 0 and _hi >= peak:
                peak_st[code] = peak = _hi                 # 峰顶持续抬升(日内最高)
            elif peak <= 0:
                _lo = q.get("low") or 0
                if ((q.get("pct") is not None
                     and q["pct"] >= config.V3_SPIKE_PCT)
                        or (_lo > 0 and p / _lo - 1
                            >= config.V3_SPIKE_LOW_PULL / 100.0)):
                    peak_st[code] = peak = _hi or p       # 首次命中记峰顶
        ctx.spike_back = config.V3_SPIKE_BACK_BY_PHASE.get(
            ctx.regime.get("phase") or "range", config.V3_SPIKE_BACK)
        ctx.peak = peak
        ctx.spike = bool(peak > 0 and not ctx.late and not ctx.eod
                         and (peak - p) / peak >= ctx.spike_back / 100.0)  # 回落确认
        if not ctx.spike:
            return []
        return [Action("SPIKE", side="SELL",
                       note=f"急拉高抛: 峰顶{account.fmt_price(peak)}回落"
                            f"{(peak - p) / peak * 100:.2f}%≥{ctx.spike_back:.1f}%"
                            f"[{ctx.regime.get('phase') or 'range'}]")]

    def execute(self, ctx, actions):
        pass    # 卖出并入reverse_t_open(急拉按触发价卖, 其成交后重置峰顶)
