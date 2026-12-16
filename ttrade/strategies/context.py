# -*- coding: utf-8 -*-
"""ttrade单股单轮上下文: v3_check一次调用的全部输入与插件间共享量
输入区(只读): state及其positions槽位/plan/q/now/dry/regime + 由1分钟bar派生的vwap/5分钟bar/尾盘标志
共享区(插件写入, 后续插件读取): spike(急拉回落确认) / env(当日环境) / mlp(ML方向) /
  leg(当前未回补卖出腿) / hot(反T触发) / pt_today(今日已开正T) / traded(本轮是否产生T动作)
编排器按固定顺序调用插件, 顺序即依赖(见ttrade/ttrade_v3.py)"""
from ttrade import account
from ttrade import chip
from ttrade import config_ttrade as config
from common import quotes
from core import indicators
from . import base


class Ctx:
    def __init__(self, state, code, plan, q, now, dry=False, regime=None):
        self.state, self.code, self.plan, self.q = state, code, plan, q
        self.now, self.dry, self.regime = now, dry, regime or {}
        self.td = now.strftime("%Y-%m-%d")
        self.pos = state["positions"].setdefault(
            code, {"name": plan.get("name", code), "shares": 0, "cost": 0.0})
        self.name = plan.get("name") or self.pos.get("name", code)
        self.p = q["price"]
        self.shares = self.pos["shares"]
        self.lot = account.lot_of(state, code, self.shares, plan.get("t_qty"))
        # 数据获取上移(2026-12-02): 急拉判定需在"无T区计划"拦截前完成
        self.td_bars = indicators.bars_of_day(quotes.get_bars_1m(code) or [], self.td)
        self.vwap, _ = indicators.vwap(self.td_bars) if self.td_bars else (None, None)
        self.bars5 = indicators.agg_bars(self.td_bars, 5) if self.td_bars else []
        self.late = now.time() >= base.hm(config.V3_LATE_GATE)
        self.eod = now.time() >= base.hm(config.V3_CLOSE_EOD)
        self.dev = (self.p / self.vwap - 1) if self.vwap else 0.0   # 正T/通知文案用
        # 共享区
        self.spike = False            # 急拉回落确认(spike_sell写, 反T开腿读)
        self.spike_back = config.V3_SPIKE_BACK
        self.peak = 0.0
        self.mlp = None               # ML日频方向: 1涨/0跌/None无指导
        self.env = None               # 当日环境(base.env_of)
        self.leg = None               # 当前未回补卖出腿(_none=无)
        self.n_legs = 0
        self.avail = 0                # T+1可卖股数(整手)
        self.hot = False              # 反T触发条件(含急拉/滞涨)
        self.stall_hot = False
        self.pt_today = False
        self.traded = False
        # 整体仓位占比 = 本票市值 / 总资产(小仓位票决定是否走半仓单档, 见 reverse_t_open)
        self.pos_ratio = self._calc_pos_ratio()

    def _calc_pos_ratio(self):
        """本票占总资产比例(用 last_prices + 本轮现价估值); 算不出返回0"""
        try:
            prices = dict(self.state.get("last_prices") or {})
            prices[self.code] = self.p
            asset = account.total_asset(self.state, prices)
            if asset <= 0:
                return 0.0
            return (self.shares * self.p) / asset
        except Exception:
            return 0.0

    # ---- 派生信号(首次访问时计算并缓存; 纯计算无副作用) ----
    def _signals(self):
        s = getattr(self, "_sig", None)
        if s is not None:
            return s
        env = self.env
        chip_en = bool(getattr(config, "V3_CHIP_STALL_EN", False))
        z_lo, z_hi = env.get("chip_lo"), env.get("chip_hi")
        edge = config.V3_CHIP_EDGE
        upper = bool(chip_en and z_hi and self.p >= z_hi * (1 - edge))     # 触密集区上沿
        lower = bool(chip_en and z_lo and self.p <= z_lo * (1 + edge))     # 触密集区下沿
        inside = bool(chip_en and z_lo and z_hi
                      and z_lo * (1 + edge) < self.p < z_hi * (1 - edge))  # 密集区内部
        s = {"chip_en": chip_en, "upper": upper, "lower": lower, "inside": inside,
             "ib": chip_en and config.V3_INSIDE_BLOCK,     # 内部禁做(回测有害, 默认关)
             "stall": chip_en and bool(self.bars5) and chip.stall_shape(self.bars5),
             "stable": (len(self.bars5) < 6
                        or min(b["low"] for b in self.bars5[-3:])
                        >= min(b["low"] for b in self.bars5[-6:-3])),
             "bull": bool(self.bars5 and self.bars5[-1]["close"] > self.bars5[-1]["open"])}
        self._sig = s
        return s

    @property
    def chip_en(self):
        return self._signals()["chip_en"]

    @property
    def upper(self):
        return self._signals()["upper"]

    @property
    def lower(self):
        return self._signals()["lower"]

    @property
    def inside(self):
        return self._signals()["inside"]

    @property
    def ib(self):
        return self._signals()["ib"]

    @property
    def stable(self):
        return self._signals()["stable"]

    @property
    def bull(self):
        return self._signals()["bull"]

    @property
    def stall(self):
        return self._signals()["stall"]

    @property
    def lunch_shape(self):
        """午盘重预测写入的当日形态(up/v_recover/down/flat; None=未触发), 每次读取最新值"""
        return (self.state.get("lunch_shape") or {}).get(self.code)

    def load_leg(self):
        """读取当前未回补卖出腿与T+1可卖股数(隔日残留腿按无腿处理; rollover应已清)"""
        legs = self.state.setdefault("v3_legs", {})
        leg = legs.get(self.code)
        if leg and leg.get("date") != self.td:
            leg = None                                   # 隔日残留兜底(rollover应已清)
        self.leg = leg
        self.n_legs = (leg or {}).get("n_legs", 0)
        self.avail = base.std_lot(self.shares - (self.pos.get("today_bought", 0)
                                                 if config.T_PLUS_ONE else 0))

    def is_cool(self, side):
        return base.cool(self.state, self.code, side, self.now)
