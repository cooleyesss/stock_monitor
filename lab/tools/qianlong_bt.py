# -*- coding: utf-8 -*-
"""潜龙战法近3个月可行性回测(lab隔离工具, 2026-12-21)
=====================================================================
数据:
  - data/cache/succ/uni.pkl  {代码:[[日期,开,收,高,低,量,额],...]}(2025-08~2026-12-07)
  - data/cache/kline180/101_*.json  已补齐全市场日K至最新(叠加到uni.pkl之后)
  - data/cache/kline180/101_999999.json 上证指数(交易日历 + 大势MA20过滤)
窗口: 近60个交易日(约3个月), 截止上一完整交易日(盘前运行自动剔除当日形成中bar)
口径:
  - 规则内核复用 quant/qianlong.py(与生产同源), T日收盘出信号 -> T+1开盘买入(无未来函数)
  - 出场: 收盘跌破生命线 -> 次日开盘卖出; 或持有满MAX_HOLD个交易日收盘卖出
  - 费用: common/fees.py(佣金/过户费/卖出印花税, 10万名义本金)
输出: 控制台汇总 + data/lab/qianlong_bt.json
用法: python -m lab.tools.qianlong_bt [--days 60]
"""
import argparse
import datetime
import json
import os
import pickle
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import config_quant as config            # noqa: E402
from common import fees                  # noqa: E402
from quant import qianlong               # noqa: E402

CACHE = os.path.join("data", "cache", "succ")
KDIR = os.path.join(config.KLINE_CACHE_DIR)
OUT = os.path.join(config.DATA_DIR, "lab", "qianlong_bt.json")
IDX_FILE = os.path.join(KDIR, "101_999999.json")
MAX_HOLD = 20                            # 最长持有交易日(超时收盘卖出)
CAPITAL = 100000.0

VARIANTS = [
    ("基准(大势MA20过滤)", {}),
    ("关闭大势过滤", {"QL_MKT_FILTER_EN": False}),
    ("缩量阈值0.60", {"QL_SHRINK_X": 0.60}),
    ("缩量阈值0.80", {"QL_SHRINK_X": 0.80}),
    ("低位窗口120日", {"QL_LOW_LOOKBACK": 120}),
    ("爆量换手硬条件", {"QL_VOLTURN_HARD": True}),
]


def _load_idx():
    """上证日K; 盘中(15:00前)剔除当日未完成bar"""
    now = datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    try:
        bars = json.load(open(IDX_FILE, encoding="utf-8")).get("bars") or []
    except Exception:
        bars = []
    bars = [b for b in bars if str(b.get("dt", ""))[:10] <= today]
    if now.hour < 15:
        bars = [b for b in bars if str(b["dt"])[:10] < today]
    return bars


def _merge_bars(rs, cbars, end_dt):
    """uni.pkl历史 + 刷新缓存尾部 -> 统一bar list(dict); 复权口径不一致时按重叠日比例缩放"""
    bars = []
    for r in (rs or []):
        d = str(r[0])[:10]
        if d > end_dt:
            continue
        bars.append({"dt": d, "open": float(r[1]), "close": float(r[2]),
                     "high": float(r[3]), "low": float(r[4]),
                     "vol": float(r[5] or 0.0), "amount": float(r[6] or 0.0)})
    cb = [b for b in (cbars or []) if str(b.get("dt", ""))[:10] <= end_dt]
    if not cb:
        return bars
    if not bars:
        return [{"dt": str(b["dt"])[:10], "open": float(b["open"]),
                 "close": float(b["close"]), "high": float(b["high"]),
                 "low": float(b["low"]), "vol": float(b.get("vol") or 0.0),
                 "amount": float(b.get("amount") or 0.0)} for b in cb]
    last = bars[-1]["dt"]
    ov = {b["dt"]: b["close"] for b in bars[-8:]}
    scale = 1.0
    for b in cb[::-1]:
        d = str(b["dt"])[:10]
        if d in ov and float(b["close"]) > 0:
            scale = ov[d] / float(b["close"])
            break
    for b in cb:
        d = str(b["dt"])[:10]
        if d <= last:
            continue
        bars.append({"dt": d, "open": round(float(b["open"]) * scale, 4),
                     "close": round(float(b["close"]) * scale, 4),
                     "high": round(float(b["high"]) * scale, 4),
                     "low": round(float(b["low"]) * scale, 4),
                     "vol": float(b.get("vol") or 0.0),
                     "amount": float(b.get("amount") or 0.0)})
    return bars


