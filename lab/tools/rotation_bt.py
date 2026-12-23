# -*- coding: utf-8 -*-
"""全市场轮动回测: 时间成本退出复验(lab隔离工具, 2026-12-15)
=====================================================================
目的: 单标的池回测(16只低波动蓝筹)显示时间成本退出零/负增量, 本脚本用全市场
      (5223只/321日) + 组合轮动口径复验, 覆盖题材/成长股横盘后启动的情形。

数据: data/cache/succ/uni.pkl {代码:[[日期,开,收,高,低,量,额],...]}(2025-08-11~2026-12-07)
      names.json / sina_ind.json(新浪行业, 近似行业归属)
选股: v5门槛(>MA20/>MA60/MA20上行/120日跳段动量>=0/BIAS20<=15%/r5<=6%/r20<=45%
      /成交额>=1亿/价格>=3/上市>=60日) + 六因子截面z分(mom/rev/vol/pull/vr/brank)
组合: 100万, 最多5只, 单行业<=2, T日收盘决策/T+1开盘成交
卖出: 吊灯(22日最高收盘-2xATR14) + 阶梯止盈6/10/15% + 阶梯止损-12/+3/+10%
      + (实验组)时间成本: 持有D日最高涨幅<G -> 离场
用法: python lab/tools/rotation_bt.py
"""
import json
import os
import pickle
import sys

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

CACHE = os.path.join("data", "cache", "succ")
CAPITAL = 1_000_000.0
MAX_HOLD = 5
MAX_PER_IND = 2
TOPN_CAND = 30          # 每日候选缓存条数
FEE_BUY, FEE_SELL = 0.00025, 0.00075    # 佣金+过户/印花税近似

TRAIL_TIERS = [(0.30, 0.15), (0.15, 0.10), (0.0, 0.06)]
STOP_TIERS = [(0.50, 1.10), (0.25, 1.03), (0.0, 0.88)]
TRAIL_COST = False            # True=止盈线改为"成本×(1+带宽)"锁利(最高浮盈达档后生效)
CHAND_N, CHAND_K = 22, 2.0
MAX_BUY_PER_DAY = 2           # 每日最多新建仓(对齐 PICK_TOPK)

GRID = [
    ("基线(无时间退出)", {}),
    ("20日/5%", {"ts_d": 20, "ts_g": 0.05}),
    ("15日/5%", {"ts_d": 15, "ts_g": 0.05}),
    ("30日/5%", {"ts_d": 30, "ts_g": 0.05}),
    ("20日/3%", {"ts_d": 20, "ts_g": 0.03}),
    ("25日/8%", {"ts_d": 25, "ts_g": 0.08}),
    # 放宽吊灯(3.0xATR) -> 持仓周期变长, 检验时间成本是否开始有作用
    ("宽吊灯+无时间", {"chand_k": 3.0}),
    ("宽吊灯+20日/5%", {"chand_k": 3.0, "ts_d": 20, "ts_g": 0.05}),
    ("宽吊灯+15日/5%", {"chand_k": 3.0, "ts_d": 15, "ts_g": 0.05}),
    ("宽吊灯+30日/5%", {"chand_k": 3.0, "ts_d": 30, "ts_g": 0.05}),
    # 方案B: 满仓替换(不平白卖出, 只在有更强新候选时顶替横盘持仓)
    ("替换 20日/5% gap0.5", {"replace": True, "rd": 20, "rg": 0.05, "gap": 0.5}),
    ("替换 15日/5% gap0.5", {"replace": True, "rd": 15, "rg": 0.05, "gap": 0.5}),
    ("替换 20日/5% gap1.0", {"replace": True, "rd": 20, "rg": 0.05, "gap": 1.0}),
    ("替换 20日/5% gap0.0", {"replace": True, "rd": 20, "rg": 0.05, "gap": 0.0}),
    # 持仓周期只有2天, 20日门槛不可能达到 -> 压低门槛验证替换机制本身
    ("替换 10日/3% gap0.5", {"replace": True, "rd": 10, "rg": 0.03, "gap": 0.5}),
    ("替换 5日/2% gap0.5", {"replace": True, "rd": 5, "rg": 0.02, "gap": 0.5}),
    ("替换 10日/3% gap1.5", {"replace": True, "rd": 10, "rg": 0.03, "gap": 1.5}),
]


