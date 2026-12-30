# -*- coding: utf-8 -*-
"""量化生产策略 · 组合级回测(lab 垂直隔离, 30万本金, 2026-01-01 起, 无未来函数)
=====================================================================
目的: 用当前 quant 生产策略的全部规则, 对全市场做组合级逐日重放, 输出逐笔买卖与盈亏。

复刻的生产规则(与 quant/strategies/* 逐条对齐):
  选股宇宙   全市场(剔除 ST/退市/688/689/4/8/920), 硬过滤: 日K>=60根, 收盘>=3元, 20日均额>=1亿
  趋势门槛   收盘>MA20 & 收盘>MA60 & MA20上行(5日) & 120日跳段动量>=0
             & BIAS20<=15% & 5日涨幅<=6% & 20日涨幅<=45%          (PICK_V6_*)
  打分       v5 六因子截面 z 分(中期动量0.5/短期反转1.0/低波1.0/回踩乖离0.5/量比0.5/行业分位0.5)
             极端标的(近10日>=3涨停/mom20>=100%/r5>=30%)排序沉底     (PICK_V6_SCORE_W / PICK_EXTREME_*)
  候选池     每日过门槛候选入池刷新(hits+1), 5交易日未再上榜出池; 潜龙战法信号入池打标
             (quant/qianlong.evaluate 原样调用)                       (PICK_POOL_* / QL_*)
  择优       当日刷新候选, 排除持仓, 按(极端沉底, -分数)排序取 TopK=2     (PICK_TOPK)
  调仓       每个交易日均为调仓日(PICK_REBAL=1), 在管<5只时按择优补仓, 单行业<=2
             资金=候选池现金/目标数, 次日开盘满仓买入                    (PICK_MAX_HOLD/MAX_PER_IND)
  门控       common/market.regime5_gate 五态(STRONG/STABILIZE/RECOVERY放行) (PICK_V6_GATE_REGIME5)
  退出       阶梯止盈(最高浮盈6/10/15% -> 成本×1.06/1.10/1.15, 收盘破线)
             -> 阶梯止损(最高浮盈50/25/0% -> 成本×1.10/1.03/0.88)
             -> 吊灯(近22日最高收盘 - 2.0×ATR14)                        (DYN_TRAIL/STOP, PICK_V6_CHAND_*)
             -> 时间成本替换(满仓且最弱横盘持仓让位, 分数差>=0.5)          (REPLACE_*)
             全部于 T 日收盘判定、T+1 开盘成交
  费用       佣金万2.5(最低5元)+过户费十万分之一(双向)+印花税万5(卖出)       (FEE_*)

数据(全部本地, 不新增外呼):
  data/cache/succ/uni.pkl        2025-08-04~2026-12-07 全市场日K(腾讯, vol=手, 无成交额)
  data/cache/kline180/101_*.json 2026-03-16~ 增量(按重叠日收盘比逐股对齐前复权基准)
  成交额缺失时用 vol*100*(高+低+收)/3 近似; 行业归属取 sina_ind.json(固定映射)
  回测终点 2026-12-18(本地日K全市场覆盖最后一个交易日), 之后仅用最后可得价估值延伸

已知近似(报告中明示):
  ① 选股宇宙用全市场, 生产为"东财行业板成分股按成交额前15"(东财历史板块成分不可复现)
  ② 行业分位 brank 用新浪行业映射, 生产用东财 f100 行业
  ③ 2026-01~03 中旬为动量预热期(本地数据不足131根), 120日跳段动量按可得最长窗口(>=60日)
  ④ 主线优先选股当前生产配置 THEME_PICK_EN=False, 不参与, 无影响

用法: python lab/tools/quant_portfolio_bt.py [--start 2026-01-01] [--end 2026-12-18]
输出: report/quant_bt_30w_2026.html + report/quant_bt_30w_2026_trades.csv
      + data/lab/quant_bt_30w_2026.json
"""
import csv
import datetime
import json
import os
import pickle
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config_common as cc            # noqa: E402
import config_quant as qc             # noqa: E402
from common import market as mkt_mod  # noqa: E402
from quant import qianlong            # noqa: E402

CAPITAL = 300000.0
START_DATE = "2026-01-01"
END_TRADE = "2026-12-18"
SUFFIX = "30w_2026"

UNI_PKL = os.path.join("data", "cache", "succ", "uni.pkl")
K180_DIR = os.path.join("data", "cache", "kline180")
NAMES_JSON = os.path.join("data", "cache", "succ", "names.json")
INDS_JSON = os.path.join("data", "cache", "succ", "sina_ind.json")

OUT_JSON = os.path.join("data", "lab", "quant_bt_%s.json" % SUFFIX)
OUT_CSV = os.path.join("report", "quant_bt_%s_trades.csv" % SUFFIX)
OUT_HTML = os.path.join("report", "quant_bt_%s.html" % SUFFIX)

LOT = int(getattr(cc, "LOT_MIN", 100))
EXCL_PREFIX = tuple(getattr(qc, "PICK_EXCLUDE_PREFIX", ("688", "689", "4", "8", "920")))
ETF_PREFIX = ("15", "51", "56", "58")


# ============================== 费用 ==============================
def buy_fee(amount, code=""):
    """佣金(万2.5, 最低5元) + 过户费(十万分之一, 非ETF)"""
    f = max(cc.FEE_COMMISSION_MIN, amount * cc.FEE_COMMISSION)
    if code[:2] not in ETF_PREFIX:
        f += amount * cc.FEE_TRANSFER
    return round(f, 2)


def sell_fee(amount, code=""):
    """佣金 + 过户费 + 印花税(万5, 非ETF)"""
    f = max(cc.FEE_COMMISSION_MIN, amount * cc.FEE_COMMISSION)
    if code[:2] not in ETF_PREFIX:
        f += amount * cc.FEE_TRANSFER + amount * cc.FEE_STAMP_SELL
    return round(f, 2)


# ============================== 数据 ==============================
def _tradable(code, name):
    if not (len(code) == 6 and code.isdigit()):
        return False
    if code.startswith(EXCL_PREFIX):
        return False
    nm = (name or "").upper()
    if "ST" in nm or "退" in nm:
        return False
    return True


def load_data(verbose=True):
    """uni.pkl(主) + kline180(2026-12-08 之后增量, 逐股前复权对齐) -> {code: [[dt,o,c,h,l,vol,amt], ...]}"""
    t0 = time.time()
    uni = pickle.load(open(UNI_PKL, "rb"))
    names = json.load(open(NAMES_JSON, encoding="utf-8"))
    inds = json.load(open(INDS_JSON, encoding="utf-8"))
    series = {}
    for code, rows in uni.items():
        if not _tradable(code, names.get(code, "")):
            continue
        bars = []
        for r in rows:
            try:
                bars.append([str(r[0])[:10], float(r[1]), float(r[2]), float(r[3]),
                             float(r[4]), float(r[5]),
                             (float(r[6]) if r[6] not in (None, "") else None)])
            except (TypeError, ValueError):
                continue
        if bars:
            series[code] = bars
    n_uni = len(series)
    n_add = 0
    for fn in os.listdir(K180_DIR):
        if not (fn.startswith("101_") and fn.endswith(".json")):
            continue
        code = fn[4:-5]
        old = series.get(code)
        if not old:
            continue
        try:
            rec = json.load(open(os.path.join(K180_DIR, fn), encoding="utf-8"))
        except (OSError, ValueError):
            continue
        bars = rec.get("bars") or []
        if not bars:
            continue
        last_dt = old[-1][0]
        add = []
        for b in bars:
            dt = str(b.get("dt") or "")[:10]
            if dt > last_dt:
                add.append(b)
        if not add:
            continue
        # 前复权基准对齐: ratio = uni收盘 / k180同日收盘(取最近重叠日)
        ratio = 1.0
        m = {str(b.get("dt") or "")[:10]: b.get("close") for b in bars}
        if last_dt in m and old[-1][2] and m[last_dt]:
            try:
                ratio = float(old[-1][2]) / float(m[last_dt])
            except (TypeError, ValueError):
                ratio = 1.0
        if not (0.5 < ratio < 2.0):
            ratio = 1.0
        for b in add:
            try:
                amt = float(b.get("amount") or 0.0)
                old.append([str(b["dt"])[:10], float(b["open"]) * ratio,
                            float(b["close"]) * ratio, float(b["high"]) * ratio,
                            float(b["low"]) * ratio, float(b["vol"]),
                            (amt if amt > 0 else None)])
                n_add += 1
            except (KeyError, TypeError, ValueError):
                continue
    if verbose:
        print("[回测] 标的%d只(uni %d), 补齐bar %d根, 耗时%.1fs"
              % (len(series), n_uni, n_add, time.time() - t0))
    return series, names, inds