def _stats(trades):
    """逐笔统计: n/胜率/均值/中位/盈亏比/最大单笔/平均持有/累计复利与回撤"""
    if not trades:
        return {"n": 0}
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    s = sorted(rets)
    med = (s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2)
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) < 0 else (
        float("inf") if wins else 0.0)
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= (1 + r)
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1)
    return {"n": len(rets), "win": round(len(wins) / len(rets), 4),
            "avg": round(sum(rets) / len(rets), 5), "median": round(med, 5),
            "pf": (round(pf, 2) if pf != float("inf") else None),
            "best": round(max(rets), 4), "worst": round(min(rets), 4),
            "avg_hold": round(sum(t["hold"] for t in trades) / len(trades), 2),
            "cum": round(eq - 1, 4), "mdd": round(mdd, 4)}


def _sim_trade(bars, sig_j, life, code, mode="life", fix_n=5, max_hold=MAX_HOLD):
    """信号日sig_j收盘确认 -> T+1开盘买入(无未来函数)
    mode: life=收盘破生命线次日开盘卖 / ma5=收盘破5日线次日开盘卖 / fix=固定持有N日收盘卖"""
    if sig_j + 1 >= len(bars):
        return None
    e = sig_j + 1
    prev_close = bars[sig_j]["close"]
    entry = bars[e]["open"]
    if entry <= 0 or prev_close <= 0:
        return None
    lp = qianlong._limit_ratio(code)
    if entry / prev_close - 1 >= lp - 0.005:       # 次日开盘一字/涨停无法买入
        return {"skip": "开盘涨停无法买入", "entry_dt": bars[e]["dt"]}
    exit_px, exit_j, why = None, None, ""
    if mode == "fix":
        exit_j = min(len(bars) - 1, e + fix_n - 1)
        exit_px, why = bars[exit_j]["close"], f"持有{fix_n}日"
    else:
        for d in range(e, min(len(bars) - 1, e + max_hold - 1) + 1):
            brk = False
            if mode == "life":
                brk = bars[d]["close"] < life
            else:                                  # ma5
                if d >= 4:
                    ma5 = sum(x["close"] for x in bars[d - 4:d + 1]) / 5.0
                    brk = bars[d]["close"] < ma5
            if brk:
                if d + 1 < len(bars):
                    exit_px, exit_j = bars[d + 1]["open"], d + 1
                    why = "破生命线" if mode == "life" else "破5日线"
                else:
                    exit_px, exit_j = bars[d]["close"], d
                    why = "破线(末日收盘)"
                break
            if d == e + max_hold - 1:
                exit_px, exit_j, why = bars[d]["close"], d, "满%d日超时" % max_hold
                break
        if exit_px is None:
            exit_px, exit_j, why = bars[-1]["close"], len(bars) - 1, "回测期末"
    buy_fee = fees.buy_fee(CAPITAL, code)
    sh = (CAPITAL - buy_fee) / entry
    sell_amt = sh * exit_px
    sell_fee = fees.sell_fee(sell_amt, code)
    net = (sell_amt - sell_fee) / CAPITAL - 1
    return {"entry_dt": bars[e]["dt"], "entry": round(entry, 3),
            "exit_dt": bars[exit_j]["dt"], "exit": round(exit_px, 3),
            "hold": exit_j - e + 1, "ret": round(net, 5), "why": why}


def _fwd_ret(bars, sig_j, h):
    """信号次日开盘买入, 持有h个交易日收盘(第h根)收益"""
    e = sig_j + 1
    if e >= len(bars) or e + h - 1 >= len(bars) or bars[e]["open"] <= 0:
        return None
    return bars[e + h - 1]["close"] / bars[e]["open"] - 1


