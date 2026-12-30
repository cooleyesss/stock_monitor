# -*- coding: utf-8 -*-
"""T侧做T策略回测器: 5分钟K线重放, 旧策略(现行区间+止损) vs 新策略(反T编排+网格回补)
用法: python bt_ttrade.py [--codes 603169,...] [--shares 603169:14700,...]
                        [--m5 2400] [--chip] [--sweep]
数据: 5分钟K(尽量拉长, 2400根≈32+交易日) + 日K(前一日BOLL20/ATR14/MA20基准)
口径: T+1约束(当日买入不可卖)与实盘一致; 配对=当日FIFO(反T先卖后买/正T跨日出场)
     正T腿T+1当日不可卖 -> 次日开盘出场(隔日T, 如实计提隔夜风险)
新增(2026-11-11): --chip 启用筹码密集区+滞涨因子(与实盘ttrade_v3镜像),
     --sweep 扫参网格(密集区累计阈值/滞涨根数/滞涨乖离/下沿支撑乖离/内部禁做),
     以"当前v3(chip off)"为基线, 输出净盈亏/胜率/夏普对比, 参数达标后写回config。
新增(2026-11-13): --ml 启用SVM周频方向闸门(lab机器学习实验移植):
     每股每周用当周之前的2年日线重训SVM, 预测"5个交易日后收盘更高?";
     预测跌(0)时禁正T买入腿(不接飞刀) / 预测涨(1)时可选禁反T卖出腿(保上行);
     --ml-sweep 扫闸门组合(禁正T/禁回补/禁反T), 基线仍为当前v3, 追求净盈亏最大化。
"""
import argparse
import datetime
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, r"d:\trae_projects\stock_monitor")
import numpy as np
from sklearn import svm as _svm

from common import quotes, fees
from ttrade import config_ttrade as config
from ttrade import chip as chip_mod

FEE_BUY, FEE_SELL = fees.buy_fee, fees.sell_fee
DAILY_CACHE = {}
ZONE_CACHE = {}          # (code, date, pct, days, float_mult) -> 密集区{lo,hi}


# ---------------- 日线技术基准(BOLL20/ATR14/MA20, 与tplan_gen四因子同源) ----------------
def daily_base(code, end_date):
    key = (code, end_date)
    if key in DAILY_CACHE:
        return DAILY_CACHE[key]
    bars = quotes.fetch_kline_bars(code, 101, 200)   # 200根: 筹码密集区需60+历史
    bars = [b for b in bars if b["dt"][:10] < end_date]
    if len(bars) < 21:
        DAILY_CACHE[key] = None
        return None
    closes = [b["close"] for b in bars[-20:]]
    ma20 = sum(closes) / 20
    sd = (sum((c - ma20) ** 2 for c in closes) / 20) ** 0.5
    trs = []
    for i in range(-14, 0):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs) / 14
    base = {"boll_lo": ma20 - 2 * sd, "boll_mid": ma20, "atr": atr,
            "ma20": ma20, "prev_close": bars[-1]["close"], "past": bars}
    DAILY_CACHE[key] = base
    return base


def daily_zone(code, end_date, pct, days, float_mult):
    """当日筹码密集区(缓存key含参数, 供扫参)"""
    key = (code, end_date, pct, days, float_mult)
    if key in ZONE_CACHE:
        return ZONE_CACHE[key]
    base = daily_base(code, end_date)
    z = chip_mod.chip_zone(base["past"], pct=pct, days=days,
                           float_mult=float_mult) if base else None
    ZONE_CACHE[key] = z
    return z


def plan_prices(base, anchor=None):
    """按tplan_gen因子A公式算当日低吸/高抛/止损/价差(与实盘t_plan同源)
    2026-12-07 现价锚定: 锚=当日竞价价(回测用当日开盘价), 缺省用昨收;
    BOLL只做方向过滤(弱势高抛贴价/低吸加深, 跌破下轨低吸置空);
    低吸置空时 lo2 置0(=永不触发)供旧回测路径的数值比较使用"""
    atr = base["atr"]
    anchor = anchor or base["prev_close"]
    bn, bf = config.TP_BUY_NEAR, config.TP_BUY_FAR
    sn, sf = config.TP_SELL_NEAR, config.TP_SELL_FAR
    if anchor < base["boll_mid"]:
        bn, bf = bn + config.TP_WEAK_BUY_ADD, bf + config.TP_WEAK_BUY_ADD
        sn, sf = sn * config.TP_WEAK_SELL_CUT, sf * config.TP_WEAK_SELL_CUT
    lo2 = anchor - bf * atr
    blocked = anchor < base["boll_lo"] - config.TP_BREAK_ATR * atr
    return {"lo2": 0.0 if blocked else anchor - bn * atr,   # 低吸触发上限
            "hi1": anchor + sn * atr,                     # 高抛触发下限
            "stop": lo2 - config.TP_STOP_A * atr,
            "sprd": max(0.15, config.TP_SPRD_A * atr)}


def plan_levels(base, anchor=None, zone=None, near_a=None, far_a=None):
    """价位驱动区间(2026-12-13): 支撑/压力位+筹码密集区 -> v3 plan价位
    与实盘 ttrade/levels.py 同源; 价位缺失回退ATR档(plan_prices)。
    lo2/hi1/stop/sprd 字段名沿用回测口径, 供旧策略与v3共用"""
    from ttrade import levels as lv_mod
    anchor = anchor or base["prev_close"]
    lv = lv_mod.daily_levels(base["past"], zone)
    p = lv_mod.plan(anchor, base["atr"], lv, near_a=near_a, far_a=far_a)
    if not p:
        return plan_prices(base, anchor)
    return {"lo2": p["buy_high"] or 0.0, "hi1": p["sell_low"],
            "stop": p["stop_loss"], "sprd": p["min_spread"],
            "buy_low": p["buy_low"], "sell_high": p["sell_high"]}