def _roll(X, w, fn="mean"):
    """沿时间轴滚动均值(要求窗口内无缺失):
    前缀和 P[t]=sum(x[:t]), 窗口[t-w+1,t] 的和 = P[t+1]-P[t-w+1]"""
    n, T = X.shape
    ok = ~np.isnan(X)
    V = np.where(ok, X, 0.0).astype(np.float64)
    s = np.cumsum(V, axis=1)
    c = np.cumsum(ok, axis=1).astype(np.float64)
    out = np.full((n, T), np.nan, dtype=np.float32)
    if w > T:
        return out
    Ps = np.concatenate([np.zeros((n, 1)), s], axis=1)      # (n, T+1)
    Pc = np.concatenate([np.zeros((n, 1)), c], axis=1)
    win_s = Ps[:, w:] - Ps[:, :T - w + 1]
    win_c = Pc[:, w:] - Pc[:, :T - w + 1]
    res = win_s / np.maximum(win_c, 1e-9)
    res[win_c < w] = np.nan
    out[:, w - 1:] = res
    return out


def R_roll_1d(x, w):
    """一维滚动均值(要求窗口无缺失)"""
    c = np.convolve(np.nan_to_num(x, nan=0.0), np.ones(w), "full")[:len(x)]
    cnt = np.convolve(np.ones(len(x)), np.ones(w), "full")[:len(x)]
    out = c / np.maximum(cnt, 1e-9)
    out[:w - 1] = np.nan
    out[~np.isfinite(out)] = np.nan
    return out


def load():
    uni = pickle.load(open(os.path.join(CACHE, "uni.pkl"), "rb"))
    names = json.load(open(os.path.join(CACHE, "names.json"), encoding="utf-8"))
    ind = json.load(open(os.path.join(CACHE, "sina_ind.json"), encoding="utf-8"))
    return uni, names, ind


def build(uni, names):
    codes, keep = [], []
    for c in sorted(uni):
        if c.startswith(("688", "689", "4", "8", "920")):
            continue
        if len(uni[c]) < 80:
            continue
        nm = names.get(c) or ""
        if "ST" in nm or "退" in nm:
            continue
        codes.append(c)
        keep.append(uni[c])
    cal = sorted({r[0] for rs in keep for r in rs})
    di = {d: i for i, d in enumerate(cal)}
    n, T = len(codes), len(cal)
    O = np.full((n, T), np.nan, np.float32)
    C = np.full((n, T), np.nan, np.float32)
    H = np.full((n, T), np.nan, np.float32)
    L = np.full((n, T), np.nan, np.float32)
    V = np.full((n, T), np.nan, np.float32)
    A = np.full((n, T), np.nan, np.float32)
    for i, rs in enumerate(keep):
        for r in rs:
            t = di[r[0]]
            O[i, t], C[i, t], H[i, t], L[i, t] = r[1], r[2], r[3], r[4]
            V[i, t], A[i, t] = r[5], r[6]
    return codes, cal, O, C, H, L, V, A


def indicators(C, H, L, V, A):
    ma5, ma10, ma20, ma60 = (_roll(C, w) for w in (5, 10, 20, 60))
    av20 = _roll(A, 20)
    v5, v20 = _roll(V, 5), _roll(V, 20)
    pc = np.concatenate([np.full((C.shape[0], 1), np.nan, np.float32), C[:, :-1]], axis=1)
    tr = np.maximum(H - L, np.maximum(np.abs(H - pc), np.abs(L - pc)))
    atr = _roll(tr, 14)
    mom120 = np.full_like(C, np.nan)
    mom120[:, 130:] = C[:, 120:-10] / C[:, 130:] - 1     # 跳段: 剔除最近10日
    r5 = np.full_like(C, np.nan)
    r5[:, 5:] = C[:, 5:] / C[:, :-5] - 1
    r20 = np.full_like(C, np.nan)
    r20[:, 20:] = C[:, 20:] / C[:, :-20] - 1
    bias = C / ma20 - 1
    ret1 = np.full_like(C, np.nan)
    ret1[:, 1:] = C[:, 1:] / C[:, :-1] - 1
    vol20 = _roll(ret1, 20)
    vr = v5 / v20
    ma20_up = np.full_like(C, np.nan)
    ma20_up[:, 5:] = ma20[:, 5:] > ma20[:, :-5]
    return dict(ma5=ma5, ma10=ma10, ma20=ma20, ma60=ma60, av20=av20, atr=atr,
                mom120=mom120, r5=r5, r20=r20, bias=bias, vol20=vol20, vr=vr,
                ma20_up=ma20_up)