def _eval_variant(bars_map, names, cal, end_dt, idx_bars):
    """单组参数下回放窗口内全部标的; 返回 episode/funnel/信号/交易"""
    dates = cal
    mkt_map = {d: qianlong.market_ok(idx_bars, d) for d in dates}
    win_start = dates[0]
    # 预热起点: 窗口起点前25个交易日(覆盖震荡15日+连板+断板)
    all_cal = [str(b["dt"])[:10] for b in idx_bars]
    ci = all_cal.index(win_start) if win_start in all_cal else 0
    warm_start = all_cal[max(0, ci - 25)] if all_cal else win_start
    episodes = {}          # key -> dict
    raw_sigs = 0
    scanned = 0
    stock_with_board = 0
    for code, bars in bars_map.items():
        if len(bars) < config.QL_MIN_BARS:
            continue
        scanned += 1
        # 预筛: 预热起点以来出现过涨停才可能属于潜龙战法
        has_lu = False
        prev_close = None
        for i, b in enumerate(bars):
            if b["dt"] < warm_start:
                prev_close = b["close"]
                continue
            if prev_close and i >= 1 and qianlong._is_limit_up(prev_close, b, code):
                has_lu = True
                break
            prev_close = b["close"]
        if not has_lu:
            continue
        stock_with_board += 1
        name = names.get(code, code)
        j_by_date = {}
        for i, b in enumerate(bars):
            j_by_date[b["dt"]] = i
        for d in dates:
            j = j_by_date.get(d)
            if j is None or j < 60:
                continue
            r = qianlong.evaluate(bars[:j + 1], code, name, idx_bars=idx_bars,
                                  rep_date=d, mkt_ok=mkt_map.get(d, True))
            if not r.get("stage"):
                continue
            key = (code, r.get("board_dt") or r.get("break_dt") or "")
            ep = episodes.setdefault(key, {
                "code": code, "name": name,
                "break_dt": r.get("break_dt") or "",
                "board_dt": r.get("board_dt") or "", "stages": set(),
                "max_osc": 0, "form_ok": False, "signal": "", "sig_date": "",
                "sig_j": None, "life": r.get("life"), "score": None,
                "reason": "", "last_stage": "", "last_date": ""})
            ep["stages"].add(r["stage"])
            if d >= ep["last_date"]:
                ep["last_stage"] = r["stage"]
                ep["last_date"] = d
            ep["max_osc"] = max(ep["max_osc"], r.get("osc_days") or 0)
            chk = r.get("checks") or {}
            if (chk.get("shrink") and chk.get("ma5_up") and chk.get("close_gt_ma5")
                    and chk.get("center_up")):
                ep["form_ok"] = True
            if r.get("stage") in ("试盘", "断板"):
                ep["max_osc"] = max(ep["max_osc"], 0)
            if r.get("signal"):
                raw_sigs += 1
                if not ep["signal"]:
                    ep["signal"] = r["signal"]
                    ep["sig_date"] = d
                    ep["sig_j"] = j
                    ep["life"] = r.get("life")
                    ep["score"] = r.get("score")
                    ep["reason"] = r.get("reason", "")
    # 漏斗汇总
    funnel = {"全市场可扫描标的": scanned, "含近期涨停(进入预筛)": stock_with_board,
              "低位涨停试盘_episodes": 0, "断板放量不崩_episodes": 0,
              "进入震荡守线_episodes": 0, "缩量5日线形态达标_episodes": 0,
              "A信号_episodes": 0, "B信号_episodes": 0, "超期降级_episodes": 0,
              "破线失败_episodes": 0, "震荡中未出信号_episodes": 0}
    trades = []
    skipped_buy = 0
    sig_eps = []
    for key, ep in episodes.items():
        st = ep["stages"]
        passed_board = bool(st & {"试盘", "断板", "洗盘", "A", "B", "超期"})
        if passed_board:
            funnel["低位涨停试盘_episodes"] += 1
        passed_break = bool(st & {"断板", "洗盘", "A", "B", "超期"})
        if passed_break:
            funnel["断板放量不崩_episodes"] += 1
        in_osc = bool(st & {"洗盘", "A", "B", "超期"})
        if in_osc:
            funnel["进入震荡守线_episodes"] += 1
        if ep["form_ok"]:
            funnel["缩量5日线形态达标_episodes"] += 1
        if ep["signal"]:
            funnel[f"{ep['signal']}信号_episodes"] += 1
            sig_eps.append(ep)
        elif "超期" in st:
            funnel["超期降级_episodes"] += 1
        elif passed_break and (ep["last_stage"] == "断板" or (
                ep["last_stage"] == "洗盘" and ep["last_date"] < end_dt)):
            funnel["破线失败_episodes"] += 1
        elif passed_break and ep["last_stage"] == "洗盘":
            funnel["震荡中未出信号_episodes"] += 1
    for ep in sig_eps:
        bars = bars_map[ep["code"]]
        tr = _sim_trade(bars, ep["sig_j"], ep["life"], ep["code"])
        if not tr:
            continue
        if tr.get("skip"):
            skipped_buy += 1
            continue
        tr.update({"code": ep["code"], "name": ep["name"],
                   "signal": ep["signal"], "sig_date": ep["sig_date"],
                   "score": ep["score"], "life": ep["life"],
                   "reason": ep["reason"]})
        trades.append(tr)
    trades.sort(key=lambda x: (x["entry_dt"], x["code"]))
    by_sig = {}
    for s in ("A", "B"):
        ts = [t for t in trades if t["signal"] == s]
        by_sig[s] = _stats(ts)
    # 纯信号前瞻收益(次日开盘买入 -> 第h日收盘, 不设止损)对照
    horizons = {}
    for h in (1, 3, 5, 10):
        vals = []
        for ep in sig_eps:
            r = _fwd_ret(bars_map[ep["code"]], ep["sig_j"], h)
            if r is not None:
                vals.append(r)
        horizons[str(h)] = _stats([{"ret": v, "hold": h} for v in vals])
    # 出场规则对照(原文只给"破生命线清仓", 量化建议补"跌破5日线减仓/清仓"; 加固定持有对照)
    exits = {}
    for label, mode, fix_n in (("破生命线(原文)", "life", 0),
                               ("破5日线", "ma5", 0),
                               ("固定持有5日", "fix", 5),
                               ("固定持有10日", "fix", 10)):
        ts = []
        for ep in sig_eps:
            tr = _sim_trade(bars_map[ep["code"]], ep["sig_j"], ep["life"],
                            ep["code"], mode=mode, fix_n=fix_n)
            if tr and not tr.get("skip"):
                ts.append(tr)
        exits[label] = _stats(ts)
    return {"funnel": funnel, "signals_raw": raw_sigs,
            "signal_episodes": len(sig_eps), "skipped_buy": skipped_buy,
            "trades_all": _stats(trades), "by_signal": by_sig,
            "horizons": horizons, "exits": exits,
            "episodes_n": len(episodes),
            "sample_trades": trades[:20]}


