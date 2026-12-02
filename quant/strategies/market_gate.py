# -*- coding: utf-8 -*-
"""新开仓大盘门控(逐字迁自quant/engine.py): 五态regime5(common/market.py)或MA20二值(回退模式)
"""
import config_quant as config
from common import market


def _mkt_gate(idx_bars, rep_date):
    """v3大盘门控: 五态引擎(common/market.regime5_gate, 2026-11-24)或MA20二值(回退模式)
    五态: STRONG/STABILIZE/RECOVERY放行新开仓, WEAK/OVERSOLD拦截(回测286日
    +224% vs 基线+134%, MDD同-16.2%, 详见common/market.py文件头);
    PICK_V3_GATE_REGIME5=False或引擎异常时回退MA20口径(与bt_quant_v3同源);
    数据缺失放行(fail-open); v3关闭或门控停用时恒放行(返回空说明文字)"""
    if not config.PICK_V3_EN or not config.PICK_V3_GATE_MA:
        return True, ""
    if getattr(config, "PICK_V3_GATE_REGIME5", False):
        try:
            return market.regime5_gate(idx_bars, rep_date)   # 公共大盘诊断(五态门控)
        except Exception as e:
            print("[量化] 五态门控异常, 回退MA20门控:", e)
    w = config.PICK_V3_GATE_MA
    bars = [b for b in (idx_bars or []) if b["dt"][:10] <= (rep_date or "9999-99-99")]
    if len(bars) < w:
        return True, f"指数日K不足{len(bars)}根, 门控放行"
    cl = [b["close"] for b in bars]
    ma = sum(cl[-w:]) / w
    ok = cl[-1] > ma
    return ok, f"上证收{cl[-1]:.2f}{'>' if ok else '≤'}MA{w}({ma:.2f})"


# ================= 插件封装 =================
from core.strategy import Action, Strategy  # noqa: E402
from quant.strategies import REGISTRY  # noqa: E402


@REGISTRY.register
class MarketGate(Strategy):
    name, label, order = "market_gate", "新开仓大盘门控", 20

    def evaluate(self, ctx):
        ok, txt = _mkt_gate(ctx.idx_bars, ctx.rep_date)
        return [Action("GATE", note=txt or "门控停用, 放行", ok=ok)]

    def execute(self, ctx, actions):
        pass        # 门控只给结论; 是否建仓由rebalance在建仓时读取