def _z(X):
    m = np.nanmean(X, axis=0, keepdims=True)
    s = np.nanstd(X, axis=0, keepdims=True)
    return (X - m) / np.where(s > 1e-12, s, 1.0)


def daily_candidates(codes, ind, K, C):
    """每日候选排序(TopN_CAND) + 全市场等权指数门控, 只做一次供各组复用"""
    n, T = K["ma20"].shape
    # 全市场等权指数(中位日收益累乘) -> MA20 门控
    prev = np.concatenate([np.full((n, 1), np.nan), C[:, :-1]], axis=1)
    rr = np.nanmedian(C / prev - 1, axis=0)
    rr = np.nan_to_num(rr, nan=0.0)
    mkt = np.cumprod(1 + rr)
    mkt_ma20 = R_roll_1d(mkt, 20)
    mkt_ok = mkt > mkt_ma20
    gate = (~np.isnan(K["ma20"])) & (~np.isnan(K["ma60"])) & (K["ma20_up"] == 1) \
        & (K["mom120"] >= 0) & (K["bias"] <= 0.15) & (K["r5"] <= 0.06) \
        & (K["r20"] <= 0.45) & (K["av20"] >= 1.0) & (K["ma20"] > 0)   # 成交额单位: 亿元(>=1亿)
    # 行业动量分位(brank): 行业内r20均值 -> 全行业分位 -> 映射回个股
    order, scores = [], []
    codes_arr = np.array(codes)
    for t in range(T):
        g = gate[:, t]
        if g.sum() < 20:
            order.append([])
            scores.append(np.zeros(n, np.float32))
            continue
        r20t = K["r20"][:, t]
        acc = {}
        for i in np.where(g)[0]:
            s = ind.get(codes_arr[i])
            if s:
                acc.setdefault(s, []).append(r20t[i])
        sec_mean = {s: float(np.nanmean(v)) for s, v in acc.items() if len(v) >= 3}
        if len(sec_mean) >= 5:
            vals = np.array(sorted(sec_mean.values()))
            brank = np.full(n, np.nan, np.float32)
            for i in np.where(g)[0]:
                s = ind.get(codes_arr[i])
                if s in sec_mean:
                    brank[i] = np.searchsorted(vals, sec_mean[s]) / len(vals)
        else:
            brank = np.full(n, 0.5, np.float32)
        Z = {
            "mom": _z(np.nan_to_num(K["mom120"][:, t])),
            "rev": _z(np.nan_to_num(-K["r20"][:, t])),
            "vol": _z(np.nan_to_num(-K["vol20"][:, t])),
            "pull": _z(np.nan_to_num(-K["bias"][:, t])),
            "vr": _z(np.nan_to_num(K["vr"][:, t])),
            "brank": np.nan_to_num(brank - 0.5),
        }
        score = (0.5 * Z["mom"] + 1.0 * Z["rev"] + 1.0 * Z["vol"]
                 + 0.5 * Z["pull"] + 0.5 * Z["vr"] + 0.5 * Z["brank"])
        idx = np.where(g)[0]
        idx = idx[np.argsort(-score[idx])][:TOPN_CAND]
        order.append([int(i) for i in idx])
        scores.append(score.astype(np.float32))
    return order, mkt_ok, np.array(scores)