def run(days=60):
    names = json.load(open(os.path.join(CACHE, "names.json"), encoding="utf-8"))
    uni = pickle.load(open(os.path.join(CACHE, "uni.pkl"), "rb"))
    idx_bars = _load_idx()
    if not idx_bars:
        raise RuntimeError("上证日K不可用, 无法确定交易日历")
    cal_all = [str(b["dt"])[:10] for b in idx_bars]
    cal = cal_all[-days:]
    end_dt = cal[-1]
    bars_map = {}
    missing_cache = 0
    for code, rs in uni.items():
        name = names.get(code, code)
        if qianlong._is_st(name) or qianlong._no_permission(code):
            continue
        try:
            rec = json.load(open(os.path.join(KDIR, f"101_{code}.json"),
                                 encoding="utf-8"))
            cbars = rec.get("bars") or []
        except Exception:
            cbars = []
            missing_cache += 1
        bars = _merge_bars(rs, cbars, end_dt)
        if bars:
            bars_map[code] = bars
    idx_trim = [b for b in idx_bars if str(b["dt"])[:10] <= end_dt]
    out = {"window": {"start": cal[0], "end": end_dt, "days": len(cal),
                      "note": "盘中运行, 已剔除当日(2026-12-21)未完成bar; 截止上一完整交易日"},
           "data": {"universe": len(bars_map), "missing_cache": missing_cache},
           "params": {k: getattr(config, k) for k in (
               "QL_LOW_LOOKBACK", "QL_LOW_PRE_DAYS", "QL_LOW_PRE_MAX",
               "QL_LOW_POS_MAX", "QL_BODY_MIN", "QL_BOARDS_MAX", "QL_VOLTURN_X",
               "QL_VOLTURN_HARD", "QL_BREAK_DROP_MIN", "QL_BREAK_CLOSE_POS",
               "QL_SHRINK_X", "QL_OSC_MIN", "QL_OSC_MAX", "QL_TOUCH_TOL",
               "QL_PULLBACK_VOL_X", "QL_BREAKOUT_VOL_X", "QL_MKT_FILTER_EN",
               "QL_MKT_MA")},
           "benchmark_index": (round(
               idx_trim[-1]["close"]
               / next(b["close"] for b in idx_trim if str(b["dt"])[:10] == cal[0]) - 1, 4)
               if any(str(b["dt"])[:10] == cal[0] for b in idx_trim) else None),
           "variants": {}}
    # 基准 + 敏感性
    vars_out = {}
    for label, ov in VARIANTS:
        old = {k: getattr(config, k) for k in ov}
        try:
            for k, v in ov.items():
                setattr(config, k, v)
            res = _eval_variant(bars_map, names, cal, end_dt, idx_trim)
            vars_out[label] = res
            print(f"[变体] {label}: 信号episodes={res['signal_episodes']} "
                  f"交易={res['trades_all'].get('n', 0)} "
                  f"胜率={res['trades_all'].get('win', 0) * 100:.1f}% "
                  f"均值={res['trades_all'].get('avg', 0) * 100:+.2f}%", flush=True)
        finally:
            for k, v in old.items():
                setattr(config, k, v)
    out["variants"] = vars_out
    base = vars_out[VARIANTS[0][0]]
    out["baseline"] = base
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=list)
    return out