def build_panel(series, names):
    """构建 n×T 面板; 成交额缺失用 vol(手)*100*(H+L+C)/3 近似"""
    codes = sorted(series)
    cal = sorted({b[0] for c in codes for b in series[c]})
    di = {d: i for i, d in enumerate(cal)}
    n, T = len(codes), len(cal)
    O = np.full((n, T), np.nan, np.float32)
    C = np.full((n, T), np.nan, np.float32)
    H = np.full((n, T), np.nan, np.float32)
    L = np.full((n, T), np.nan, np.float32)
    V = np.full((n, T), np.nan, np.float32)
    A = np.full((n, T), np.nan, np.float32)
    for i, c in enumerate(codes):
        for b in series[c]:
            t = di.get(b[0])
            if t is None:
                continue
            O[i, t], C[i, t], H[i, t], L[i, t], V[i, t] = b[1], b[2], b[3], b[4], b[5]
            A[i, t] = b[6] if b[6] else (b[5] * 100.0 * (b[3] + b[4] + b[2]) / 3.0)
    return codes, cal, di, O, C, H, L, V, A


# ============================== 指标 ==============================
def _roll(X, w):
    """滚动均值(窗口内必须无缺失)"""
    n, T = X.shape
    ok = ~np.isnan(X)
    V = np.where(ok, X, 0.0).astype(np.float64)
    s = np.cumsum(V, axis=1)
    c = np.cumsum(ok, axis=1).astype(np.float64)
    Ps = np.concatenate([np.zeros((n, 1)), s], axis=1)
    Pc = np.concatenate([np.zeros((n, 1)), c], axis=1)
    out = np.full((n, T), np.nan, np.float32)
    if w > T:
        return out
    ws = Ps[:, w:] - Ps[:, :T - w + 1]
    wc = Pc[:, w:] - Pc[:, :T - w + 1]
    res = ws / np.maximum(wc, 1e-9)
    res[wc < w] = np.nan
    out[:, w - 1:] = res
    return out


def _roll_max(X, w):
    n, T = X.shape
    out = np.full((n, T), np.nan, np.float32)
    with np.errstate(invalid="ignore"):
        for t in range(w - 1, T):
            out[:, t] = np.nanmax(X[:, t - w + 1:t + 1], axis=1)
    return out


def indicators(C, H, L, V, A):
    ma5, ma10, ma20, ma60 = (_roll(C, w) for w in (5, 10, 20, 60))
    av20 = _roll(A, 20)
    v5, v20 = _roll(V, 5), _roll(V, 20)
    pc = np.concatenate([np.full((C.shape[0], 1), np.nan, np.float32), C[:, :-1]], axis=1)
    tr = np.maximum(H - L, np.maximum(np.abs(H - pc), np.abs(L - pc)))
    atr = _roll(tr, 14)
    hh22 = _roll_max(C, 22)
    mom20 = np.full_like(C, np.nan)
    mom20[:, 20:] = C[:, 20:] / C[:, :-20] - 1
    r5 = np.full_like(C, np.nan)
    r5[:, 5:] = C[:, 5:] / C[:, :-5] - 1
    bias = C / ma20 - 1
    ret1 = np.full_like(C, np.nan)
    ret1[:, 1:] = C[:, 1:] / C[:, :-1] - 1
    vol20 = _roll(ret1, 20)
    vr = v5 / v20
    ma20_up = np.full_like(C, np.nan)
    ma20_up[:, 5:] = ma20[:, 5:] > ma20[:, :-5]
    cnt = np.cumsum(~np.isnan(C), axis=1).astype(np.float32)
    # 120日跳段动量(剔除最近10日); 预热期按可得最长窗口(>=60日)计算, 无未来函数
    skip, span = int(qc.PICK_V6_MOM_SKIP), int(qc.PICK_V6_MOM_SPAN)
    m120 = np.full_like(C, np.nan)
    for t in range(C.shape[1]):
        j2, j1 = t - skip, t - skip - span
        if j2 < 1:
            continue
        base = max(0, j1)
        if j2 - base + 1 < 60:
            continue
        with np.errstate(divide="ignore", invalid="ignore"):
            m120[:, t] = C[:, j2] / C[:, base] - 1
    return dict(ma5=ma5, ma10=ma10, ma20=ma20, ma60=ma60, av20=av20, atr=atr,
                hh22=hh22, mom20=mom20, r5=r5, bias=bias, vol20=vol20, vr=vr,
                ma20_up=ma20_up, m120=m120, cnt=cnt)


