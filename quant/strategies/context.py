# -*- coding: utf-8 -*-
"""quant日频引擎上下文: 一次收盘后运行的输入与各阶段共享的结果槽位
输入(只读): state / dry / now / 指数日K与交易日历 / K线参数
结果槽位(各阶段插件写入, 后续阶段与日报读取):
  fills 本次成交 / last_closes 最新收盘 / bars_map 各股日K / rep_date 报告日 /
  sel 选股结果(None=非调仓日) / scan 前置扫描结果(好机会旁路复用) / obs 观察池快照
用法: python run_strategy.py quant <插件名> [--date 2026-12-02] 可单独评估任一插件(不落账)"""


class Ctx:
    def __init__(self, state, dry, now, idx_bars=None, cal=None, klt=101, lmt=120):
        self.state, self.dry, self.now = state, dry, now
        self.idx_bars, self.cal = idx_bars or [], cal or []
        self.idx_cl, self.idx_last = [], ""
        self.klt, self.lmt = klt, lmt
        self.rep_date = None
        self.theme = None                     # 主线判定结果(common/theme.refresh, THEME_EN时)
        self.sel = self.scan = self.obs = None
        self.fills, self.last_closes, self.rep_dates = [], {}, []
        self.bars_map, self.stale = {}, []

    def advance_all(self):
        """逐子账户推进到最新日K(昨日信号->今日成交->收盘生成次日信号), 由引擎在指数日K就绪后调用"""
        from common import quotes
        from quant.strategies.entry import _advance, _drop_forming_bar
        state, dry, now = self.state, self.dry, self.now
        for code in sorted(list(state["accounts"])):
            acct = state["accounts"][code]
            try:
                bars = quotes.fetch_kline_bars(code, klt=self.klt, lmt=self.lmt)
            except Exception as e:
                print(f"[量化] {acct['name']}({code}) 日K获取失败: {e}")
                continue
            bars = _drop_forming_bar(bars, now)
            if not bars:
                continue
            self.bars_map[code] = bars
            self.last_closes[code] = bars[-1]["close"]
            acct["px"] = bars[-1]["close"]          # 最近一次收盘价(节点故障时估值回退用)
            mkt_cl = self.idx_cl if (self.idx_cl and len(self.idx_cl) == len(bars)
                                     and self.idx_last == bars[-1]["dt"][:10]) else None
            d = _advance(state, acct, code, bars, self.fills, dry, mkt_cl=mkt_cl)
            self.rep_dates.append(d or acct.get("last_date") or bars[-1]["dt"][:10])