def run_portfolio(codes, cal, O, C, H, L, K, cand, params, ind, mkt_ok, scores=None):
    n, T = C.shape
    cidx = {c: i for i, c in enumerate(codes)}
    cash = CAPITAL
    pos = {}          # code -> {i, sh, cost, hmax, hold_d}
    equity = []
    trades, hits = 0, 0
    closed_pnls = []
    hold_sum, hold_n = 0, 0
    stuck_days, pos_days = 0, 0
    ts_d, ts_g = params.get("ts_d"), params.get("ts_g", 0.05)
    ck = params.get("chand_k", CHAND_K)
    start_t = 60
    if params.get("days"):
        start_t = max(60, T - 1 - int(params["days"]))
    for t in range(start_t, T - 1):
        # ---- 方案B: 预判"最佳新候选"与"最该让位的横盘持仓"(满仓且有机会时) ----
        repl_c, newi = None, None
        if params.get("replace") and mkt_ok[t] and cand[t] and scores is not None:
            rdp = params.get("rd", 20)
            rgp = params.get("rg", 0.05)
            gap = params.get("gap", 0.5)
            for _i in cand[t]:
                if codes[_i] not in pos:
                    newi = _i
                    break
            if newi is not None:
                cands = []
                for c, p in pos.items():
                    hh = max(p["hmax"], float(C[p["i"], t]) if not np.isnan(C[p["i"], t]) else 0)
                    if p["hold_d"] + 1 >= rdp and (hh / p["cost"] - 1) < rgp:
                        cands.append((float(scores[t, p["i"]]), c))
                if cands:
                    sc, cc = min(cands)
                    if float(scores[t, newi]) - sc >= gap:
                        repl_c = cc
        # ---- T日收盘决策卖出 ----
        for c in list(pos):
            p = pos[c]
            i = p["i"]
            if np.isnan(C[i, t]):
                continue
            px = float(C[i, t])
            p["hold_d"] += 1
            p["hmax"] = max(p["hmax"], px)
            why = None
            ent = p["cost"]
            pf = px / ent - 1
            # 吊灯
            w0 = max(0, t - CHAND_N + 1)
            hh = np.nanmax(C[i, w0:t + 1])
            at = K["atr"][i, t]
            if not np.isnan(at) and px < hh - ck * at:
                why = "吊灯止损"
            if not why and params.get("prod"):
                # 生产口径: 阶梯止盈按最高浮盈取档, 线=成本×倍数, 收盘<=线触发(与quant同源)
                pfh_ = p["hmax"] / ent - 1
                for th_, mult_ in ((0.30, 1.15), (0.15, 1.10), (0.06, 1.06)):
                    if pfh_ >= th_:
                        if px <= ent * mult_:
                            why = "阶梯止盈(成本锁利)"
                        break
            if not why and not params.get("prod"):
                for th, bw in TRAIL_TIERS:
                    if pf >= th:
                        if TRAIL_COST:
                            # 成本锁利: 最高浮盈曾达该档 -> 线=成本×(1+带宽), 跌破即卖
                            if p["hmax"] >= ent * (1 + bw) and px <= ent * (1 + bw):
                                why = "移动止盈(成本锁利)"
                        elif px <= p["hmax"] * (1 - bw):
                            why = "移动止盈"
                        break
            if not why:
                pfh = p["hmax"] / ent - 1
                for th, ln in STOP_TIERS:
                    if pfh >= th:
                        if px < ent * ln:
                            why = "阶梯止损"
                        break
            if not why and ts_d and p["hold_d"] >= ts_d \
                    and (p["hmax"] / ent - 1) < ts_g:
                why = "时间成本"
            if not why and repl_c == c:
                why = "时间成本替换"
            if why:
                o = float(O[i, t + 1])
                if not np.isnan(o):
                    amt = p["sh"] * o
                    proceeds = amt * (1 - FEE_SELL)
                    cash += proceeds
                    closed_pnls.append(proceeds - p["sh"] * p["cost"])
                    trades += 1
                    hold_sum += p["hold_d"]
                    hold_n += 1
                    if why == "时间成本":
                        hits += 1
                    del pos[c]
        # ---- T+1 开盘买入(大盘门控 + 每日限额) ----
        buys = 0
        for i in (cand[t] if mkt_ok[t] else []):
            if len(pos) >= MAX_HOLD or buys >= MAX_BUY_PER_DAY:
                break
            c = codes[i]
            if c in pos:
                continue
            sec = ind.get(c)
            if sec and sum(1 for x in pos.values() if x.get("sec") == sec) >= MAX_PER_IND:
                continue
            o = float(O[i, t + 1])
            if np.isnan(o) or o <= 0:
                continue
            if params.get("entry_guard"):
                # 2026-12-23 方案A: 买入执行前复核吊灯线(与出场同源), 成交价<=线则取消买入
                w0_ = max(0, t - CHAND_N + 1)
                hh_ = np.nanmax(C[i, w0_:t + 1])
                at_ = K["atr"][i, t]
                if not np.isnan(at_) and o <= hh_ - ck * at_:
                    continue
            room = MAX_HOLD - len(pos)
            budget = cash / room if room else 0
            sh = int(budget / o / 100) * 100
            if sh < 100:
                continue
            amt = sh * o
            if amt > cash:
                continue
            cash -= amt * (1 + FEE_BUY)
            pos[c] = {"i": i, "sh": sh, "cost": o * (1 + FEE_BUY), "hmax": o,
                      "hold_d": 0, "sec": sec}
            trades += 1
            buys += 1
        mv = sum(p["sh"] * float(C[p["i"], t]) for p in pos.values()
                 if not np.isnan(C[p["i"], t]))
        # 资金锁死统计: 持有>=20日且期间最高涨幅<5%的持仓天数占比
        for p in pos.values():
            pos_days += 1
            if p["hold_d"] >= 20 and (p["hmax"] / p["cost"] - 1) < 0.05:
                stuck_days += 1
        equity.append(cash + mv)
    eq = np.array(equity)
    peak = np.maximum.accumulate(eq)
    mdd = float(np.max((peak - eq) / peak)) if len(eq) else 0.0
    days = len(eq)
    total = float(eq[-1] / CAPITAL - 1) if days else 0.0
    ann = (1 + total) ** (243 / days) - 1 if days else 0.0
    wins = [x for x in closed_pnls if x > 0]
    losses = [x for x in closed_pnls if x <= 0]
    return dict(total=total, ann=ann, mdd=mdd, trades=trades, hits=hits,
                days=days, avg_hold=hold_sum / hold_n if hold_n else 0.0,
                stuck=stuck_days / pos_days if pos_days else 0.0,
                pos_days=pos_days, n_closed=len(closed_pnls),
                win_rate=len(wins) / len(closed_pnls) if closed_pnls else 0.0,
                pf=(sum(wins) / abs(sum(losses))) if losses and sum(losses) else None)