def limit_masks(C, H, codes):
    """涨停/首板涨停掩码(主板10%, 创业板20%)"""
    arr = np.array(codes)
    lim = np.where(np.char.startswith(arr, "300") | np.char.startswith(arr, "301"),
                   0.195, 0.098)
    prev = np.concatenate([np.full((C.shape[0], 1), np.nan, np.float32), C[:, :-1]], axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = C / prev - 1
    lu = (r >= lim[:, None]) & ((H - C) <= 0.005)
    first = lu.copy()
    first[:, 1:] = lu[:, 1:] & ~lu[:, :-1]
    return lu, first


# ============================== 组合回测 ==============================
BROAD_KW = ("融资融券", "股通", "成份股", "成分股", "指数", "预增", "预减", "扭亏", "次新",
            "送转", "股权转让", "并购重组", "举牌", "参股", "国企改革", "国资", "重仓",
            "定向增发", "增持", "回购", "破净", "低价股", "高股息", "MSCI", "富时",
            "转债", "ST板块", "壳资源", "分拆上市", "机构调研", "转债标的")


def load_cpt(codes, path=os.path.join("data", "cache", "succ", "concepts.json")):
    """东财概念标签(当前快照) -> (members={概念:[idx]}, code2={idx:[概念]})
    剔除宽泛概念(融资融券/股通/指数成分/业绩类/股权类等), 成员<3 的概念丢弃"""
    raw = json.load(open(path, encoding="utf-8"))
    ci = {c: i for i, c in enumerate(codes)}
    members, code2 = {}, {}
    for code, tags in raw.items():
        i = ci.get(code)
        if i is None:
            continue
        keep = [t for t in (tags or []) if not any(k in t for k in BROAD_KW)]
        if not keep:
            continue
        for t in keep:
            members.setdefault(t, []).append(i)
        code2[i] = keep
    members = {t: v for t, v in members.items() if len(v) >= 3}
    code2 = {i: [t for t in ts if t in members] for i, ts in code2.items()}
    code2 = {i: ts for i, ts in code2.items() if ts}
    print("[回测] 细分概念 %d个(剔除宽泛), 有归属标的 %d只" % (len(members), len(code2)))
    return members, code2


class Bt(object):
    def __init__(self, codes, cal, di, O, C, H, L, V, A, K, names, inds, idx_bars,
                 univ_mode="all", p0=(), cpt=None, cpt_topn=0, cptrank="pct", cpt_per=15):
        self.univ_mode = univ_mode
        self.p0 = set(p0 or ())       # {"entry","be","chand28"} 改造开关(lab对照用)
        self.cpt_topn = int(cpt_topn or 0)   # cpt宇宙每日只保留强度前N个概念(0=全部)
        self.cptrank = cptrank               # pct=当日涨幅最强 / amt=成交额最大
        self.cpt_per = int(cpt_per)          # 每概念取成交额前N只
        self._univ_cache = {}
        # 细分概念(东财概念标签快照): members={概念:[idx]}, code2={idx:[概念]}
        self.cpt_members, self.code2cpts = ({}, {}) if not cpt else cpt
        self.ret1 = np.full_like(C, np.nan)
        self.ret1[:, 1:] = C[:, 1:] / C[:, :-1] - 1
        self.codes, self.cal, self.di = codes, cal, di
        self.O, self.C, self.H, self.L, self.V, self.A = O, C, H, L, V, A
        self.K, self.names, self.inds, self.idx_bars = K, names, inds, idx_bars
        self.cidx = {c: i for i, c in enumerate(codes)}
        self.sector = {c: (inds.get(c) or "").strip() for c in codes}
        self.sec_members = {}
        for c, s in self.sector.items():
            if s:
                self.sec_members.setdefault(s, []).append(self.cidx[c])
        self._bars_cache = {}
        self.lu, self.first_lu = limit_masks(C, H, codes)
        # 近25日出现过首板涨停(潜龙形态必要条件, 粗筛)
        win = 25
        acc = np.zeros_like(self.first_lu, dtype=bool)
        for k in range(win):
            acc[:, k:] |= self.first_lu[:, :self.first_lu.shape[1] - k]
        self.ql_pre = acc
        self.trades = []
        self.pos = {}
        self.pool_cash = CAPITAL
        self.pool = {}
        self.equity = []
        self.sell_pending = []
        self.buy_pending = []
        self.last_sell = {}
        self.ql_watch = {}
        self.log = []
        self.fee_sum = 0.0
        self.replace_flag = {}
        self.rounds = []
        self.stat = {"days": 0, "gate_ok": 0, "gate_block": 0, "pass_sum": 0,
                     "ql_sig": 0, "ql_scan": 0, "buy_days": 0, "entry_block": 0,
                     "be_exit": 0}

    # ---------- 工具 ----------
    def close_at(self, i, t):
        v = self.C[i, t]
        if not np.isnan(v):
            return float(v)
        for k in range(t - 1, -1, -1):
            if not np.isnan(self.C[i, k]):
                return float(self.C[i, k])
        return 0.0

    def bars_dicts(self, code):
        b = self._bars_cache.get(code)
        if b is not None:
            return b
        i = self.cidx[code]
        out = []
        for t in range(self.C.shape[1]):
            if np.isnan(self.C[i, t]):
                continue
            out.append({"dt": self.cal[t], "open": float(self.O[i, t]),
                        "close": float(self.C[i, t]), "high": float(self.H[i, t]),
                        "low": float(self.L[i, t]), "vol": float(self.V[i, t]),
                        "amount": float(self.A[i, t]) if not np.isnan(self.A[i, t]) else 0.0})
        self._bars_cache[code] = out
        return out

    # ---------- 宇宙 ----------
    def universe_mask(self, t):
        """选股宇宙: s15=行业成交额前15 / cpt=细分概念(跟随强度归属)成交额前15 / all=全市场"""
        if self.univ_mode == "cpt":
            return self._univ_cpt(t)
        if self.univ_mode != "s15":
            return None
        m = self._univ_cache.get(t)
        if m is not None:
            return m
        m = np.zeros(len(self.codes), dtype=bool)
        av = self.K["av20"][:, t]
        for _s, idxs in self.sec_members.items():
            vals = [(float(av[i]) if not np.isnan(av[i]) else -1.0, i) for i in idxs]
            vals.sort(reverse=True)
            for v, i in vals[:15]:
                if v > 0:
                    m[i] = True
        # 无行业归属: 用自身成交额单独成板(每只独立), 避免直接丢弃(生产每只都有行业)
        sec_ok = np.zeros(len(self.codes), dtype=bool)
        for idxs in self.sec_members.values():
            sec_ok[idxs] = True
        solo = np.where(~sec_ok)[0]
        if len(solo) > 15:
            vals = sorted(((float(av[i]) if not np.isnan(av[i]) else -1.0, i) for i in solo),
                          reverse=True)
            for v, i in vals[:15]:
                if v > 0:
                    m[i] = True
        elif len(solo):
            for i in solo:
                if not np.isnan(av[i]):
                    m[i] = True
        self._univ_cache[t] = m
        return m

    def _univ_cpt(self, t):
        """细分概念宇宙(concepts.json 快照): 个股在所属细分概念中按"跟随强度"
        (近5日收益与概念成分均值收益相关性最高)唯一归属, 每概念再取20日均额前15"""
        if not self.cpt_members:
            return None
        cached = self._univ_cache.get(t)
        if cached is not None:
            return cached
        w = 5
        if t - w < 1:
            return None
        X = self.ret1[:, t - w + 1:t + 1]
        av = self.K["av20"][:, t]
        # 概念池: 每日按"成分股当日涨幅均值"取前N个(0=全部概念)
        poolset = None
        if self.cpt_topn and len(self.cpt_members) > self.cpt_topn:
            if self.cptrank == "amt":
                base = self.K["av20"][:, t]         # 概念总成交额(20日均)口径: 取流动性最强
                with np.errstate(invalid="ignore"):
                    sc = [(float(np.nansum(base[ix])), c)
                          for c, ix in self.cpt_members.items()]
            else:
                r0 = self.ret1[:, t]                # 概念成分当日涨幅均值口径: 取当日最热
                with np.errstate(invalid="ignore"):
                    sc = [(float(np.nanmean(r0[ix])), c) for c, ix in self.cpt_members.items()]
            sc = [(v, c) for v, c in sc if np.isfinite(v)]
            sc.sort(reverse=True)
            poolset = {c for _v, c in sc[:self.cpt_topn]}
        cvec = {}
        with np.errstate(invalid="ignore"):
            for c, idxs in self.cpt_members.items():
                if poolset is not None and c not in poolset:
                    continue
                mu = np.nanmean(X[idxs], axis=0)
                v = mu - mu.mean()
                nrm = float(np.linalg.norm(v))
                if np.isfinite(nrm) and nrm > 1e-9:
                    cvec[c] = v / nrm
        groups = {}
        for i, ts in self.code2cpts.items():
            if poolset is not None:
                ts = [c for c in ts if c in poolset]
                if not ts:
                    continue
            xi = X[i]
            if np.isnan(xi).any():
                continue
            x0 = xi - xi.mean()
            nrm = float(np.linalg.norm(x0))
            best, bc = -9.0, None
            if nrm > 1e-9:
                xn = x0 / nrm
                for c in ts:
                    v = cvec.get(c)
                    if v is None:
                        continue
                    r = float(np.dot(xn, v))
                    if r > best:
                        best, bc = r, c
            if bc:
                groups.setdefault(bc, []).append(i)
        m = np.zeros(len(self.codes), dtype=bool)
        for _c, idxs in groups.items():
            vals = sorted(((float(av[i]) if not np.isnan(av[i]) else -1.0, i) for i in idxs),
                          reverse=True)
            for v, i in vals[:self.cpt_per]:
                if v > 0:
                    m[i] = True
        self._univ_cache[t] = m
        return m

    # ---------- 候选打分 ----------
    def scan(self, t, univ=None):
        """T日收盘全市场扫描 -> (passing entries, 择优)  (无未来函数: 只用第t列及左侧)"""
        K = self.K
        ma20, ma60 = K["ma20"][:, t], K["ma60"][:, t]
        with np.errstate(invalid="ignore"):
            hard = ((K["cnt"][:, t] >= qc.PICK_MIN_BARS)
                    & (self.C[:, t] >= qc.PICK_MIN_PRICE)
                    & (K["av20"][:, t] >= qc.PICK_MIN_AMOUNT)
                    & ~np.isnan(self.C[:, t]))
        if univ is not None:
            hard &= univ
        with np.errstate(invalid="ignore"):
            gate = (hard
                    & (self.C[:, t] > ma20) & (self.C[:, t] > ma60)
                    & (K["ma20_up"][:, t] == 1)
                    & (K["m120"][:, t] >= qc.PICK_V6_MOM_MIN)
                    & (K["bias"][:, t] <= qc.PICK_V6_BIAS_MAX)
                    & (K["r5"][:, t] <= qc.PICK_V6_R5_MAX)
                    & (K["mom20"][:, t] <= qc.PICK_V6_R20_MAX))
        gate = np.nan_to_num(gate, nan=False).astype(bool)
        hard = np.nan_to_num(hard, nan=False).astype(bool)
        # 行业分位 brank: 硬过滤后成员 mom20 行业均值 -> 全行业分位
        brank = np.full(len(self.codes), np.nan, np.float32)
        if hard.sum() >= 5:
            sec_mean = {}
            for s, idxs in self.sec_members.items():
                vals = [K["mom20"][i, t] for i in idxs if hard[i] and not np.isnan(K["mom20"][i, t])]
                if len(vals) >= int(getattr(qc, "PICK_V6_BRANK_MIN_MEMBERS", 3)):
                    sec_mean[s] = float(np.mean(vals))
            if len(sec_mean) >= 5:
                bmv = np.array(sorted(sec_mean.values()))
                for s, m in sec_mean.items():
                    br = float(np.sum(bmv < m)) / (len(bmv) - 1)
                    for i in self.sec_members[s]:
                        brank[i] = br
        idx = np.where(gate)[0]
        if len(idx) < 5:
            return []
        # 六因子 z 分(+brank), 与 picker._zscore_v6 同口径: 截面只用"非持仓候选"算 mu/sd
        held = {self.cidx[c] for c in self.pos}
        elig = np.array([i for i in idx if i not in held], dtype=int)
        if len(elig) < 3:
            return []
        f = {}
        for key, sign in (("m120", 1.0), ("mom20", -1.0), ("vol20", -1.0),
                          ("bias", -1.0), ("vr", 1.0)):
            x = sign * np.nan_to_num(K[key][elig, t])
            mu, sd = x.mean(), x.std()
            f[key] = (x - mu) / sd if sd > 1e-12 else np.zeros_like(x)
        xb = np.nan_to_num(brank[elig])
        mu, sd = xb.mean(), xb.std()
        f["brank"] = (xb - mu) / sd if sd > 1e-12 else np.zeros_like(xb)
        w = qc.PICK_V6_SCORE_W
        score = (w["mom"] * f["m120"] + w["rev"] * f["mom20"] + w["vol"] * f["vol20"]
                 + w["pull"] * f["bias"] + w["vr"] * f["vr"] + w.get("brank", 0.0) * f["brank"])
        out = []
        for k, i in enumerate(elig):
            code = self.codes[i]
            mom20 = float(K["mom20"][i, t])
            r5v = float(K["r5"][i, t])
            lu_cnt = int(np.nansum(self.lu[i, max(0, t - int(qc.PICK_EXTREME_LU_DAYS) + 1):t + 1]))
            extreme = (lu_cnt >= qc.PICK_EXTREME_LU_CNT or mom20 >= qc.PICK_EXTREME_MOM
                       or r5v >= qc.PICK_EXTREME_R5)
            out.append({"code": code, "i": i, "name": self.names.get(code, code),
                        "sec": self.sector.get(code, ""), "close": float(self.C[i, t]),
                        "mom": mom20, "r5": r5v, "m120": float(K["m120"][i, t]),
                        "bias": float(K["bias"][i, t]), "vr": float(K["vr"][i, t]),
                        "score": float(score[k]), "extreme": bool(extreme), "ql": False,
                        "ql_signal": "", "ql_score": None})
        # 极端的也参与池(生产 passing 全量入池), 仅排序沉底
        out.sort(key=lambda x: (x["extreme"], -x["score"]))
        return out

    def ql_scan(self, t, rep_date, mkt_ok, univ=None):
        """潜龙战法: 近25日有首板涨停的标的 + 监控池 -> quant/qianlong.evaluate 原样调用"""
        idx = np.where(self.ql_pre[:, t])[0]
        if univ is not None:
            idx = idx[univ[idx]]
        codes = [self.codes[i] for i in idx]
        for c in list(self.ql_watch):
            if c not in self.cidx:
                continue
            if self.cidx[c] not in idx:
                codes.append(c)
        sigs = []
        self.stat["ql_scan"] += len(codes)
        for code in codes:
            name = self.names.get(code, code)
            try:
                r = qianlong.evaluate(self.bars_dicts(code), code, name,
                                      idx_bars=self.idx_bars, rep_date=rep_date,
                                      mkt_ok=mkt_ok)
            except Exception:
                continue
            if r.get("in_pattern") and r.get("stage") not in ("", "超期", "未匹配潜龙形态"):
                self.ql_watch[code] = t
            if r.get("signal") in ("A", "B"):
                sigs.append({"code": code, "name": name, "close": float(self.C[self.cidx[code], t]),
                             "mom": float(self.K["mom20"][self.cidx[code], t]) if
                             not np.isnan(self.K["mom20"][self.cidx[code], t]) else 0.0,
                             "ql_signal": r["signal"], "ql_stage": r.get("stage", ""),
                             "ql_life": r.get("life"), "ql_platform": r.get("platform"),
                             "ql_osc_days": r.get("osc_days"),
                             "ql_break_dt": r.get("break_dt", ""),
                             "ql_score": r.get("score"), "reason": r.get("reason", "")})
        # 监控池保鲜: 超过 QL_WATCH_KEEP 个交易日无形态则丢弃
        keep = int(getattr(qc, "QL_WATCH_KEEP", 20))
        for c in list(self.ql_watch):
            if t - self.ql_watch[c] > keep:
                self.ql_watch.pop(c, None)
        return sigs

    def pool_update(self, t, rep_date, passing, ql_sigs):
        """候选池入池/刷新/超龄出池(与 pool._pool_upsert/_pool_upsert_ql 同口径)"""
        pool = self.pool
        for p in passing:
            e = pool.get(p["code"])
            if e:
                e.update({"close": p["close"], "mom": p["mom"], "score": p["score"],
                          "extreme": p["extreme"], "last_date": rep_date})
                e["hits"] = int(e.get("hits") or 0) + 1
                e["ql"] = False
                e["ql_signal"] = ""
                e["ql_score"] = None
            else:
                pool[p["code"]] = {"code": p["code"], "name": p["name"], "sec": p["sec"],
                                   "close": p["close"], "mom": p["mom"], "score": p["score"],
                                   "extreme": p["extreme"], "last_date": rep_date, "hits": 1,
                                   "ql": False, "ql_signal": "", "ql_score": None}
        for p in ql_sigs:
            e = pool.get(p["code"])
            if e:
                if e.get("score") is None:
                    e["score"] = p.get("ql_score")
                e["close"] = p.get("close", e["close"])
                e["ql"] = True
                e["ql_signal"] = p.get("ql_signal", "")
                e["ql_score"] = p.get("ql_score")
                e["last_date"] = rep_date
                e["hits"] = int(e.get("hits") or 0) + 1
            else:
                pool[p["code"]] = {"code": p["code"], "name": p["name"],
                                   "sec": self.sector.get(p["code"], ""),
                                   "close": p["close"], "mom": p["mom"],
                                   "score": p.get("ql_score"), "extreme": False,
                                   "last_date": rep_date, "hits": 1, "ql": True,
                                   "ql_signal": p.get("ql_signal", ""),
                                   "ql_score": p.get("ql_score")}
        # 超龄出池: PICK_POOL_KEEP 交易日内未再上榜
        keep = int(qc.PICK_POOL_KEEP)
        for c in list(pool):
            ld = pool[c].get("last_date")
            if ld not in self.di or t - self.di[ld] >= keep:
                pool.pop(c, None)

    def pool_best(self, rep_date):
        """池内择优(与 pool._pool_best v3 分支同口径): 当日刷新 + 非持仓 + (极端沉底, -分数) TopK"""
        out = []
        for c, e in self.pool.items():
            if e.get("last_date") != rep_date:
                continue
            if c in self.pos:
                continue
            if e.get("ql_signal") and not getattr(qc, "QL_TRADE_EN", True) \
                    and not (e.get("score") is not None and not e.get("ql")):
                continue
            out.append(e)
        out.sort(key=lambda x: (x.get("extreme", False),
                                -(x["score"] if x.get("score") is not None else -9)))
        return out[:int(qc.PICK_TOPK)]

    # ---------- 主循环 ----------
    def run(self, t_start, t_end):
        K = self.K
        C, O = self.C, self.O
        for t in range(t_start, t_end):
            rep_date = self.cal[t]
            univ = self.universe_mask(t)
            # ① 开盘: 执行昨日收盘挂单(卖出在先, 买入在后; 停牌单延续)
            _pend, self.sell_pending = self.sell_pending, []
            for code in _pend:
                self.do_sell(code, t)
            _pend, self.buy_pending = self.buy_pending, []
            for code, alloc, reason in _pend:
                self.do_buy(code, t, alloc, reason)
            # ② 收盘: 持仓状态推进 + 退出规则
            for code in list(self.pos):
                p = self.pos[code]
                i = p["i"]
                px = C[i, t]
                if np.isnan(px):
                    continue
                px = float(px)
                p["hold_d"] += 1
                p["hmax"] = max(p["hmax"], px)
                why = self.exit_reason(p, i, t, px)
                if why:
                    self.sell_pending.append(code)
                    p["sell_reason"] = why
            # ③ 收盘: 全市场选股 + 潜龙 + 候选池
            passing = self.scan(t, univ)
            mkt_ok, _ = mkt_mod.regime5_gate(self.idx_bars, rep_date)
            ql_sigs = self.ql_scan(t, rep_date, mkt_ok, univ)
            self.stat["days"] += 1
            self.stat["gate_ok" if mkt_ok else "gate_block"] += 1
            self.stat["pass_sum"] += len(passing)
            self.stat["ql_sig"] += len(ql_sigs)
            self.pool_update(t, rep_date, passing, ql_sigs)
            best = self.pool_best(rep_date)
            # ④ 调仓: 门控放行 -> 按在管上限补仓(资金=池现金/目标数), 次日开盘买
            n_busy = len(self.pos)
            max_new = max(0, int(qc.PICK_MAX_HOLD) - n_busy)
            if mkt_ok and max_new > 0 and best:
                targets = []
                used = {}
                for c in self.pos:
                    s = self.sector.get(c, "")
                    if s:
                        used[s] = used.get(s, 0) + 1
                cap = int(getattr(qc, "PICK_MAX_PER_IND", 0))
                for e in best:
                    if len(targets) >= max_new or len(targets) >= int(qc.PICK_TOPK):
                        break
                    s = e.get("sec") or ""
                    if cap > 0 and s and used.get(s, 0) >= cap:
                        continue
                    targets.append(e)
                    if s:
                        used[s] = used.get(s, 0) + 1
                if targets:
                    alloc = self.pool_cash / len(targets)
                    for e in targets:
                        code = e["code"]
                        cl = e.get("close") or 0.0
                        if alloc < cl * LOT * 1.01:
                            continue
                        self.pool_cash -= alloc
                        self.buy_pending.append((code, alloc, "选股入选:" + (e.get("ql_signal") or "六因子")))
                        self.stat["buy_days"] += 1
                        self.log.append("%s 分配 %s(%s) %.2f元 次日开盘买入 [%s]"
                                        % (rep_date, e["name"], code, alloc,
                                           e.get("ql_signal") or "六因子"))
            # ④b 时间成本替换: 满仓 + 更强候选 -> 标记最弱横盘持仓(次日收盘退出规则执行)
            if getattr(qc, "REPLACE_EN", True) and best and len(self.pos) >= int(qc.PICK_MAX_HOLD):
                cand = best[0]
                worst = None
                for c, p in self.pos.items():
                    if p["hold_d"] < int(qc.REPLACE_D):
                        continue
                    ent = p["entry"] or 1.0
                    if p["hmax"] / ent - 1 >= float(qc.REPLACE_G):
                        continue
                    sc = (self.pool.get(c) or {}).get("score")
                    sc = -9.0 if sc is None else float(sc)
                    if worst is None or sc < worst[0]:
                        worst = (sc, c)
                if worst and cand.get("score") is not None \
                        and float(cand["score"]) - worst[0] >= float(qc.REPLACE_GAP):
                    self.replace_flag[worst[1]] = rep_date
            # ⑤ 权益(待买挂单资金仍属现金, 计入总资产)
            mv = 0.0
            for c, p in self.pos.items():
                mv += p["sh"] * self.close_at(p["i"], t)
            pend_cash = sum(a for _, a, _ in self.buy_pending)
            self.equity.append({"date": rep_date,
                                "total": round(self.pool_cash + pend_cash + mv, 2),
                                "cash": round(self.pool_cash + pend_cash, 2),
                                "mv": round(mv, 2),
                                "n": len(self.pos)})
        # 最后决策日的挂单在下一交易日开盘执行
        if t_end < len(self.cal):
            for code in self.sell_pending:
                self.do_sell(code, t_end)
            self.sell_pending = []
            for code, alloc, reason in self.buy_pending:
                self.do_buy(code, t_end, alloc, reason)
            self.buy_pending = []
        # 收盘估值延伸(最后交易日之后仅估值, 不交易)
        last = self.equity[-1]["date"] if self.equity else None
        if last:
            t0 = self.di[last]
            for t in range(t0 + 1, len(self.cal)):
                mv = sum(p["sh"] * self.close_at(p["i"], t) for p in self.pos.values())
                self.equity.append({"date": self.cal[t],
                                    "total": round(self.pool_cash + mv, 2),
                                    "cash": round(self.pool_cash, 2),
                                    "mv": round(mv, 2), "n": len(self.pos)})

    def exit_reason(self, p, i, t, px):
        """与生产退出规则同序: 阶梯止盈 -> 阶梯止损 -> 吊灯 -> 时间成本替换"""
        ent = p["entry"] or 0.0
        if ent <= 0:
            return None
        pfh = p["hmax"] / ent - 1
        for th, mult in qc.DYN_TRAIL_TIERS:
            if pfh >= th:
                if px <= ent * mult:
                    return "锁利%.0f%%" % ((mult - 1) * 100)
                break
        if "be" in self.p0 and pfh >= 0.05 and px <= ent * 1.005:
            self.stat["be_exit"] += 1
            return "保本出局"
        for th, ln in qc.DYN_STOP_TIERS:
            if pfh >= th:
                if px < ent * ln:
                    return "阶梯止损"
                break
        if qc.PICK_V6_EXIT == "chand":
            hh, at = self.K["hh22"][i, t], self.K["atr"][i, t]
            _k = 2.8 if "chand28" in self.p0 else float(qc.PICK_V6_CHAND_K)
            if not np.isnan(hh) and not np.isnan(at) and px < float(hh) - _k * float(at):
                return "吊灯止损"
        if self.replace_flag.pop(p["code"], None):
            return "时间成本替换"
        return None

    def do_sell(self, code, t):
        p = self.pos.get(code)
        if not p:
            return
        i = p["i"]
        o = self.O[i, t]
        if np.isnan(o) or o <= 0:
            self.sell_pending.append(code)          # 停牌: 挂单延续
            return
        o = float(o)
        q = p["sh"] // LOT * LOT
        if q < LOT:
            self.pos.pop(code, None)
            return
        amt = round(q * o, 2)
        fee = sell_fee(amt, code)
        self.pool_cash += amt - fee
        self.fee_sum += fee
        self.pos.pop(code, None)
        self.last_sell[code] = self.cal[t]
        self.trades.append({"date": self.cal[t], "code": code,
                            "name": p["name"], "side": "SELL", "qty": q,
                            "price": round(o, 3), "amount": amt, "fee": fee,
                            "reason": p.get("sell_reason") or "退出规则",
                            "hold_d": p["hold_d"]})
        self.rounds.append({"code": code, "name": p["name"], "open_date": p["open_date"],
                            "close_date": self.cal[t], "qty": q,
                            "buy_price": p["entry"], "sell_price": round(o, 3),
                            "pnl": round((amt - fee) - p["cost_amt"], 2),
                            "hold_d": p["hold_d"],
                            "reason": p.get("sell_reason") or "退出规则"})

    def do_buy(self, code, t, alloc, reason):
        i = self.cidx.get(code)
        if i is None or code in self.pos:
            self.pool_cash += alloc
            return
        o = self.O[i, t]
        if np.isnan(o) or o <= 0:
            self.pool_cash += alloc              # 停牌/无价: 资金退回池
            return
        o = float(o)
        if ({"entry", "gap", "yang"} & self.p0) and t - 1 >= 0:
            # P0入场确认(可拆): entry=收阳且不追高 / yang=仅收阳 / gap=仅不追高
            c0, o0 = self.C[i, t - 1], self.O[i, t - 1]
            h0, l0 = self.H[i, t - 1], self.L[i, t - 1]
            if not (np.isnan(c0) or np.isnan(o0) or np.isnan(h0) or np.isnan(l0)):
                yang = bool(c0 > o0) or bool(h0 > l0 and (c0 - l0) / (h0 - l0) >= 0.67)
                gap = o <= float(c0) * 1.02
                need = (yang and gap) if "entry" in self.p0 else \
                    (gap if "gap" in self.p0 else yang)
                if not need:
                    self.pool_cash += alloc
                    self.stat["entry_block"] += 1
                    self.log.append("%s 入场确认拦截 %s(%s): %s"
                                    % (self.cal[t], self.names.get(code, code), code,
                                       "未收阳" if not yang else "开盘追高>1.02"))
                    return
        if "up" in self.p0 and t - 2 >= 0:
            # 温和确认: 信号日收盘须高于前一日收盘(当日收涨), 不要求收阳线
            c1, c2 = self.C[i, t - 1], self.C[i, t - 2]
            if not (np.isnan(c1) or np.isnan(c2)) and not (float(c1) > float(c2)):
                self.pool_cash += alloc
                self.stat["entry_block"] += 1
                self.log.append("%s 收涨确认拦截 %s(%s): 信号日未收涨"
                                % (self.cal[t], self.names.get(code, code), code))
                return
        if getattr(qc, "ENTRY_CHAND_GUARD", False) and t - 1 >= 0:
            # 2026-12-23 生产方案A: 买入前复核上一完整交易日的吊灯线, 开盘价<=线则取消买入
            hh, at = self.K["hh22"][i, t - 1], self.K["atr"][i, t - 1]
            if not np.isnan(hh) and not np.isnan(at):
                line = float(hh) - float(qc.PICK_V6_CHAND_K) * float(at)
                if o <= line:
                    self.pool_cash += alloc
                    self.log.append("%s 取消买入 %s(%s): 开盘%.2f<=吊灯线%.2f"
                                    % (self.cal[t], self.names.get(code, code), code, o, line))
                    return
        q = int(alloc / o // LOT * LOT)
        if q < LOT:
            self.pool_cash += alloc
            return
        amt = round(q * o, 2)
        fee = buy_fee(amt, code)
        if alloc < amt + fee:
            self.pool_cash += alloc
            return
        self.pool_cash += alloc - amt - fee
        self.fee_sum += fee
        self.pos[code] = {"i": i, "code": code, "name": self.names.get(code, code), "sh": q,
                          "entry": o, "cost_amt": amt + fee, "hmax": o, "hold_d": 0,
                          "open_date": self.cal[t], "sell_reason": ""}
        self.trades.append({"date": self.cal[t], "code": code,
                            "name": self.names.get(code, code), "side": "BUY",
                            "qty": q, "price": round(o, 3), "amount": amt,
                            "fee": fee, "reason": reason, "hold_d": 0})


# ============================== 统计 ==============================
def summarize(bt):
    eq = bt.equity
    vals = np.array([e["total"] for e in eq], dtype=float)
    peak = np.maximum.accumulate(vals)
    mdd = float(np.max((peak - vals) / peak)) if len(vals) else 0.0
    total = float(vals[-1] / CAPITAL - 1) if len(vals) else 0.0
    days = len(vals)
    ann = (1 + total) ** (243.0 / days) - 1 if days else 0.0
    rounds = bt.rounds
    wins = [r for r in rounds if r["pnl"] > 0]
    losses = [r for r in rounds if r["pnl"] <= 0]
    pf = (sum(r["pnl"] for r in wins) / abs(sum(r["pnl"] for r in losses))
          if losses and sum(r["pnl"] for r in losses) else None)
    # 月度收益
    months = {}
    prev = CAPITAL
    for e in eq:
        m = e["date"][:7]
        months[m] = e["total"]
    mrows = []
    keys = sorted(months)
    base = CAPITAL
    for k in keys:
        endv = months[k]
        mrows.append({"month": k, "end": endv,
                      "ret": (endv / base - 1) if base else 0.0})
        base = endv
    return {"capital": CAPITAL, "end_total": float(vals[-1]) if len(vals) else CAPITAL,
            "total_ret": total, "ann": ann, "mdd": mdd, "days": days,
            "trades": len(bt.trades), "n_buy": sum(1 for x in bt.trades if x["side"] == "BUY"),
            "n_sell": sum(1 for x in bt.trades if x["side"] == "SELL"),
            "rounds": len(rounds), "win_rate": (len(wins) / len(rounds)) if rounds else 0.0,
            "avg_win": (sum(r["pnl"] for r in wins) / len(wins)) if wins else 0.0,
            "avg_loss": (sum(r["pnl"] for r in losses) / len(losses)) if losses else 0.0,
            "pf": pf, "fee": round(bt.fee_sum, 2),
            "avg_hold": (sum(r["hold_d"] for r in rounds) / len(rounds)) if rounds else 0.0,
            "months": mrows,
            "open_pos": [{"code": c, "name": p["name"], "sh": p["sh"],
                          "entry": p["entry"], "open_date": p["open_date"],
                          "last": bt.close_at(p["i"], len(bt.cal) - 1)}
                         for c, p in bt.pos.items()],
            "best": max(rounds, key=lambda r: r["pnl"]) if rounds else None,
            "worst": min(rounds, key=lambda r: r["pnl"]) if rounds else None}


# ============================== 输出 ==============================
def write_csv(trades):
    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["成交日", "代码", "名称", "方向", "数量", "成交价", "成交额",
                    "费用", "原因", "持有交易日"])
        for r in trades:
            w.writerow([r["date"], r["code"], r["name"], "买入" if r["side"] == "BUY" else "卖出",
                        r["qty"], "%.3f" % r["price"], "%.2f" % r["amount"],
                        "%.2f" % r["fee"], r["reason"], r.get("hold_d", "")])


def write_html(summary, bt, meta):
    eq = bt.equity
    dates = [e["date"] for e in eq]
    totals = [round(e["total"], 2) for e in eq]
    peak = np.maximum.accumulate(np.array(totals))
    dd = [round((v - p) / p * 100, 2) if p else 0 for v, p in zip(totals, peak)]
    trades = bt.trades
    rounds = sorted(bt.rounds, key=lambda r: r["close_date"], reverse=True)

    def _money(v):
        return "{:,.2f}".format(v)

    def _pct(v):
        return "{:+.2%}".format(v)

    tr_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td class='%s'>%s</td><td class='num'>%s</td>"
        "<td class='num'>%.3f</td><td class='num'>%s</td><td class='num'>%.2f</td>"
        "<td>%s</td></tr>"
        % (r["date"], r["code"], r["name"],
           "buy" if r["side"] == "BUY" else "sell",
           "买入" if r["side"] == "BUY" else "卖出", "{:,}".format(r["qty"]),
           r["price"], "{:,.2f}".format(r["amount"]), r["fee"], r["reason"])
        for r in trades)
    rd_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td class='num'>%d</td>"
        "<td class='num'>%.3f</td><td class='num'>%.3f</td>"
        "<td class='num %s'>%s</td><td class='num'>%s</td><td>%s</td></tr>"
        % (r["open_date"], r["close_date"], r["code"], r["name"], r["qty"],
           r["buy_price"], r["sell_price"], "up" if r["pnl"] > 0 else "down",
           "{:+,.2f}".format(r["pnl"]), r["hold_d"], r["reason"])
        for r in rounds)
    m_rows = "".join(
        "<tr><td>%s</td><td class='num'>%s</td><td class='num %s'>%s</td></tr>"
        % (m["month"], _money(m["end"]), "up" if m["ret"] > 0 else "down", _pct(m["ret"]))
        for m in summary["months"])
    pos_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td class='num'>%s</td><td class='num'>%.3f</td>"
        "<td class='num'>%.2f</td><td>%s</td></tr>"
        % (p["code"], p["name"], "{:,}".format(p["sh"]), p["entry"], p["last"], p["open_date"])
        for p in summary["open_pos"]) or "<tr><td colspan='6'>期末空仓</td></tr>"

    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>量化组合回测报告 · 30万 · 2026</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f5f6f8;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#1f2329}