def _pct(x):
    return f"{x * 100:+.2f}%" if isinstance(x, (int, float)) else "-"


def main():
    ap = argparse.ArgumentParser(description="潜龙战法近3个月可行性回测")
    ap.add_argument("--days", type=int, default=60)
    a = ap.parse_args()
    out = run(a.days)
    w, b = out["window"], out["baseline"]
    print("\n" + "=" * 76)
    print(f"潜龙战法回测窗口: {w['start']} ~ {w['end']} ({w['days']}个交易日)")
    print(f"数据: 全市场标的 {out['data']['universe']}只 "
          f"(缺缓存回退uni.pkl: {out['data']['missing_cache']}只) | "
          f"同期上证 {_pct(out.get('benchmark_index'))}")
    print("-" * 76)
    print("漏斗(episode=一次完整试盘→断板→震荡事件):")
    for k, v in b["funnel"].items():
        print(f"  {k:<24} {v}")
    print("-" * 76)
    for tag in ("trades_all", "A", "B"):
        s = b["trades_all"] if tag == "trades_all" else b["by_signal"][tag]
        nm = "全部" if tag == "trades_all" else f"{tag}号买点"
        if not s.get("n"):
            print(f"{nm}: 无有效交易")
            continue
        pf = s["pf"] if s["pf"] is not None else "inf"
        print(f"{nm}: {s['n']}笔 胜率{s['win'] * 100:.1f}% 均值{s['avg'] * 100:+.2f}% "
              f"中位{s['median'] * 100:+.2f}% PF={pf} 最好{s['best'] * 100:+.1f}% "
              f"最差{s['worst'] * 100:+.1f}% 均持{s['avg_hold']:.1f}日 "
              f"累计{s['cum'] * 100:+.2f}% 回撤{s['mdd'] * 100:.1f}%")
    print(f"买点信号episodes={b['signal_episodes']} "
          f"(原始重复信号{b['signals_raw']}次, 次日开盘涨停跳过{b['skipped_buy']}笔)")
    print("-" * 76)
    print("纯信号前瞻收益(信号次日开盘买 -> 第h日收盘, 不设止损; 对照大盘同期):")
    for h, s in b["horizons"].items():
        if s.get("n"):
            print(f"  持有{h:>2}日: {s['n']}笔 均值{s['avg'] * 100:+.2f}% "
                  f"中位{s['median'] * 100:+.2f}% 胜率{s['win'] * 100:.1f}%")
    print("出场规则对照:")
    for label, s in b["exits"].items():
        if s.get("n"):
            print(f"  {label:<12} {s['n']:>3}笔 胜率{s['win'] * 100:5.1f}% "
                  f"均值{s['avg'] * 100:+6.2f}% 中位{s['median'] * 100:+6.2f}% "
                  f"PF={s['pf']} 累计{s['cum'] * 100:+7.2f}% 回撤{s['mdd'] * 100:5.1f}%")
    print("-" * 76)
    print("参数敏感性(全程只认次日开盘买入/破生命线次日开盘卖):")
    for label, r in out["variants"].items():
        s = r["trades_all"]
        if not s.get("n"):
            print(f"  {label:<18} 无交易 (信号episodes={r['signal_episodes']})")
            continue
        print(f"  {label:<18} {s['n']:>3}笔 胜率{s['win'] * 100:5.1f}% "
              f"均值{s['avg'] * 100:+6.2f}% 中位{s['median'] * 100:+6.2f}% "
              f"PF={s['pf']} 累计{s['cum'] * 100:+7.2f}% 回撤{s['mdd'] * 100:5.1f}% "
              f"信号episodes={r['signal_episodes']}")
    print(f"\nJSON已保存: {OUT}")


if __name__ == "__main__":
    main()