def main():
    uni, names, ind = load()
    codes, cal, O, C, H, L, V, A = build(uni, names)
    print(f"宇宙 {len(codes)} 只 / {len(cal)} 交易日 ({cal[0]} ~ {cal[-1]})")
    K = indicators(C, H, L, V, A)
    print("候选计算中(每日截面)...")
    cand, mkt_ok, scores = daily_candidates(codes, ind, K, C)
    print(f"有候选的交易日: {sum(1 for x in cand if x)} / {len(cand)}"
          f"  门控放行: {int(np.nansum(mkt_ok))} / {len(mkt_ok)}\n")

    rows = []
    for label, params in GRID:
        r = run_portfolio(codes, cal, O, C, H, L, K, cand, params, ind, mkt_ok, scores)
        rows.append((label, r))
        print(f"{label} 完成")

    base = rows[0][1]["total"]
    print(f"\n{'组别':<20}{'总收益':>10}{'Δ收益':>9}{'年化':>9}{'MDD':>9}"
          f"{'交易':>7}{'时间退出':>9}{'均持仓':>8}{'锁死占比':>9}")
    print("-" * 94)
    for label, r in rows:
        print(f"{label:<20}{r['total']:>9.2%}{r['total'] - base:>+9.2%}"
              f"{r['ann']:>9.2%}{r['mdd']:>9.2%}{r['trades']:>7}{r['hits']:>9}"
              f"{r['avg_hold']:>8.1f}{r['stuck']:>9.2%}")


if __name__ == "__main__":
    main()
