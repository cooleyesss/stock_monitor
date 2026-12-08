# -*- coding: utf-8 -*-
"""主线承接判定回测(lab): common/succession.step 在历史日K上的回放
数据集(不入库) data/cache/succ/: uni.pkl {代码: [[日期,开,收,高,低,量,额],...]},
  names.json {代码: 名称}, sina_ind.json {代码: 行业}(行业归属用新浪行业近似, 实盘用东财涨停池自带行业)
口径: 每日收盘(≈14:45)判定; 龙头/中军按入池日收盘买入, 统计1/3/5日收益; 炸板数据历史不可得, 回放中不含
用法: python lab/tools/succession_bt.py [--list 日期...]   (数据集见 common/succession.py 说明, 需自行准备)"""
import json
import os
import pickle
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
import config_common as config          # noqa: E402
from common import succession           # noqa: E402

BASE = os.path.join("data", "cache", "succ")
START = "2025-12-01"
CASES = [("000158", "常山北明"), ("002242", "九阳股份"), ("000547", "航天发展"), ("000592", "平潭发展")]


def snaps(uni, names, ind):
    cal = sorted({r[0] for rs in uni.values() for r in rs})
    idx = {d: i for i, d in enumerate(cal)}
    out = [{"date": d, "zt": {}, "zb": [], "dt": [], "pct": {}, "sec_pct": {}} for d in cal]
    for c, rs in uni.items():
        st = "ST" in (names.get(c) or "")
        run, prev = 0, None
        for r in rs:
            if prev is not None and prev > 0 and not st:
                lim = 0.2 if c.startswith(("30", "68")) else 0.1
                t = out[idx[r[0]]]
                ret = r[2] / prev - 1
                t["pct"][c] = ret
                run = run + 1 if r[2] >= round(prev * (1 + lim), 2) - 0.0051 else 0
                if run:
                    t["zt"][c] = {"lb": run, "amount": (r[6] or r[5] * 100 * r[2]), "fund": 0,
                                  "sec": ind.get(c, "其他"), "name": names.get(c, c)}
                if ret <= -0.095:
                    t["dt"].append(c)
            elif st:
                run = 0
            prev = r[2]
    for t in out:
        acc = defaultdict(list)
        for c, p in t["pct"].items():
            if c in ind:
                acc[ind[c]].append(p)
        t["sec_pct"] = {s: sum(v) / len(v) for s, v in acc.items()}
    return out


def run(sn, quiet=True):
    sig, old = [], None
    for t in sn:
        if t["date"] < START:
            continue
        res = succession.step(old, t)
        old = res["old"]
        for role in ("leader", "mid"):
            x = res.get(role)
            if x:
                sig.append(dict(x, role=role, date=t["date"]))
        if not quiet:
            print(t["date"], "切换" if res["switch"] else "-", "旧龙", (old or {}).get("name"),
                  "|", res["note"], "| 龙头", (res.get("leader") or {}).get("name"),
                  "中军", (res.get("mid") or {}).get("name"))
    return sig


def stat(sn, sig, k):
    idx = {t["date"]: i for i, t in enumerate(sn)}
    v = []
    for s in sig:
        i = idx[s["date"]] + k
        if i < len(sn):
            v.append(sn[i]["pct"].get(s["code"]))
    v = [x for x in v if x is not None]
    return (sum(v) / len(v) * 100, sum(1 for x in v if x > 0) / len(v) * 100, len(v)) if v else (0, 0, 0)


if __name__ == "__main__":
    uni = pickle.load(open(os.path.join(BASE, "uni.pkl"), "rb"))
    names = json.load(open(os.path.join(BASE, "names.json"), encoding="utf-8"))
    ind = json.load(open(os.path.join(BASE, "sina_ind.json"), encoding="utf-8"))
    sn = snaps(uni, names, ind)
    if "--list" in sys.argv:
        days = sys.argv[sys.argv.index("--list") + 1:]
        run([t for t in sn if t["date"] <= max(days)], quiet=False)
        sys.exit()
    sig = run(sn)
    days = sum(1 for t in sn if t["date"] >= START)
    print(f"回放区间 {START} ~ {sn[-1]['date']}, 交易日 {days}")
    for role in ("leader", "mid"):
        s = [x for x in sig if x["role"] == role]
        if not s:
            print(role, "无信号")
            continue
        print(f"{'龙头' if role == 'leader' else '中军'} 入池{len(s)}次 "
              + "  ".join(f"{k}日{stat(sn, s, k)[0]:+.2f}%/胜{stat(sn, s, k)[1]:.0f}%" for k in (1, 3, 5)))
    base = [dict(code=c, date=t["date"]) for t in sn if t["date"] >= START for c in t["zt"]]
    print("基线:全部涨停股 " + "  ".join(f"{k}日{stat(sn, base, k)[0]:+.2f}%/胜{stat(sn, base, k)[1]:.0f}%" for k in (1, 3, 5)))
    hit = defaultdict(list)
    for s in sig:
        hit[s["code"]].append(f"{s['date'][5:]}({'龙' if s['role'] == 'leader' else '中'})")
    for c, n in CASES:
        print(f"  {n}: {hit.get(c) or '未出现过'}")
