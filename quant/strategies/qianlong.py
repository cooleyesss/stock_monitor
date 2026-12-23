# -*- coding: utf-8 -*-
"""潜龙战法选股插件(2026-12-21): 低位首板试盘→放量断板不崩→缩量守线洗盘→二波主升
规则内核在 quant/qianlong.py; 本插件负责:
  ① 注册到 quant REGISTRY(name=qianlong) 供 run_strategy.py 单跑
  ② 每日候选池扫描后由 pool 插件调用, 将A/B买点信号打标"潜龙"并入池(参与调仓择优)
"""
from core.strategy import Action, Strategy
from quant import qianlong
from quant.strategies import REGISTRY


def scan_from_ctx(ctx, universe=None):
    """用上下文里的当日扫描宇宙(优先)或离线缓存宇宙执行潜龙扫描"""
    if universe is None:
        for src in (getattr(ctx, "scan", None), getattr(ctx, "sel", None)):
            if isinstance(src, dict) and src.get("universe"):
                universe = src.get("universe")
                break
    use_cache = not bool(universe)
    return qianlong.scan(getattr(ctx, "rep_date", None), ctx.state,
                         universe=universe, idx_bars=getattr(ctx, "idx_bars", None),
                         now=getattr(ctx, "now", None),
                         use_cache_universe=use_cache)


@REGISTRY.register
class Qianlong(Strategy):
    name, label, order = "qianlong", "潜龙战法选股(首板试盘→断板→守线→二波)", 26

    def enabled(self, ctx):
        import config_quant as config
        return bool(getattr(config, "QIANLONG_EN", False))

    def evaluate(self, ctx):
        res = scan_from_ctx(ctx)
        out = []
        for p in res.get("signals", []):
            out.append(Action("QIANLONG", side="BUY",
                              price=p.get("close"),
                              note=f"{p['name']}({p['code']}) {p.get('ql_signal')}号 "
                                   f"成色{p.get('ql_score')} {p.get('reason', '')}"))
        if not out:
            out.append(Action("QIANLONG", note=(
                f"本轮无潜龙买点信号; 扫描{res.get('scanned', 0)}只, "
                f"监控池{len(res.get('watch', []))}只, "
                f"大势{'OK' if res.get('mkt_ok') else '弱'}")))
        else:
            out.append(Action("QIANLONG", note=(
                f"潜龙信号{len(out)}只; 监控池{len(res.get('watch', []))}只, "
                f"大势{'OK' if res.get('mkt_ok') else '弱'}")))
        return out

    def execute(self, ctx, actions):
        pass        # 规则只读评估; 入池/打标由 pool 插件在日频流程中统一完成