def lot_of(shares):
    return max(int(shares * config.LOT_RATIO // 100) * 100, 0)


def std_lot(qty):
    return max(int(qty // 100) * 100, 0)


# ---------------- SVM周频方向闸门(2026-11-13, lab机器学习实验移植) ----------------
# 数据: D:\trae_projects\_bt_tmp\ml_daily_cache.json(2年日线); 只用回测日之前的数据,
# 严格无未来函数; 每股每ISO周重训一次(扩张窗口walk-forward), 全局参数不逐股调参。
# 两种取预测方式:
#   ml_pred      每日预测(模型每周重训, 特征滚动到昨日) —— 旧"闸门"档用
#   ml_week_pred 每周一次固定预测(周一开市前用截至上周五的数据预测,
#                预测区间=本周5个交易日, 全周固定) —— "方向指导"档用(2026-11-13)
ML_DAILY = r"D:\trae_projects\_bt_tmp\ml_daily_cache.json"
_ML = {"daily": None, "models": {}, "week_pred": {}}


def _ml_feats(bars, i, n=15):
    """截至第i根(含)的n根日K -> 7因子(与用户原脚本一致)"""
    w = bars[i - n + 1:i + 1]
    close = [b["close"] for b in w]
    high = [b["high"] for b in w]
    low = [b["low"] for b in w]
    vol = [b["vol"] for b in w]
    mean = lambda xs: sum(xs) / len(xs)
    return [close[-1] / mean(close),
            vol[-1] / (mean(vol) or 1.0),
            high[-1] / mean(high),
            low[-1] / mean(low),
            float(vol[-1]),
            close[-1] / close[0],
            float(np.std(close))]


def _ml_train(hist):
    """在hist(严格历史)上训练SVM; 样本i取[14, len-6], 标签close[i+5]>close[i]"""
    if len(hist) < 30:
        return None
    xs, ys = [], []
    for i in range(14, len(hist) - 5):
        xs.append(_ml_feats(hist, i))
        ys.append(1 if hist[i + 5]["close"] > hist[i]["close"] else 0)
    if len(xs) < 10 or len(set(ys)) < 2:
        return None
    try:                      # 全局参数(扫优结论): C=0.5, rbf, gamma=auto, 不标准化
        return _svm.SVC(C=0.5, kernel="rbf", gamma="auto").fit(
            np.array(xs), ys)
    except Exception:
        return None


def _ml_predict(clf, hist):
    if clf is None or len(hist) < 15:
        return None
    x = np.array([_ml_feats(hist, len(hist) - 1)])
    try:
        return int(clf.predict(x)[0])
    except Exception:
        return None


def _ml_daily(code):
    if _ML["daily"] is None:
        if not os.path.exists(ML_DAILY):
            return []
        _ML["daily"] = json.load(open(ML_DAILY, encoding="utf-8"))["data"]
    return (_ML["daily"].get(code) or {}).get("bars") or []


def ml_pred(code, d):
    """(code, d)的每日SVM预测: 1=预测5个交易日后涨 / 0=预测跌 / None=数据不足
    模型每周重训(缓存), 特征每日滚动到昨日收盘 —— 只用历史"""
    hist = [b for b in _ml_daily(code) if b["dt"] < d]
    wk = datetime.date.fromisoformat(d).isocalendar()[:2]
    key = (code, wk)
    clf = _ML["models"].get(key)
    if clf is None:
        clf = _ML["models"][key] = _ml_train(hist)
    return _ml_predict(clf, hist)


def ml_week_pred(code, d):
    """(code, d)所在ISO周的方向指导(预测区间=本周5个交易日):
    周一开市前用"截至上周五收盘"的日线训练并预测一次, 全周固定使用同一预测;
    预测涨=本周以正T为主(先买后卖) / 预测跌=本周以反T为主(先卖后买)"""
    iso = datetime.date.fromisoformat(d).isocalendar()
    monday = str(datetime.date.fromisocalendar(iso[0], iso[1], 1))  # 本周一
    key = (code, iso[:2])
    if key in _ML["week_pred"]:
        return _ML["week_pred"][key]
    hist = [b for b in _ml_daily(code) if b["dt"] < monday]   # 严格只用周一之前
    clf = _ml_train(hist)
    p = _ml_predict(clf, hist)
    _ML["week_pred"][key] = p
    return p


class BtAcct:
    """回测子账户(单股): T+1口径与实盘一致"""

    def __init__(self, code, name, shares, cash):
        self.code, self.name = code, name
        self.shares = shares
        self.yd = shares                  # 昨仓(T+1可卖)
        self.today_buy = 0
        self.cash = cash
        self.trades = []
        self.stop_cleared = False

    def buy(self, dt, qty, price, tag=""):
        qty = std_lot(qty)
        while qty > 0 and self.cash < qty * price + FEE_BUY(qty * price, self.code):
            qty -= 100
        if qty <= 0:
            return None
        amt = qty * price
        fee = FEE_BUY(amt, self.code)
        self.cash -= amt + fee
        self.shares += qty
        self.today_buy += qty
        self.trades.append({"dt": dt, "side": "buy", "qty": qty,
                            "price": price, "fee": fee, "tag": tag})
        return qty

    def sell(self, dt, qty, price, tag="", t1=True):
        qty = std_lot(qty)
        avail = self.shares - self.today_buy if t1 else self.shares
        qty = min(qty, std_lot(avail))
        if qty <= 0:
            return None
        amt = qty * price
        fee = FEE_SELL(amt, self.code)
        self.cash += amt - fee
        self.shares -= qty
        self.trades.append({"dt": dt, "side": "sell", "qty": qty,
                            "price": price, "fee": fee, "tag": tag})
        return qty

    def clear_stop(self, dt, price):
        qty = std_lot(self.shares - self.today_buy)   # 止损豁免T+1(卖昨仓)
        if qty <= 0:
            return
        self.sell(dt, qty, price, "stop", t1=True)
        self.stop_cleared = True

    def eod(self):
        self.yd = self.shares
        self.today_buy = 0


def fifo_pairs(trades):
    """当日FIFO配对(同实盘account.fifo_pairs语义, 止损腿不入配对)"""
    queues, pairs = {}, []
    for t in trades:
        if t["side"] == "stop" or t.get("tag") == "新正T":
            continue                    # 正T为隔日腿, 不与当日反T回补混配
        if t.get("yday_buy") and t.get("tag", "").startswith("新隔日T"):
            pnl = t["qty"] * (t["price"] - t["yday_buy"]) \
                  - t["fee"] - t.get("yday_fee", 0.0)
            pairs.append({"pnl": pnl, "tag": t["tag"], "dt": t["dt"]})
            continue
        fps = t["fee"] / t["qty"] if t["qty"] else 0
        leg = {"qty": t["qty"], "price": t["price"], "fps": fps,
               "tag": t["tag"], "dt": t["dt"]}
        opp = "sell" if t["side"] == "buy" else "buy"
        oq = queues.setdefault(opp, [])
        q = queues.setdefault(t["side"], [])
        left = t["qty"]
        while left > 0 and oq:
            h = oq[0]
            m = min(left, h["qty"])
            b, s = (h, leg) if t["side"] == "sell" else (leg, h)
            pnl = m * (s["price"] - b["price"]) - (b["fps"] + s["fps"]) * m
            pairs.append({"pnl": pnl, "tag": t["tag"] or h["tag"], "dt": t["dt"]})
            h["qty"] -= m
            left -= m
            if h["qty"] <= 0:
                oq.pop(0)
        if left > 0:
            leg["qty"] = left
            q.append(leg)
    return pairs


def hhmm(bar):
    return bar["dt"][11:16]


def minutes(t):
    return int(t[:2]) * 60 + int(t[3:])


# ---------------- 旧策略: 区间触发+止损清仓(现行规则忠实复刻) ----------------
def run_old(acct, bars, plan):
    n_buy = n_sell = 0
    last = {"buy": None, "sell": None}
    vols = []
    gap_deep = None
    for i, b in enumerate(bars):
        t = hhmm(b)
        vols.append(b["vol"])
        ref = sum(vols[-9:-1]) / max(len(vols[-9:-1]), 1)
        # 止损: 跌破止损线清仓(跳空深穿≥1%挂到14:50收盘确认)
        if not acct.stop_cleared:
            if gap_deep is None:
                gap_deep = bars[0]["open"] <= plan["stop"] * (1 - config.ST_GAP_PCT / 100)
            if b["low"] <= plan["stop"] and (not gap_deep or t >= config.ST_GAP_CONFIRM):
                acct.clear_stop(b["dt"], min(b["open"], plan["stop"]))
                continue
        if acct.stop_cleared:
            continue
        cool = lambda side: (last[side] is None
                             or minutes(t) - last[side] >= config.T_COOLDOWN_MIN)
        # 低吸: 触低吸上限即限价买入 + 缩量或停留豁免
        if (n_buy < config.T_MAX_PER_DAY and b["low"] <= plan["lo2"]
                and cool("buy")):
            vr = b["vol"] / ref if ref else 9
            if vr <= (config.T_BUY_VR_MAX or 1.2) or i >= 8:
                q = acct.buy(b["dt"], lot_of(acct.shares), plan["lo2"], "旧低吸")
                if q:
                    n_buy += 1
                    last["buy"] = minutes(t)
        # 高抛: 触高抛下限即限价卖出 + 放量, T+1只卖昨仓
        if (n_sell < config.T_MAX_PER_DAY and b["high"] >= plan["hi1"]
                and cool("sell")):
            vr = b["vol"] / ref if ref else 0
            if vr >= 1.2:
                q = acct.sell(b["dt"], min(lot_of(acct.shares), acct.yd),
                              plan["hi1"], "旧高抛")
                if q:
                    n_sell += 1
                    last["sell"] = minutes(t)


# ---------------- 新策略: 反T编排+网格回补+环境过滤+收盘兜底 ----------------
GRID_K = (0.5, 1.0, 1.5)      # 回补网格: 卖价下方0.5/1.0/1.5×间距, 各接1/3
VWAP_DEV = 0.02               # 高抛VWAP乖离阈值 / 正T深乖离阈值(取负)
GAP_FLAT = 0.01               # 平开区间(±1%内当日不做T)


def lunch_shift(plan, atr, am_bars, lot):
    """午盘重预测回测版(2026-11-23, 与实盘ttrade/lunch.py同源):
    上午形态 → down: hi1下移(反弹即卖)+下午禁正T(不接飞刀, v3的one_way_dn
    只看竞价gap, lunch用上午实际走势确认); v_recover: 正T乖离门槛放宽
    (探底回升日回踩VWAP附近即买点, -2%太苛刻); up: 低吸区上移防回落;
    涨势日hi1不上移(下午冲高兑现概率60~71%); 返回(新plan, pm_lot, shape)"""
    from ttrade import lunch
    shape, info = lunch.classify(am_bars)
    if shape is None or not atr or atr <= 0:
        return plan, None, None
    p2 = dict(plan)
    if shape == "down":
        p2["hi1"] = round(plan["hi1"] - atr * lunch._DOWN_SELL_SHIFT, 3)
    pm_lot = lunch.pm_lot(lot, shape, False)
    return p2, pm_lot, shape


def run_new(acct, bars, plan, yd_close, ma20, chip_en=False, zone=None,
            stall_n=2, stall_dev=0.012, support_dev=0.015, edge=0.006,
            inside_block=False, ml=None, lunch_en=False, atr=None,
            spike_cfg=None, rules=None, hist=None):
    """返回当日正T腿(隔日出场, 由外层跨日处理)
    rules(2026-12-08 隔离实验开关, None=现行v3, 各键缺省关闭时与现行逐笔一致):
      flat_mode="off" 取消平开弃做(反T+正T都放开) / "pt_only" 平开日只放开反T
      strong_block=True 强势股禁反T(近3日涨幅>20%或连续2日涨停, hist=截至昨日的日K)
      up_stop=k 反T腿上行止损(现价≥卖价+k×网格间距即买回, 之后当日不再开反T)
      no_limit_sell=True 急拉近涨停不卖(距涨停<0.5%)
      spike_half=True 急拉高抛分批(当日首笔急拉只卖半量)
      base_keep=1/3 底仓保护(非盈利票至少留开盘持仓×此值) / profit_free=True 盈利票豁免
      cost_map={code:成本} 盈利判定基准 / lot_mult=2 单腿T量倍数(2=2/3仓)
    chip_en=True时镜像实盘ttrade_v3筹码密集区+滞涨三接入点:
      ①上沿/滞涨开反T ②下沿支撑放宽正T ③密集区内部不开新腿(inside_block可关)
    ml=SVM周频方向闸门(2026-11-13): {"pred": 1涨/0跌/None,
      "block_buy": None/"pt"(只禁正T)/"all"(正T+回补都禁), "block_sell": bool};
      预测跌->禁买入类开腿(不接飞刀); 预测涨->可选禁反T卖出腿(保上行); 兜底永不闸
    lunch_en(2026-11-23)=午盘重预测: 11:30后按上午形态平移hi1/缩放下午T量
      (与实盘11:31 ttrade/lunch.py同源, 见lunch_shift)"""
    if ml and ml.get("mode") == "guide":      # 方向指导模式: 周频预测定本周T主方向
        p = ml.get("pred")
        ml = {"pred": p,
              "block_buy": "all" if p == 0 else None,   # 跌周: 禁买入类开腿(反T为主)
              "block_sell": bool(p == 1),               # 涨周: 禁反T(正T为主)
              "boost_buy": bool(ml.get("boost") and p == 1)}  # 涨周正T腿上限1->2
    gap = bars[0]["open"] / yd_close - 1
    weak = yd_close < ma20                       # 前一日收MA20下=弱势股
    one_way_dn = gap <= -0.02 or (weak and gap <= 0)     # 单边下跌日: 禁正T
    flat = abs(gap) < GAP_FLAT                   # 平开日: 不开新腿(研究: 平开放弃)
    rules = rules or {}
    if rules.get("flat_mode") == "off":
        flat = False
    # 2026-12-23 实验钩子: 涨跌状态闸门(rules["state_gate"]=fn(code, day)->state, 无未来函数)
    _sg = rules.get("state_gate")
    _st = _sg(acct.code, bars[0]["dt"][:10]) if _sg else None
    st_block_buy = bool(_st and _st in (rules.get("block_buy_states") or ()))
    st_block_sell = bool(_st and _st in (rules.get("block_sell_states") or ()))
    st_block_rebuy = bool(_st and _st in (rules.get("block_rebuy_states") or ()))
    strong = False
    if rules.get("strong_block") and hist and len(hist) >= 4:
        cl = [x["close"] for x in hist]           # 截至昨日收盘
        lim = 0.195 if acct.code[:2] in ("30", "68") else 0.095   # 涨停判定线
        strong = (cl[-1] / cl[-4] - 1 > 0.20
                  or (cl[-1] / cl[-2] - 1 >= lim and cl[-2] / cl[-3] - 1 >= lim))
    # 2026-12-28 实验钩子: 超跌禁反T(rules["oversold_block"]=x, 近3日涨幅≤-x当日不开反T;
    # hist=截至昨日日K, 无未来函数; rules["os_allow_spike"]=True 时急拉高抛腿豁免)
    oversold = False
    _ob = rules.get("oversold_block")
    if _ob is not None and hist and len(hist) >= 4:
        _oc = [x["close"] for x in hist]
        oversold = _oc[-1] / _oc[-4] - 1 <= -float(_ob)
    stopped_up = False                            # 上行止损已触发: 当日不再开反T
    base_qty = acct.shares                        # 当日开盘持仓(底仓保护基数)
    base_keep = rules.get("base_keep", 0.0)
    profit_free = rules.get("profit_free", False)
    cost = (rules.get("cost_map") or {}).get(acct.code)
    n_spike_sold = 0                              # 当日急拉卖出笔数(分批用)
    sprd = max(plan["sprd"] * 0.75, yd_close * 0.012)    # 网格间距≥1.2%
    z_hi = zone["hi"] if (chip_en and zone) else None
    z_lo = zone["lo"] if (chip_en and zone) else None
    sold = []                                    # 未回补卖出腿{price,qty,fills}
    bought = []                                  # 正T腿(隔日出)
    n_sell = n_buy = 0
    vw_pv = vw_v = 0.0
    lows = []
    spike_peak = 0.0                              # 急拉两段式(2026-12-02): 当日峰顶
    lunched = False                              # 午盘重预测是否已触发
    am_bq = am_sq = 0                            # 上午(≤11:30)已成交买/卖股数
    pm_lot = None                                # 午盘调整后的T量(None=未调整)
    pm_shape = None                              # 午盘形态(None=数据不足/未触发)
    pm_block_pt = False                          # down形态: 下午禁正T
    pm_dev_need = None                           # v_recover形态: 正T门槛放宽值
    # 2026-12-28 实验钩子: rules["bar_min"]=1 时bars为1分钟K; 信号窗口(VWAP乖离以外的
    # 滞涨/企稳/收阳)按5分钟聚合计算(镜像生产ctx.bars5=agg_bars(1分钟,5)), 成交按1分钟
    _bar1 = (rules or {}).get("bar_min") == 1
    b5, lows5 = [], []
    for i, b in enumerate(bars):
        t = hhmm(b)
        px = b["close"]
        _lf = (rules or {}).get("live_plan_fn")
        if callable(_lf):
            _np = _lf(px)
            if _np:
                plan = _np                 # 实时档位覆盖(当前价格基准)
        if _bar1:
            if i % 5 == 0:
                b5.append({"dt": b["dt"], "open": b["open"], "high": b["high"],
                           "low": b["low"], "close": px, "vol": b["vol"],
                           "amount": b.get("amount", 0.0)})
            else:
                _g = b5[-1]
                _g.update(high=max(_g["high"], b["high"]), low=min(_g["low"], b["low"]),
                          close=px, vol=_g["vol"] + b["vol"],
                          amount=_g["amount"] + b.get("amount", 0.0))
            lows5.append(b5[-1]["low"])
        _oc = (b5[-1]["close"] > b5[-1]["open"]) if _bar1 else (b["close"] > b["open"])
        # ── 午盘重预测(2026-11-23): 11:30后首根bar, 按上午形态调hi1/正T门槛 ──
        if lunch_en and not lunched and t > "11:30":
            lunched = True
            from ttrade import lunch as _lunch
            am = [x for x in (b5[:-1] if _bar1 else bars[:i])
                  if hhmm(x) <= "11:30"]
            plan, pm_lot, pm_shape = lunch_shift(plan, atr, am,
                                                 lot_of(acct.shares))
            pm_block_pt = bool(pm_shape == "down"
                               and _lunch._V3_PT_BLOCK_DOWN)
            pm_dev_need = (_lunch._V3_PT_DEV_VR
                           if pm_shape == "v_recover" else None)
            if pm_shape:
                cn = {"up": "单边上涨", "v_recover": "探底回升",
                      "down": "单边下跌", "flat": "窄幅震荡"}[pm_shape]
                extra = " 下午禁正T" if pm_block_pt else (
                    " 正T门槛放宽" if pm_dev_need else "")
                print(f"    [午盘] {b['dt'][:10]} {acct.name}: {cn}"
                      f" hi1→{plan['hi1']:.2f}{extra}")
        vw_pv += px * b["vol"]; vw_v += b["vol"]
        vwap = vw_pv / vw_v if vw_v else px
        late = t >= "14:40"                      # 14:40后不开新腿(只兜底平仓)
        dev = px / vwap - 1 if vw_v else 0.0
        upper = bool(z_hi and px >= z_hi * (1 - edge))    # 触密集区上沿
        lower = bool(z_lo and px <= z_lo * (1 + edge))    # 触密集区下沿
        inside = bool(z_lo and z_hi
                      and z_lo * (1 + edge) < px < z_hi * (1 - edge))
        # ①高抛腿(反T卖出, 任何环境可卖): 高抛区 或 VWAP上乖离≥2%收阳
        #   新增: 滞涨形态(近n根5分钟高点不再抬高+最新收阴)且(触上沿 或 乖离≥stall_dev)
        #   ML闸门: 预测5日后涨(1)且block_sell -> 不开新卖出腿(持有等涨)
        #   新增(2026-12-02): 盘中急拉高抛·两段式(镜像实盘ttrade_v3三通道):
        #     第一段: 当日涨幅≥pct / VWAP乖离≥dev / N根脉冲≥min_pct 任一命中 -> 记当日峰顶
        #     第二段: 峰顶回落≥back%才卖(回落确认) — 单边上涨日峰顶持续抬高不卖,
        #     冲高回落日卖在顶部附近; 豁免flat平开弃做与ML预测涨禁反T(分钟级异尺度)
        _sp = spike_cfg or {}
        if spike_cfg and spike_peak > 0 and px >= spike_peak:
            spike_peak = b["high"]                      # 峰顶持续抬升(单边上涨)
        elif spike_cfg and spike_peak <= 0 and not late:
            # 三通道: 当日涨幅 / 相对当日低点拉升(低开高走冲高回落, 2026-12-02场景) / 脉冲
            day_low = min(x["low"] for x in bars[:i + 1])
            _ch = (px / yd_close - 1 >= _sp.get("pct", 7.0) / 100.0
                   or px / day_low - 1 >= _sp.get("low_pull", 7.5) / 100.0
                   or (i >= _sp.get("bars", 4)
                       and px / bars[i - _sp.get("bars", 4)]["open"] - 1
                       >= _sp.get("min_pct", 99.0) / 100.0))
            if _ch:
                spike_peak = b["high"]                  # 首次命中: 开始记峰顶
        spike = bool(spike_cfg and spike_peak > 0 and not late
                     and (spike_peak - px) / spike_peak
                     >= _sp.get("back", 1.5) / 100.0)   # 回落确认
        near_limit = bool(rules.get("no_limit_sell") and yd_close
                          and px >= yd_close * (1 + (0.195 if acct.code[:2] in ("30", "68")
                                                     else 0.095) - 0.005))
        if (not late and (not flat or spike or rules.get("flat_mode"))
                and not (st_block_sell and not spike) and n_sell < 2
                and acct.yd >= 100 and not strong and not stopped_up
                and not (oversold and not (spike and rules.get("os_allow_spike")))
                and not (near_limit and spike)
                and not (chip_en and inside_block and inside)
                and (not (ml and ml.get("block_sell")
                          and ml.get("pred") == 1) or spike)):
            hot = (((b["high"] >= plan["hi1"]) and not plan.get("_reanchor"))
                   or spike
                   or (dev >= VWAP_DEV and _oc))
            _bs = b5 if _bar1 else bars
            if not hot and chip_en and len(_bs) >= 2 * stall_n:
                rec_bars = _bs[-stall_n:]
                pri_bars = _bs[-2 * stall_n:-stall_n]
                if (max(x["high"] for x in rec_bars)
                        < max(x["high"] for x in pri_bars)
                        and not _oc):
                    hot = bool(upper or dev >= stall_dev)
            if hot:
                price = px if spike else max(plan["hi1"], px)  # 急拉按触发价卖(保守)
                lot_base = pm_lot or lot_of(acct.shares)
                sqty = (lot_base if pm_lot else
                        std_lot(lot_base * rules.get("lot_mult", 1.0)))
                sqty = min(sqty, acct.yd)
                # 2026-12-24 实验钩子: 按VWAP上乖离动态调整反T卖出量(默认关闭)
                _rtfn = rules.get("rt_lot_fn")
                if _rtfn:
                    confirmed = spike or b["close"] < b["open"]
                    sqty = min(_rtfn(dev, sqty, confirmed), acct.yd)
                if spike and rules.get("spike_half") and n_spike_sold == 0 \
                        and sqty >= 200:
                    sqty = std_lot(sqty // 2)       # 分批: 首笔急拉只卖半量
                if base_keep > 0 and not (profit_free and cost and px > cost):
                    protect = std_lot(int(base_qty * base_keep))
                    sqty = min(sqty, max(int(acct.shares - acct.today_buy)
                                         - protect, 0))   # 底仓保护: 非盈利票留底仓
                q = acct.sell(b["dt"], sqty, price, "新反T卖")
                if q:
                    n_sell += 1
                    if spike:
                        n_spike_sold += 1
                    spike_peak = 0.0               # 卖出后重置峰顶(新急拉周期可再触发)
                    if t <= "11:30":
                        am_sq += q
                    sold.append({"price": price, "qty": q,
                                 "fills": [False] * 3})
        # ①b上行止损(实验): 现价≥卖价+k×间距 -> 剩余腿现价买回(不受ML回补闸限制)
        if rules.get("up_stop") and not stopped_up:
            for leg in sold:
                if leg["qty"] > 0 and px >= leg["price"] + rules["up_stop"] * sprd:
                    if acct.buy(b["dt"], leg["qty"], px, "新上行止损"):
                        leg["qty"] = 0
                        stopped_up = True
                        spike_peak = 0.0
        # ②网格回补(核心动作): 未回补卖出腿分3档接回
        #   ML闸门: 预测跌(0)且block_buy="all" -> 回补也暂停(腿交由收盘兜底闭合)
        if not (ml and ml.get("pred") == 0 and ml.get("block_buy") == "all") \
                and not st_block_rebuy:
            for leg in sold:
                if leg["qty"] <= 0:
                    continue
                per = max(std_lot(leg["qty"] // 3), 100) \
                    if leg["qty"] >= 300 else leg["qty"]
                for gi, k in enumerate(GRID_K):
                    if leg["fills"][gi] or leg["qty"] <= 0:
                        continue
                    target = leg["price"] - k * sprd
                    if b["low"] <= target:
                        q = acct.buy(b["dt"], min(per, leg["qty"]), target,
                                     f"新回补{gi + 1}")
                        if q:
                            leg["qty"] -= q
                            leg["fills"][gi] = True
        # ③正T(超跌反弹确认): 非单边下跌/平开日, VWAP深乖离+企稳收阳
        #   新增: 触密集区下沿=强支撑, 乖离门槛放宽(VWAP_DEV -> support_dev)
        #   ML闸门: 预测跌(0)且block_buy -> 禁正T买入腿(不接飞刀)
        #   午盘重预测(2026-11-23): 上午确认单边下跌 -> 下午禁正T(不接飞刀,
        #   v3的one_way_dn只看竞价gap); 探底回升 -> 门槛放宽至support_dev
        #   (回踩VWAP附近即买点, -2%深乖离在V型反转日下午难再出现)
        (lows5 if _bar1 else lows).append(b["low"])
        dev_need = support_dev if (chip_en and lower) else VWAP_DEV
        if pm_dev_need is not None:
            dev_need = min(dev_need, pm_dev_need)
        n_buy_max = 2 if (ml and ml.get("boost_buy")) else 1
        if (not late and not flat and not one_way_dn and not st_block_buy
                and not rules.get("no_pt")          # 择机出场模式下未平仓不再开新腿
                and n_buy < n_buy_max
                and not pm_block_pt
                and not (chip_en and inside_block and inside)
                and not (ml and ml.get("pred") == 0 and ml.get("block_buy"))
                and vwap and px / vwap - 1 <= -dev_need
                and ((lambda _l: len(_l) < 6 or min(_l[-3:]) >= min(_l[-6:-3]))(lows5 if _bar1 else lows))
                and _oc):
            # 2026-12-24 实验钩子: 超跌深度动态加正T量(rules["pt_lot_fn"]=fn(dev, base_lot)->lot)
            _lot = pm_lot or lot_of(acct.shares)
            _ptfn = rules.get("pt_lot_fn")
            if _ptfn:
                _lot = _ptfn(px / vwap - 1, _lot)
            q = acct.buy(b["dt"], _lot, px, "新正T")
            if q:
                n_buy += 1
                if t <= "11:30":
                    am_bq += q
                bought.append({"price": px, "qty": q,
                               "fee": acct.trades[-1]["fee"]})
        # ④收盘兜底(反T闭合纪律): 14:45未回补卖出腿按现价买回
        if t >= "14:45":
            for leg in sold:
                if leg["qty"] > 0:
                    q = acct.buy(b["dt"], leg["qty"], px, "新兜底")
                    if q:
                        leg["qty"] = 0
    return [pos for pos in bought if pos["qty"] > 0]


def load_data(codes, m5_lmt=2400):
    """拉5分钟K(尽量长)并切出完整交易日; 各策略共享同份数据
    东财熔断时腾讯仅~7天, 天数不足用新浪源补1000根(≈21交易日)"""
    data = {}
    for c in codes:
        m5 = quotes.fetch_kline_bars(c, 5, m5_lmt) or []

        def _days(bars):
            cnt = defaultdict(int)
            for b in bars:
                cnt[b["dt"][:10]] += 1
            return sorted(d for d, n in cnt.items() if n >= 20)[1:]

        days = _days(m5)
        if len(days) < 15:
            try:
                m5s = quotes._fetch_kline_bars_sina(c, 5, 1000) or []
                ds = _days(m5s)
                if len(ds) > len(days):
                    m5, days = m5s, ds
            except Exception:
                pass
        data[c] = {"m5": m5, "days": days}
    return data


def run_backtest(codes, shares_map, cash0=57010.07, m5_lmt=2400,
                 chip_cfg=None, data=None, run_old_too=True, ml_cfg=None,
                 lunch_en=False, spike_cfg=None, rules=None, levels_cfg=None,
                 pt_hold_cfg=None):
    """rules: 实验规则开关(见run_new; None=现行)
    chip_cfg: {pct, days, float_mult, stall_n, stall_dev, support_dev,
    edge, inside_block}; None=当前v3基线(不启用筹码/滞涨)
    ml_cfg(2026-11-13): {block_buy: None/"pt"/"all", block_sell: bool};
    None=不启用SVM方向闸门
    lunch_en(2026-11-23): 午盘重预测开关(仅NEW策略生效)
    spike_cfg(2026-12-02): {pct, dev, min_pct, bars} 盘中急拉高抛;
    None=不启用(基线)
    levels_cfg(2026-12-13): {near_a, far_a, chip} 支撑/压力+筹码密集区驱动区间;
    None=沿用t_plan纯ATR锚定(基线)"""
    data = data or load_data(codes, m5_lmt)
    all_days = sorted(set().union(*[set(d["days"]) for d in data.values()]))
    # 大盘多日形态逐日回放(2026-12-02): 上证日K截至前一日(无未来函数), phase驱动急拉back
    try:
        idx_dk = quotes.fetch_kline_bars(config.REGIME_INDEX_ALIAS, 101, 300) or []
    except Exception:
        idx_dk = []

    def _phase_of(d):
        if len(idx_dk) < 20:
            return "range"
        hist = [b for b in idx_dk if b["dt"][:10] < d][-20:]     # 截至 d 前一日
        if len(hist) < 20:
            return "range"
        cl = [float(b["close"]) for b in hist]
        ret10 = cl[-1] / cl[-10] - 1
        hi20, lo20 = max(cl), min(cl)
        lo_idx = cl.index(lo20)
        dist_from_lo = len(cl) - 1 - lo_idx
        rebound = cl[-1] / lo20 - 1
        if ret10 >= 0.05:
            return "uptrend"
        if ret10 <= -0.05:
            return "downtrend"
        if (3 <= dist_from_lo <= 10 and rebound >= 0.03):
            return "rebound"
        return "range"
    names = {"603169": "兰石重装", "600557": "康缘药业", "300207": "欣旺达",
             "600480": "凌云股份", "300455": "航天智装", "600879": "航天电子",
             "002009": "天奇股份", "600803": "新奥股份"}
    res = {"OLD": defaultdict(list), "NEW": defaultdict(list)}
    detail = {"OLD": [], "NEW": []}
    carry = {}                                     # 新策略隔日正T腿
    stopped = {"OLD": set(), "NEW": set()}
    for d in all_days:
        _ph = _phase_of(d)
        spike_d = None
        if spike_cfg:
            spike_d = dict(spike_cfg)
            spike_d["back"] = config.V3_SPIKE_BACK_BY_PHASE.get(
                _ph, spike_cfg.get("back", config.V3_SPIKE_BACK))
            spike_d["phase"] = _ph
        for c in codes:
            cd = data[c]
            if d not in cd["days"] or shares_map[c] <= 0:
                continue
            bars = [b for b in cd["m5"] if b["dt"][:10] == d]
            base = daily_base(c, d)
            if not base:
                continue
            plan = plan_prices(base, bars[0]["open"] if bars else None)
            if levels_cfg:
                lz = None
                if levels_cfg.get("chip"):
                    lz = daily_zone(c, d, config.V3_CHIP_PCT,
                                    config.V3_CHIP_DAYS,
                                    config.V3_CHIP_FLOAT_MULT)
                plan = plan_levels(base, bars[0]["open"] if bars else None,
                                   lz, levels_cfg.get("near_a"),
                                   levels_cfg.get("far_a"))
            sh = shares_map[c]
            nm = names.get(c, c)
            # ---- OLD ----
            if run_old_too and c not in stopped["OLD"]:
                a1 = BtAcct(c, nm, sh, cash0)
                run_old(a1, bars, plan)
                for p in fifo_pairs(a1.trades):
                    res["OLD"][d].append(p)
                detail["OLD"] += [(d, c, nm, a1.trades, a1.stop_cleared)]
                if a1.stop_cleared:
                    stopped["OLD"].add(c)
            # ---- NEW ----
            if c not in stopped["NEW"]:
                pos = carry.get(c) if pt_hold_cfg else carry.pop(c, None)
                cash = cash0
                if pos:                            # 昨买占用现金, 今晨持仓含隔日T腿
                    cash -= pos["qty"] * pos["price"] + pos.get("fee", 0.0)
                a2 = BtAcct(c, nm, sh + (pos["qty"] if pos else 0), cash)
                if pos and not pt_hold_cfg:        # 昨日正T腿: 今日开盘独立闭合
                    o = bars[0]["open"]
                    tag = "新隔日T" + ("盈" if o > pos["price"] else "亏")
                    sold_q = a2.sell(bars[0]["dt"], pos["qty"], o, tag)
                    if sold_q:
                        a2.trades[-1].update(
                            yday_buy=pos["price"],
                            yday_fee=pos.get("fee", 0.0) * sold_q / pos["qty"])
                elif pos:
                    # 2026-12-24 实验: 正T择机出场(目标价止盈/止损/时间止损)
                    # 同一根bar同时触及止损与止盈时按止损计(保守); 跳空按开盘价成交
                    entry = pos["price"]
                    tp_px = entry * (1 + pt_hold_cfg["tp"])
                    sl_px = entry * (1 - pt_hold_cfg["sl"])
                    exit_px = exit_dt = None
                    for b in bars:
                        if b["low"] <= sl_px:
                            exit_px, exit_dt = min(sl_px, b["open"]), b["dt"]
                            break
                        if b["high"] >= tp_px:
                            exit_px, exit_dt = max(tp_px, b["open"]), b["dt"]
                            break
                    held = pos.get("held", 0) + 1
                    if exit_px is None and held >= pt_hold_cfg["max_hold"]:
                        exit_px, exit_dt = bars[-1]["close"], bars[-1]["dt"]
                    if exit_px is not None:
                        tag = "新隔日T" + ("盈" if exit_px > entry else "亏")
                        sold_q = a2.sell(exit_dt, pos["qty"], exit_px, tag)
                        if sold_q:
                            a2.trades[-1].update(
                                yday_buy=entry,
                                yday_fee=pos.get("fee", 0.0) * sold_q / pos["qty"])
                        carry.pop(c, None)
                    else:
                        pos["held"] = held             # 继续持有, 当日不再开新正T
                zone = None
                if chip_cfg:
                    zone = daily_zone(c, d, chip_cfg["pct"], chip_cfg["days"],
                                      chip_cfg["float_mult"])
                d_rules = dict(rules or {})
                # 2026-12-28 实验钩子: rules["live_plan_fn"]=factory(base, zone) -> fn(px)->plan
                # 模拟实盘"按现价实时重算档位"(runner.apply_live_levels); None=开盘定一次全天不变
                if callable(d_rules.get("live_plan_fn")):
                    d_rules["live_plan_fn"] = d_rules["live_plan_fn"](base, zone)
                if pt_hold_cfg and pos:
                    d_rules["no_pt"] = True
                nb = run_new(a2, bars, plan, base["prev_close"], base["ma20"],
                              chip_en=bool(chip_cfg), zone=zone,
                              stall_n=chip_cfg["stall_n"] if chip_cfg else 2,
                              stall_dev=chip_cfg["stall_dev"] if chip_cfg else 0.012,
                              support_dev=chip_cfg["support_dev"] if chip_cfg else 0.015,
                              edge=chip_cfg["edge"] if chip_cfg else 0.006,
                              inside_block=chip_cfg["inside_block"] if chip_cfg else False,
                              atr=base["atr"], lunch_en=lunch_en,
                              spike_cfg=spike_d, rules=d_rules, hist=base["past"],
                              ml=({"pred": (ml_week_pred(c, d)
                                            if ml_cfg.get("mode") == "guide"
                                            else ml_pred(c, d)), **ml_cfg}
                                   if ml_cfg else None))
                for p in fifo_pairs(a2.trades):
                    res["NEW"][d].append(p)
                detail["NEW"] += [(d, c, nm, a2.trades, a2.stop_cleared)]
                if nb:
                    carry[c] = nb[0]
    return res, detail, all_days


def metrics(res_one, detail_one, days):
    """单策略指标: 配对数/胜率/净盈亏/费用/腿数/日盈亏夏普(含零交易日)"""
    ps = [p for d in days for p in res_one.get(d, [])]
    n, win = len(ps), sum(1 for p in ps if p["pnl"] > 0)
    pnl = sum(p["pnl"] for p in ps)
    fee = sum(t["fee"] for _, _, _, ts, _ in detail_one for t in ts)
    n_leg = sum(1 for _, _, _, ts, _ in detail_one
                for t in ts if t["side"] in ("buy", "sell"))
    by_day = {d: sum(p["pnl"] for p in res_one.get(d, [])) for d in days}
    vals = [by_day.get(d, 0.0) for d in days]
    mu = sum(vals) / len(vals) if vals else 0.0
    sd = (sum((v - mu) ** 2 for v in vals) / len(vals)) ** 0.5 if vals else 0.0
    sharpe = mu / sd if sd > 0 else 0.0
    return {"n": n, "win": win, "win_rate": win / n * 100 if n else 0.0,
            "pnl": pnl, "fee": fee, "n_leg": n_leg, "sharpe": sharpe}


def report(res, detail, days, cash0=57010.07, chip_cfg=None):
    print(f"回测区间: {days[0]} ~ {days[-1]} ({len(days)}个交易日) "
          f"底仓&现金: 统一初始快照"
          + (f" | 筹码密集区+滞涨: ON {chip_cfg}" if chip_cfg else ""))
    for tag in ("OLD", "NEW"):
        m = metrics(res[tag], detail[tag], days)
        n_stop = sum(1 for _, _, _, _, sc in detail[tag] if sc)
        if m["n"]:
            print(f"\n===== [{tag}] 配对{m['n']}对 | 已回补胜率"
                  f"{m['win_rate']:.0f}%(胜{m['win']}/亏{m['n'] - m['win']}) "
                  f"| 净盈亏{m['pnl']:+,.2f} | 费用{m['fee']:,.2f} "
                  f"| 成交腿{m['n_leg']} 止损清仓{n_stop}次 "
                  f"| 日盈亏夏普{m['sharpe']:.3f}")
        else:
            print(f"\n===== [{tag}] 无配对 | 成交腿{m['n_leg']} "
                  f"止损清仓{n_stop}次")
        by_day = defaultdict(float)
        for d in days:
            for p in res[tag].get(d, []):
                by_day[d] += p["pnl"]
        for d in sorted(by_day):
            print(f"  {d}: {by_day[d]:+,.2f}")
        for p in sorted((p for d in days for p in res[tag].get(d, [])),
                        key=lambda x: x["dt"]):
            print(f"    {p['dt']} [{p['tag']}] {p['pnl']:+,.2f}")


def sweep(codes, shares_map, cash0=57010.07, m5_lmt=2400, top=15):
    """筹码密集区+滞涨 扫参: 以当前v3(chip off)为基线, 网格寻优"""
    data = load_data(codes, m5_lmt)
    res0, det0, days = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                    chip_cfg=None, data=data, run_old_too=False)
    m0 = metrics(res0["NEW"], det0["NEW"], days)
    print(f"基线(v3现状): 配对{m0['n']}对 胜率{m0['win_rate']:.0f}% "
          f"净盈亏{m0['pnl']:+,.2f} 费用{m0['fee']:,.2f} "
          f"腿{m0['n_leg']} 夏普{m0['sharpe']:.3f}")
    rows = []
    for pct in (0.60, 0.70, 0.80):
        for stall_n in (2, 3):
            for stall_dev in (0.010, 0.012, 0.015):
                for support_dev in (0.012, 0.015, 0.020):
                    for inside_block in (True, False):
                        cfg = {"pct": pct, "days": 60, "float_mult": 60.0,
                               "stall_n": stall_n, "stall_dev": stall_dev,
                               "support_dev": support_dev, "edge": 0.006,
                               "inside_block": inside_block}
                        res, det, _ = run_backtest(
                            codes, shares_map, m5_lmt=m5_lmt, chip_cfg=cfg,
                            data=data, run_old_too=False)
                        m = metrics(res["NEW"], det["NEW"], days)
                        rows.append((cfg, m))
                        print(f"pct={pct:.2f} n={stall_n} "
                              f"sd={stall_dev:.3f} sup={support_dev:.3f} "
                              f"blk={'Y' if inside_block else 'N'}: "
                              f"配对{m['n']} 胜率{m['win_rate']:.0f}% "
                              f"净{m['pnl']:+,.2f} 夏普{m['sharpe']:.3f}",
                              flush=True)
    rows.sort(key=lambda x: (-x[1]["pnl"], -x[1]["sharpe"]))
    print(f"\n===== TOP{top} (按净盈亏, 夏普次序) =====")
    print("pct    n  stall  support blk | 配对 胜率   净盈亏    费用   腿  夏普")
    for cfg, m in rows[:top]:
        print(f"{cfg['pct']:.2f}  {cfg['stall_n']}  {cfg['stall_dev']:.3f}  "
              f"{cfg['support_dev']:.3f}   {'Y' if cfg['inside_block'] else 'N'} | "
              f"{m['n']:3d} {m['win_rate']:3.0f}% {m['pnl']:+10,.2f} "
              f"{m['fee']:8,.2f} {m['n_leg']:3d} {m['sharpe']:.3f}")
    print(f"基线:        配对{m0['n']:3d} {m0['win_rate']:3.0f}% "
          f"{m0['pnl']:+10,.2f} {m0['fee']:8,.2f} {m0['n_leg']:3d} "
          f"{m0['sharpe']:.3f}")


def sweep_ml(codes, shares_map, cash0=57010.07, m5_lmt=2400):
    """SVM方向闸门扫参(2026-11-13): 以当前v3(无ML)为基线,
    网格=预测跌时禁正T(pt)/正T+回补(all) × 预测涨时禁反T(开/关), 追净盈亏最大"""
    data = load_data(codes, m5_lmt)
    res0, det0, days = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                    chip_cfg=None, data=data, run_old_too=False)
    m0 = metrics(res0["NEW"], det0["NEW"], days)
    print(f"基线(v3现状, 无ML): 配对{m0['n']}对 胜率{m0['win_rate']:.0f}% "
          f"净盈亏{m0['pnl']:+,.2f} 费用{m0['fee']:,.2f} "
          f"腿{m0['n_leg']} 夏普{m0['sharpe']:.3f}")
    rows = []
    for block_buy in (None, "pt", "all"):
        for block_sell in (False, True):
            if block_buy is None and not block_sell:
                continue                      # 全关=基线, 不重跑
            cfg = {"block_buy": block_buy, "block_sell": block_sell}
            res, det, _ = run_backtest(
                codes, shares_map, m5_lmt=m5_lmt, chip_cfg=None, data=data,
                run_old_too=False, ml_cfg=cfg)
            m = metrics(res["NEW"], det["NEW"], days)
            rows.append((cfg, m))
            bb = {"None": "-", "pt": "禁正T", "all": "禁正T+回补"}[
                str(block_buy)]
            print(f"ML闸门[预测跌:{bb} | 预测涨{'禁反T' if block_sell else '放行'}]: "
                  f"配对{m['n']} 胜率{m['win_rate']:.0f}% "
                  f"净{m['pnl']:+,.2f} 夏普{m['sharpe']:.3f}", flush=True)
    rows.sort(key=lambda x: (-x[1]["pnl"], -x[1]["sharpe"]))
    print("\n===== ML闸门TOP(按净盈亏, 夏普次序) =====")
    print("预测跌禁买档位    预测涨禁反T | 配对 胜率   净盈亏    费用   腿  夏普")
    for cfg, m in rows:
        bb = {"None": "-", "pt": "只禁正T", "all": "正T+回补"}[str(cfg["block_buy"])]
        print(f"{bb:<10} {'是' if cfg['block_sell'] else '否':>10} | "
              f"{m['n']:3d} {m['win_rate']:3.0f}% {m['pnl']:+10,.2f} "
              f"{m['fee']:8,.2f} {m['n_leg']:3d} {m['sharpe']:.3f}")
    print(f"基线(无ML):   配对{m0['n']:3d} {m0['win_rate']:3.0f}% "
          f"{m0['pnl']:+10,.2f} {m0['fee']:8,.2f} {m0['n_leg']:3d} "
          f"{m0['sharpe']:.3f}")


def sweep_lunch(codes, shares_map, cash0=57010.07, m5_lmt=2400):
    """午盘重预测对比(2026-11-23): 当前v3基线 vs v3+午盘重预测(lunch on)
    指标: 配对数/已回补胜率/净盈亏/费用/成交腿/日盈亏夏普"""
    data = load_data(codes, m5_lmt)
    res0, det0, days = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                    chip_cfg=None, data=data, run_old_too=False)
    m0 = metrics(res0["NEW"], det0["NEW"], days)
    print(f"基线(v3现状, 无午盘重预测): 配对{m0['n']}对 胜率{m0['win_rate']:.0f}% "
          f"净盈亏{m0['pnl']:+,.2f} 费用{m0['fee']:,.2f} "
          f"腿{m0['n_leg']} 夏普{m0['sharpe']:.3f}")
    print("── 午盘重预测触发明细 ──")
    res1, det1, _ = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                  chip_cfg=None, data=data, run_old_too=False,
                                  lunch_en=True)
    m1 = metrics(res1["NEW"], det1["NEW"], days)
    print("── 对比结果 ──")
    print("策略          | 配对 胜率   净盈亏      费用    腿  夏普")
    print(f"v3基线        | {m0['n']:3d} {m0['win_rate']:3.0f}% "
          f"{m0['pnl']:+10,.2f} {m0['fee']:8,.2f} {m0['n_leg']:3d} "
          f"{m0['sharpe']:.3f}")
    print(f"v3+午盘重预测 | {m1['n']:3d} {m1['win_rate']:3.0f}% "
          f"{m1['pnl']:+10,.2f} {m1['fee']:8,.2f} {m1['n_leg']:3d} "
          f"{m1['sharpe']:.3f}")
    diff = m1["pnl"] - m0["pnl"]
    print(f"净盈亏差: {diff:+,.2f} ({'午盘重预测增益' if diff >= 0 else '午盘重预测减损'})")
    # 逐日对比(差异最大的日子)
    diffs = [(d, sum(p["pnl"] for p in res1["NEW"].get(d, []))
              - sum(p["pnl"] for p in res0["NEW"].get(d, []))) for d in days]
    diffs = [(d, v) for d, v in diffs if abs(v) > 0.01]
    if diffs:
        print("── 逐日差异(仅列出非零日) ──")
        for d, v in diffs:
            print(f"  {d}: {v:+,.2f}")


def sweep_spike(codes, shares_map, cash0=57010.07, m5_lmt=2400, grid=True):
    """盘中急拉高抛对比/扫参(2026-12-02): 基线v3 vs v3+急拉(三通道两段式)
    两段式: 三通道命中记峰顶 -> 峰顶回落≥back%才卖(back=0即立即卖)
    grid=False: 基线 vs 立即卖(back=0) vs 回落确认(back=1.0) 三组对比
    grid=True : pct×dev×脉冲×back 敏感性网格, 输出TOP榜单"""
    data = load_data(codes, m5_lmt)
    res0, det0, days = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                    chip_cfg=None, data=data, run_old_too=False)
    m0 = metrics(res0["NEW"], det0["NEW"], days)
    print(f"基线(v3现状, 无急拉): 配对{m0['n']}对 胜率{m0['win_rate']:.0f}% "
          f"净盈亏{m0['pnl']:+,.2f} 费用{m0['fee']:,.2f} "
          f"腿{m0['n_leg']} 夏普{m0['sharpe']:.3f}")
    rows = []
    combos = ([{"pct": 7.0, "dev": 3.0, "min_pct": 2.5, "bars": 4, "back": bk}
              for bk in (0.0, 1.0)] if not grid
              else [{"pct": p, "dev": d, "min_pct": m, "bars": 4, "back": bk}
                    for p in (6.0, 7.0, 8.0)
                    for d in (2.5, 3.0, 3.5)
                    for m in (2.0, 2.5, 3.0)
                    for bk in (0.5, 1.0, 1.5)])
    for cfg in combos:
        res, det, _ = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                   chip_cfg=None, data=data, run_old_too=False,
                                   spike_cfg=cfg)
        m = metrics(res["NEW"], det["NEW"], days)
        rows.append((cfg, m))
        mode = "立即卖" if cfg["back"] == 0 else f"回落{cfg['back']:.1f}%卖"
        print(f"急拉[pct≥{cfg['pct']:.0f}% dev≥{cfg['dev']:.1f}% "
              f"脉冲≥{cfg['min_pct']:.1f}% {mode}]: "
              f"配对{m['n']} 胜率{m['win_rate']:.0f}% "
              f"净{m['pnl']:+,.2f} 夏普{m['sharpe']:.3f}", flush=True)
    rows.sort(key=lambda x: (-x[1]["pnl"], -x[1]["sharpe"]))
    print(f"\n===== 急拉高抛TOP{min(10, len(rows))} (按净盈亏, 夏普次序) =====")
    print("pct  dev  脉冲 back | 配对 胜率   净盈亏    费用   腿  夏普")
    for cfg, m in rows[:10]:
        print(f"{cfg['pct']:.0f}  {cfg['dev']:.1f}  {cfg['min_pct']:.1f}  "
              f"{cfg['back']:.1f}  | "
              f"{m['n']:3d} {m['win_rate']:3.0f}% {m['pnl']:+10,.2f} "
              f"{m['fee']:8,.2f} {m['n_leg']:3d} {m['sharpe']:.3f}")
    print(f"基线:              | {m0['n']:3d} {m0['win_rate']:3.0f}% "
          f"{m0['pnl']:+10,.2f} {m0['fee']:8,.2f} {m0['n_leg']:3d} "
          f"{m0['sharpe']:.3f}")
    best = rows[0][1]["pnl"] - m0["pnl"]
    verdict = "正增量, 可采用" if best > 0 else "无正增量, 需谨慎"
    print(f"最优组净盈亏差: {best:+,.2f} ({verdict})")


# ---------------- 近N日逐日回放: 做T自动反省(2026-12-08) ----------------
REVIEW_SPIKE_PCT = 6.0      # "急拉"门槛(%): 盘中最高价较昨收涨幅


def day_stats(bars, prev_close):
    """单股单日统计(任意周期bar): 竞价gap/最高涨幅/见顶时间/最低/收盘/峰顶回落"""
    if not bars or not prev_close:
        return None
    hi_b = max(bars, key=lambda b: b["high"])
    hi, cl = hi_b["high"], bars[-1]["close"]
    return {"gap": bars[0]["open"] / prev_close - 1,
            "hi": hi / prev_close - 1, "hi_t": hhmm(hi_b),
            "lo": min(b["low"] for b in bars) / prev_close - 1,
            "close": cl / prev_close - 1, "fade": cl / hi - 1}


def _traded_days():
    """成交流水(只读) -> (有成交的{(日, 代码)}, 有卖出的{(日, 代码)})"""
    import csv
    traded, sold = set(), set()
    try:
        with open(config.TRADES_CSV, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                k = (r.get("日期"), r.get("代码"))
                traded.add(k)
                if "卖出" in (r.get("方向") or "") or "清仓" in (r.get("方向") or ""):
                    sold.add(k)
    except OSError:
        pass
    return traded, sold


def _plan_pool():
    """票池{代码: 名称}: 读内部t_plan.csv(只读); 文件缺失返回空"""
    import csv
    try:
        with open(config.T_PLAN_CSV, encoding="utf-8-sig") as f:
            return {r["代码"]: r["名称"] for r in csv.DictReader(f) if r.get("代码")}
    except OSError:
        return {}


def review_recent(codes=None, days=5):
    """近N个交易日逐日回放(只读, 不碰实盘状态), 每个股票日标记:
      spike_unsold 急拉未卖: 盘中最高价≥昨收+REVIEW_SPIKE_PCT% 且当日无卖出
      flat_idle    平开弃做: |竞价gap|<V3_GAP_FLAT 且当日无任何成交
    返回 (交易日列表, {(日, 代码): {"name", **day_stats, "kinds": [...]}}, 票池)"""
    pool = _plan_pool()
    codes = codes or [c for c in pool if len(c) == 6 and c.isdigit()]
    traded, sold = _traded_days()
    rows, all_days = {}, set()
    for c in codes:
        try:
            m5 = quotes.fetch_kline_bars(c, 5, 48 * days + 60) or []
        except Exception as e:
            print(f"[反省回放] {c} 5分钟K获取失败:", e)
            continue
        cnt = defaultdict(int)
        for b in m5:
            cnt[b["dt"][:10]] += 1
        ds = sorted(d for d, n in cnt.items() if n >= 20)[-days:]   # 只取完整交易日
        for d in ds:
            base = daily_base(c, d)
            s = day_stats([b for b in m5 if b["dt"][:10] == d],
                          base["prev_close"] if base else None)
            if not s:
                continue
            kinds = []
            if s["hi"] >= REVIEW_SPIKE_PCT / 100 and (d, c) not in sold:
                kinds.append("spike_unsold")
            if abs(s["gap"]) < config.V3_GAP_FLAT and (d, c) not in traded:
                kinds.append("flat_idle")
            if kinds:
                s.update(kinds=kinds, name=pool.get(c, c))
                rows[(d, c)] = s
        all_days.update(ds)
    return sorted(all_days), rows, pool


def review_report(days=5, codes=None):
    """近N日逐日回放文本报告: 急拉未卖出清单 + 平开弃做股票当日涨跌"""
    ds, rows, _pool = review_recent(codes, days)
    if not ds:
        print("反省回放: 无完整交易日数据")
        return
    print(f"── 近{len(ds)}个交易日逐日回放({ds[0]}~{ds[-1]}) ──")
    n_su = n_fl = n_up = 0
    for d in ds:
        su = [r for (dd, _c), r in rows.items() if dd == d and "spike_unsold" in r["kinds"]]
        fl = [r for (dd, _c), r in rows.items() if dd == d and "flat_idle" in r["kinds"]]
        up = sum(1 for r in fl if r["close"] > 0)
        n_su += len(su)
        n_fl += len(fl)
        n_up += up
        print(f"{d}: 急拉≥{REVIEW_SPIKE_PCT:.0f}%未卖出{len(su)}只 | "
              f"平开弃做{len(fl)}只(收盘上涨{up}只)")
        for r in su:
            print(f"    急拉未卖 {r['name']}: 最高{r['hi'] * 100:+.2f}%({r['hi_t']}) "
                  f"收盘{r['close'] * 100:+.2f}% 峰顶→收盘{r['fade'] * 100:+.2f}%")
        for r in fl:
            print(f"    平开弃做 {r['name']}: gap{r['gap'] * 100:+.2f}% "
                  f"最高{r['hi'] * 100:+.2f}% 最低{r['lo'] * 100:+.2f}% "
                  f"收盘{r['close'] * 100:+.2f}%")
    print(f"合计: 急拉未卖出{n_su}个股票日 | 平开弃做{n_fl}个股票日, "
          f"其中收盘上涨{n_up}个")


def sweep_levels(codes, shares_map, cash0=57010.07, m5_lmt=2400, grid=True):
    """价位驱动区间对比/扫参(2026-12-13): 基线t_plan(纯ATR锚定) vs 支撑压力位+筹码密集区
    grid=True : near_a×far_a×chip区间 敏感性网格, 输出TOP榜单
    grid=False: 只跑config默认档(LV_NEAR_A/LV_FAR_A/LV_CHIP_EN)对比
    口径: 两臂v3其余开关完全一致(chip_cfg=None), 只换区间价位来源"""
    data = load_data(codes, m5_lmt)
    res0, det0, days = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                    chip_cfg=None, data=data, run_old_too=False)
    m0 = metrics(res0["NEW"], det0["NEW"], days)
    print(f"基线(t_plan锚定): 配对{m0['n']}对 胜率{m0['win_rate']:.0f}% "
          f"净盈亏{m0['pnl']:+,.2f} 费用{m0['fee']:,.2f} "
          f"腿{m0['n_leg']} 夏普{m0['sharpe']:.3f}")
    combos = ([{"near_a": config.LV_NEAR_A, "far_a": config.LV_FAR_A,
                "chip": config.LV_CHIP_EN}] if not grid else
              [{"near_a": n, "far_a": f, "chip": ch}
               for n in (0.8, 1.0, 1.2, 1.5)
               for f in (1.6, 2.0)
               for ch in (False, True)])
    rows = []
    for cfg in combos:
        res, det, _ = run_backtest(codes, shares_map, m5_lmt=m5_lmt,
                                   chip_cfg=None, data=data, run_old_too=False,
                                   levels_cfg=cfg)
        m = metrics(res["NEW"], det["NEW"], days)
        rows.append((cfg, m))
        print(f"价位[near={cfg['near_a']:.1f}ATR far={cfg['far_a']:.1f}ATR "
              f"密集区{'Y' if cfg['chip'] else 'N'}]: 配对{m['n']} "
              f"胜率{m['win_rate']:.0f}% 净{m['pnl']:+,.2f} "
              f"腿{m['n_leg']} 夏普{m['sharpe']:.3f}", flush=True)
    rows.sort(key=lambda x: (-x[1]["pnl"], -x[1]["sharpe"]))
    print(f"\n===== 价位驱动TOP{min(10, len(rows))} (按净盈亏, 夏普次序) =====")
    print("near far 密集区 | 配对 胜率   净盈亏    费用   腿  夏普")
    for cfg, m in rows[:10]:
        print(f"{cfg['near_a']:.1f} {cfg['far_a']:.1f}   "
              f"{'Y' if cfg['chip'] else 'N'}   | {m['n']:3d} "
              f"{m['win_rate']:3.0f}% {m['pnl']:+10,.2f} "
              f"{m['fee']:8,.2f} {m['n_leg']:3d} {m['sharpe']:.3f}")
    print(f"基线:            | {m0['n']:3d} {m0['win_rate']:3.0f}% "
          f"{m0['pnl']:+10,.2f} {m0['fee']:8,.2f} {m0['n_leg']:3d} "
          f"{m0['sharpe']:.3f}")
    best = rows[0][1]["pnl"] - m0["pnl"]
    print(f"最优组净盈亏差: {best:+,.2f} "
          f"({'正增量, 可置V3_LEVELS_EN=True' if best > 0 else '无正增量, 暂不开启'})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="603169,600557,300207,600480,300455,"
                                        "600879,002009")
    ap.add_argument("--shares", default="603169:14700,600557:3600,300207:500,"
                                        "600480:8500,300455:1500,600879:2000,"
                                        "002009:900")
    ap.add_argument("--m5", type=int, default=2400,
                    help="5分钟K拉取根数(2400≈32+交易日)")
    ap.add_argument("--chip", action="store_true",
                    help="启用筹码密集区+滞涨(参数取config_ttrade)")
    ap.add_argument("--sweep", action="store_true",
                    help="扫参网格(基线vs全组合, 输出TOP榜单)")
    ap.add_argument("--ml", action="store_true",
                    help="启用SVM方向闸门(预测跌禁正T, 默认档)")
    ap.add_argument("--ml-sweep", action="store_true", dest="ml_sweep",
                    help="SVM闸门组合扫参(基线vs全组合, 输出TOP榜单)")
    ap.add_argument("--lunch", action="store_true",
                    help="午盘重预测对比(基线vs 11:31午盘重预测, 见ttrade/lunch.py)")
    ap.add_argument("--spike", action="store_true",
                    help="盘中急拉高抛对比(基线vs 三通道默认7/3.0/2.5/4根)")
    ap.add_argument("--spike-sweep", action="store_true", dest="spike_sweep",
                    help="急拉高抛三通道敏感性扫参(pct×dev×脉冲, 输出TOP榜单)")
    ap.add_argument("--review", action="store_true",
                    help="近N日逐日回放(急拉未卖出/平开弃做清单, 只读)")
    ap.add_argument("--levels", action="store_true",
                    help="价位驱动区间对比(基线t_plan vs 支撑压力位+筹码密集区)")
    ap.add_argument("--levels-sweep", action="store_true", dest="levels_sweep",
                    help="价位驱动区间扫参(near×far×密集区, 输出TOP榜单)")
    ap.add_argument("--days", type=int, default=5, help="--review 回放的交易日数")
    args = ap.parse_args()
    codes = args.codes.split(",")
    shares_map = {c: 1000 for c in codes}
    if args.shares:
        shares_map = {kv.split(":")[0]: int(kv.split(":")[1])
                      for kv in args.shares.split(",")}
    if args.review:
        review_report(days=args.days,
                      codes=args.codes.split(",") if "--codes" in sys.argv else None)
    elif args.sweep:
        sweep(codes, shares_map, m5_lmt=args.m5)
    elif args.ml_sweep:
        sweep_ml(codes, shares_map, m5_lmt=args.m5)
    elif args.lunch:
        sweep_lunch(codes, shares_map, m5_lmt=args.m5)
    elif args.spike:
        sweep_spike(codes, shares_map, m5_lmt=args.m5, grid=False)
    elif args.spike_sweep:
        sweep_spike(codes, shares_map, m5_lmt=args.m5, grid=True)
    elif args.levels:
        sweep_levels(codes, shares_map, m5_lmt=args.m5, grid=False)
    elif args.levels_sweep:
        sweep_levels(codes, shares_map, m5_lmt=args.m5, grid=True)
    else:
        chip_cfg = None
        if args.chip:
            chip_cfg = {"pct": config.V3_CHIP_PCT, "days": config.V3_CHIP_DAYS,
                        "float_mult": config.V3_CHIP_FLOAT_MULT,
                        "stall_n": config.V3_STALL_N,
                        "stall_dev": config.V3_STALL_DEV,
                        "support_dev": config.V3_SUPPORT_DEV,
                        "edge": config.V3_CHIP_EDGE,
                        "inside_block": config.V3_INSIDE_BLOCK}
        ml_cfg = {"block_buy": "pt", "block_sell": False} if args.ml else None
        res, detail, days = run_backtest(codes, shares_map, m5_lmt=args.m5,
                                         chip_cfg=chip_cfg, ml_cfg=ml_cfg)
        report(res, detail, days, chip_cfg=chip_cfg)