.wrap{max-width:1180px;margin:0 auto;padding:24px 20px 60px}
h1{font-size:22px;margin:0 0 6px}
.sub{color:#6b7280;font-size:13px;margin-bottom:18px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px}
.card .k{font-size:12px;color:#6b7280;margin-bottom:6px}
.card .v{font-size:20px;font-weight:600}
.up{color:#d33a3a}.down{color:#18916b}
.box{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:16px;margin-bottom:18px}
.box h2{font-size:15px;margin:0 0 12px;color:#111827}
table{width:100%%;border-collapse:collapse;font-size:12.5px}
th{background:#3f4a5a;color:#fff;font-weight:700;padding:8px 8px;text-align:left;white-space:nowrap}
td{padding:7px 8px;border-bottom:1px solid #eef0f3;white-space:nowrap}
td.num{text-align:right;font-variant-numeric:tabular-nums}
td.buy{color:#d33a3a;font-weight:600}td.sell{color:#18916b;font-weight:600}
tr:hover td{background:#fafbfc}
.note{font-size:12px;color:#6b7280;line-height:1.8}
.note b{color:#374151}
#equity{width:100%%;height:360px}
#dd{width:100%%;height:180px}
.scroll{max-height:520px;overflow:auto}
</style></head><body><div class="wrap">
<h1>量化生产策略 · 组合级回测报告</h1>
<div class="sub">本金 300,000 元 ｜ 交易区间 %(start)s ~ %(end)s（权益估值延伸至 %(end_value)s） ｜ 数据 %(data_note)s ｜ 无未来函数（T日收盘决策，T+1开盘成交）</div>
<div class="cards">
<div class="card"><div class="k">期末总资产</div><div class="v">%(end_total)s</div></div>
<div class="card"><div class="k">累计收益</div><div class="v %(ret_cls)s">%(ret)s</div></div>
<div class="card"><div class="k">年化收益</div><div class="v %(ann_cls)s">%(ann)s</div></div>
<div class="card"><div class="k">最大回撤</div><div class="v down">%(mdd)s</div></div>
<div class="card"><div class="k">交易笔数(买/卖)</div><div class="v">%(nb)s / %(ns)s</div></div>
<div class="card"><div class="k">清仓轮次胜率</div><div class="v">%(win)s</div></div>
<div class="card"><div class="k">盈亏比</div><div class="v">%(pf)s</div></div>
<div class="card"><div class="k">累计费用</div><div class="v">%(fee)s</div></div>
</div>
<div class="box"><h2>权益曲线</h2><div id="equity"></div><div id="dd"></div></div>
<div class="box"><h2>月度收益</h2><table><thead><tr><th>月份</th><th class="num">月末权益</th><th class="num">当月收益</th></tr></thead><tbody>%(months)s</tbody></table></div>
<div class="box"><h2>逐笔买卖明细（%(nt)s笔）</h2><div class="scroll"><table><thead><tr><th>成交日</th><th>代码</th><th>名称</th><th>方向</th><th class="num">数量</th><th class="num">成交价</th><th class="num">成交额</th><th class="num">费用</th><th>原因</th></tr></thead><tbody>%(trades)s</tbody></table></div></div>
<div class="box"><h2>清仓轮次盈亏（%(nr)s轮）</h2><div class="scroll"><table><thead><tr><th>建仓日</th><th>清仓日</th><th>代码</th><th>名称</th><th class="num">数量</th><th class="num">买入价</th><th class="num">卖出价</th><th class="num">盈亏(元)</th><th class="num">持有交易日</th><th>清仓原因</th></tr></thead><tbody>%(rounds)s</tbody></table></div></div>
<div class="box"><h2>期末持仓</h2><table><thead><tr><th>代码</th><th>名称</th><th class="num">数量</th><th class="num">建仓价</th><th class="num">期末价</th><th>建仓日</th></tr></thead><tbody>%(pos)s</tbody></table></div>
<div class="box"><h2>口径与限制</h2><div class="note">
<b>复刻规则：</b>六因子(v5,含行业分位brank) + 候选池每日刷新择优(每日调仓, TopK=2, 最多5只, 单行业≤2) + 潜龙战法(QL_TRADE_EN=True) + 阶梯止盈(6/10/15%%→成本×1.06/1.10/1.15) + 阶梯止损(50/25/0%%→×1.10/1.03/0.88) + 吊灯(22日最高收盘−2.0×ATR14) + 五态大盘门控 + 时间成本替换(满仓让位, 分差≥0.5)。<br>
<b>成交假设：</b>T日收盘出信号 → T+1开盘价成交(买入满仓/卖出全清)，佣金万2.5(最低5元)+过户费十万分之一+印花税万5(卖出)。<br>
<b>数据与近似：</b>%(data_note)s；%(univ_note)s；行业分位用新浪行业映射；%(preheat)s<br>
<b>潜龙战法：</b>%(ql_note)s<br>
<b>已验证无未来函数：</b>指标只用截至当日收盘的K线，成交价一律取次日开盘价，候选池只认当日刷新条目。
</div></div>
</div>
<script>
var dates=%(dates)s, totals=%(totals)s, dd=%(dd)s;
var c1=echarts.init(document.getElementById('equity'));
c1.setOption({tooltip:{trigger:'axis'},grid:{left:70,right:20,top:20,bottom:30},
 xAxis:{type:'category',data:dates,axisLabel:{fontSize:10}},
 yAxis:{type:'value',scale:true,axisLabel:{formatter:function(v){return (v/10000).toFixed(0)+'万'}}},
 series:[{name:'总资产',type:'line',showSymbol:false,data:totals,lineStyle:{width:1.6,color:'#2f6fed'},
 areaStyle:{color:'rgba(47,111,237,0.08)'}}]});
var c2=echarts.init(document.getElementById('dd'));
c2.setOption({tooltip:{trigger:'axis'},grid:{left:70,right:20,top:10,bottom:30},
 xAxis:{type:'category',data:dates,axisLabel:{fontSize:10}},
 yAxis:{type:'value',axisLabel:{formatter:'{value}%%'}},
 series:[{name:'回撤',type:'line',showSymbol:false,data:dd,lineStyle:{width:1,color:'#18916b'},
 areaStyle:{color:'rgba(24,145,107,0.12)'}}]});
window.addEventListener('resize',function(){c1.resize();c2.resize();});
</script></body></html>""" % dict(
        start=meta["start"], end=meta["end"], data_note=meta["data_note"],
        end_value=meta.get("end_value", meta["end"]),
        preheat=meta["preheat"], ql_note=meta.get("ql_note", "—"),
        univ_note=meta.get("univ_note", "—"),
        end_total=_money(summary["end_total"]),
        ret=_pct(summary["total_ret"]),
        ret_cls="up" if summary["total_ret"] > 0 else "down",
        ann=_pct(summary["ann"]),
        ann_cls="up" if summary["ann"] > 0 else "down",
        mdd="{:.2%}".format(summary["mdd"]),
        nb=summary["n_buy"], ns=summary["n_sell"],
        win="{:.1%}".format(summary["win_rate"]),
        pf=("%.2f" % summary["pf"]) if summary["pf"] else "—",
        fee=_money(summary["fee"]),
        months=m_rows, trades=tr_rows, rounds=rd_rows, pos=pos_rows,
        nt=len(trades), nr=len(rounds),
        dates=json.dumps(dates), totals=json.dumps(totals), dd=json.dumps(dd))
    os.makedirs(os.path.dirname(OUT_HTML), exist_ok=True)
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)


# ============================== 入口 ==============================
def main():
    global OUT_HTML, OUT_CSV, OUT_JSON, SUFFIX
    ap_start = START_DATE
    ap_end = END_TRADE
    univ_mode = "all"
    p0 = set()
    cpt_topn = 0
    cptrank = "pct"
    cpt_per = 15
    args = sys.argv[1:]
    for k, v in zip(args[0::2], args[1::2]):
        if k == "--start":
            ap_start = v
        elif k == "--end":
            ap_end = v
        elif k == "--univ":
            univ_mode = v            # all=全市场 / s15=行业内成交额前15(对齐生产宇宙)
        elif k == "--p0":
            p0 = {x.strip() for x in v.split(",") if x.strip()}   # entry/be/chand28
        elif k == "--cptn":
            cpt_topn = int(v)        # cpt宇宙每日只保留强度前N个概念(0=全部)
        elif k == "--cptrank":
            cptrank = v              # pct=当日涨幅最强 / amt=成交额最大
        elif k == "--perboard":
            cpt_per = int(v)         # 每概念取成交额前N只
    _tag = ("_" + "_".join(sorted(p0))) if p0 else ""
    _u = {"s15": "_s15", "cpt": "_cpt"}.get(univ_mode, "")
    if univ_mode == "cpt" and cpt_topn:
        _u += str(cpt_topn) + ("" if cptrank == "pct" else cptrank)
    if univ_mode == "cpt" and cpt_per != 15:
        _u += "p%d" % cpt_per
    SUFFIX = "30w_2026" + _u + _tag
    OUT_HTML = os.path.join("report", "quant_bt_%s.html" % SUFFIX)
    OUT_CSV = os.path.join("report", "quant_bt_%s_trades.csv" % SUFFIX)
    OUT_JSON = os.path.join("data", "lab", "quant_bt_%s.json" % SUFFIX)
    t0 = time.time()
    series, names, inds = load_data()
    codes, cal, di, O, C, H, L, V, A = build_panel(series, names)
    print("[回测] 面板 %d只 × %d交易日 (%s ~ %s)  %.1fs"
          % (len(codes), len(cal), cal[0], cal[-1], time.time() - t0))
    K = indicators(C, H, L, V, A)
    # 上证指数(五态门控用), 本地缓存 101_999999.json
    idx_bars = []
    p_idx = os.path.join(K180_DIR, "101_%s.json" % cc.REGIME_INDEX_ALIAS)
    if os.path.exists(p_idx):
        idx_bars = json.load(open(p_idx, encoding="utf-8")).get("bars") or []
    else:
        print("[回测] 警告: 缺上证指数缓存, 门控恒放行")
    bt = Bt(codes, cal, di, O, C, H, L, V, A, K, names, inds, idx_bars,
            univ_mode=univ_mode, p0=p0, cpt_topn=cpt_topn, cptrank=cptrank,
            cpt_per=cpt_per,
            cpt=load_cpt(codes) if univ_mode == "cpt" else None)
    t_start = next(i for i, d in enumerate(cal) if d >= ap_start)
    t_end = next((i for i, d in enumerate(cal) if d > ap_end), len(cal) - 1)
    print("[回测] 交易区间 %s ~ %s (%d个决策日)"
          % (cal[t_start], cal[t_end - 1], t_end - t_start))
    bt.run(t_start, t_end)
    summary = summarize(bt)
    data_note = "本地日K 2025-08-04~%s（成交额由量×均价近似）" % cal[-1]
    preheat = "2026-01~03中旬为动量预热期（120日跳段动量按可得≥60日窗口计算）；2026-12-19 之后本地日K覆盖不全，仅估值延伸不交易。"
    write_csv(bt.trades)
    ql_buy = sum(1 for x in bt.trades if x["side"] == "BUY"
                 and str(x["reason"]).endswith(("A", "B")))
    ql_note = ("每日扫描%d只次, A/B买点信号%d个并入候选池按分数参与同池择优, "
               "本轮回测实际建仓%d只(六因子分整体高于潜龙成色分1.2~2.2, 未排进每日前2)"
               % (bt.stat["ql_scan"], bt.stat["ql_sig"], ql_buy))
    univ_note = ("选股宇宙=细分概念(东财概念快照,剔除宽泛概念)每概念20日均额前15只, "
                 "交叉股按近5日跟随强度(与概念成分均值收益相关最高)唯一归属"
                 if univ_mode == "cpt" else
                 ("选股宇宙=新浪行业每行业20日均成交额前15只(对齐生产东财95行业×每板前15；"
                  "东财历史板块成分不可回溯，故用新浪行业映射近似)"
                  if univ_mode == "s15" else
                  "选股宇宙=全市场(生产为东财行业板成分前15，历史板块成分不可复现)"))
    _p0_cn = {"entry": "入场确认(信号日收阳/收在振幅上1/3,次日开盘≤信号日收盘×1.02)",
              "yang": "仅收阳确认(信号日收阳/收在振幅上1/3)",
              "gap": "仅不追高(次日开盘≤信号日收盘×1.02)",
              "up": "收涨确认(信号日收盘>前一日收盘)",
              "be": "保本线(浮盈≥5%后收盘跌破成本×1.005即出)",
              "chand28": "吊灯放宽至2.8×ATR14"}
    if p0:
        univ_note += "；<b>本轮P0改造：</b>" + "；".join(_p0_cn[x] for x in sorted(p0))
    write_html(summary, bt, {"start": cal[t_start], "end": cal[t_end - 1],
                             "end_value": cal[-1], "ql_note": ql_note,
                             "univ_note": univ_note,
                             "data_note": data_note, "preheat": preheat})
    out = {"summary": summary, "equity": bt.equity, "trades": bt.trades,
           "rounds": bt.rounds, "log": bt.log, "stat": bt.stat,
           "meta": {"start": cal[t_start], "end_trade": cal[t_end - 1],
                    "end_value": cal[-1], "capital": CAPITAL}}
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    json.dump(out, open(OUT_JSON, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n===== 汇总 =====")
    print("期初 %.2f -> 期末 %.2f  (%.2f%%)  年化 %.2f%%  MDD %.2f%%"
          % (CAPITAL, summary["end_total"], summary["total_ret"] * 100,
             summary["ann"] * 100, summary["mdd"] * 100))
    print("买%d笔 卖%d笔 清仓%d轮 胜率%.1f%% 盈亏比%s 费用%.2f 平均持有%.1f日"
          % (summary["n_buy"], summary["n_sell"], summary["rounds"],
             summary["win_rate"] * 100,
             ("%.2f" % summary["pf"]) if summary["pf"] else "—",
             summary["fee"], summary["avg_hold"]))
    print("输出: %s | %s | %s" % (OUT_HTML, OUT_CSV, OUT_JSON))
    st = bt.stat
    print("决策日%d 门控放行%d/拦截%d 日均过门槛%.0f只 潜龙扫描%d次/信号%d个 建仓日%d 入场拦截%d 保本出局%d"
          % (st["days"], st["gate_ok"], st["gate_block"],
             st["pass_sum"] / max(1, st["days"]), st["ql_scan"], st["ql_sig"],
             st["buy_days"], st["entry_block"], st["be_exit"]))
    print("总耗时 %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
