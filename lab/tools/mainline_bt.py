# -*- coding: utf-8 -*-
"""主线脉络阈值回测(lab隔离工具, 2026-12-09)
=====================================================================
目的: 图片口径里的「逆势=大盘缩量下题材扩张」没有给阈值, 本脚本用半年窗口(120交易日)
定参, 只改参数选择, 不碰生产逻辑、不写任何 quant/ttrade 状态。

口径与限制(必须随结论一起披露):
  * 涨停家数历史: 东财官方池仅保留约15个交易日, 无法覆盖半年;
    故回测用**本地日K近似**(涨幅≥板别限制), 与官方口径存在约0.5x水平差,
    但环比变化方向一致 -> 只用于"环比阈值"选参, 不用于对外报绝对家数。
  * 收益标签: 上证指数 T+1/T+3/T+5 收盘相对 T 日收盘。
  * 无未来函数: 信号只用到 T 日收盘(含)数据。

用法: python -m lab.tools.mainline_bt [--days 120]
输出: 控制台阈值表 + data/common/mainline_bt.json
"""
import argparse
import json
import os

import config_common as config
from common import mkt_data

OUT = os.path.join(config.DATA_DIR, "common", "mainline_bt.json")
SHRINK_GRID = (0.85, 0.90, 0.95, 1.00)
EXPAND_GRID = (0.10, 0.20, 0.30)
FADE_RATIO = -0.35


def _series(days):
    """构造回测序列: [{dt, close, amt, zt, up_ratio}]"""
    res = mkt_data.load() or mkt_data.build(verbose=False)
    bars = (res.get("index") or {}).get("上证指数") or []
    br = {r["dt"]: r for r in (res.get("breadth") or [])}
    rows = []
    for b in bars:
        dt = str(b["dt"])[:10]
        if dt not in br:
            continue
        rows.append({"dt": dt, "close": float(b["close"]),
                     "amt": float(b.get("amount") or 0),
                     "zt": br[dt]["zt"], "up_ratio": br[dt]["up_ratio"],
                     "n": br[dt]["n"]})
    return rows[-days:] if days else rows


def _fwd(rows, i, h):
    if i + h >= len(rows) or rows[i]["close"] <= 0:
        return None
    return rows[i + h]["close"] / rows[i]["close"] - 1


def _stats(rets):
    rets = [r for r in rets if r is not None]
    if not rets:
        return {"n": 0}
    win = sum(1 for r in rets if r > 0) / len(rets)
    avg = sum(rets) / len(rets)
    worst = min(rets)
    return {"n": len(rets), "win": round(win, 3), "avg": round(avg, 5),
            "worst": round(worst, 5)}


def run(days=120):
    rows = _series(days)
    base = {h: _stats([_fwd(rows, i, h) for i in range(len(rows))]) for h in (1, 3, 5)}
    grid = []
    for sr in SHRINK_GRID:
        for ex in EXPAND_GRID:
            hit = []
            for i in range(1, len(rows)):
                if rows[i - 1]["amt"] <= 0:
                    continue
                shrink = rows[i]["amt"] < rows[i - 1]["amt"] * sr
                if not shrink or not rows[i - 1]["zt"]:
                    continue
                chg = rows[i]["zt"] / rows[i - 1]["zt"] - 1
                if chg >= ex:
                    hit.append(i)
            st = {str(h): _stats([_fwd(rows, i, h) for i in hit]) for h in (1, 3, 5)}
            grid.append({"shrink_ratio": sr, "expand": ex, "triggers": len(hit), **st})
    fade = []
    for i in range(1, len(rows)):
        if not rows[i - 1]["zt"]:
            continue
        if rows[i]["zt"] / rows[i - 1]["zt"] - 1 <= FADE_RATIO:
            fade.append(i)
    fade_st = {h: _stats([_fwd(rows, i, h) for i in fade]) for h in (1, 3, 5)}
    out = {"window": {"start": rows[0]["dt"] if rows else "", "end": rows[-1]["dt"] if rows else "",
                      "days": len(rows)},
           "baseline": {str(k): v for k, v in base.items()},
           "grid": grid, "fade": {"triggers": len(fade), **{str(k): v for k, v in fade_st.items()}},
           "caveat": "涨停家数为本地日K近似口径, 与东财官方池存在水平差, 仅用于环比阈值选参"}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    return out


def main():
    ap = argparse.ArgumentParser(description="主线脉络阈值回测")
    ap.add_argument("--days", type=int, default=120)
    a = ap.parse_args()
    o = run(a.days)
    w = o["window"]
    print(f"\n窗口 {w['start']} ~ {w['end']} ({w['days']}个交易日)")
    print(f"{'阈值组合':<26}{'触发':>5}{'1日均值':>10}{'1日胜率':>9}"
          f"{'3日均值':>10}{'3日胜率':>9}{'5日均值':>10}{'5日胜率':>9}")
    b = o["baseline"]
    print(f"{'全样本基线':<26}{w['days']:>5}"
          f"{b['1']['avg'] * 100:>9.2f}%{b['1']['win'] * 100:>8.0f}%"
          f"{b['3']['avg'] * 100:>9.2f}%{b['3']['win'] * 100:>8.0f}%"
          f"{b['5']['avg'] * 100:>9.2f}%{b['5']['win'] * 100:>8.0f}%")
    for g in o["grid"]:
        s1, s3, s5 = g["1"], g["3"], g["5"]
        label = f"缩量<{g['shrink_ratio']:.2f} 扩张>={g['expand'] * 100:.0f}%"
        if not s3.get("n"):
            print(f"{label:<26}{g['triggers']:>5}  样本不足")
            continue
        print(f"{label:<26}{g['triggers']:>5}"
              f"{s1['avg'] * 100:>9.2f}%{s1['win'] * 100:>8.0f}%"
              f"{s3['avg'] * 100:>9.2f}%{s3['win'] * 100:>8.0f}%"
              f"{s5['avg'] * 100:>9.2f}%{s5['win'] * 100:>8.0f}%")
    f = o["fade"]
    if f["3"].get("n"):
        print(f"\n退潮(涨停环比<=-35%) 触发{f['triggers']}次: "
              f"1日{f['1']['avg'] * 100:+.2f}%/胜率{f['1']['win'] * 100:.0f}%  "
              f"3日{f['3']['avg'] * 100:+.2f}%/胜率{f['3']['win'] * 100:.0f}%  "
              f"5日{f['5']['avg'] * 100:+.2f}%/胜率{f['5']['win'] * 100:.0f}%")
    print(f"\n注意: {o['caveat']}")
    print(f"结果: {OUT}")


if __name__ == "__main__":
    main()
