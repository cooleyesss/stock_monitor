# -*- coding: utf-8 -*-
"""主线承接判定回测(lab): 公共策略 common/succession.step 在全市场日K上的历史回放 + 参数扫描
数据集(不入库) data/cache/succ/:
  codes.json 全A代码  names.json {代码:名称}  uni.pkl {代码: [[日期,开,收,高,低,量(手),额],...]}
  concepts.json {代码: [同花顺概念]}  —— 首次用 --fetch 重建(新浪日K, 约7分钟; 概念走项目ifind通道, 约10分钟)
回放口径与实盘一致: 每日收盘(≈14:45)判定, 候选入池后跟踪SUCC_TRACK_DAYS日; 收益=入池日收盘买入的累计涨跌
用法:
  python lab/tools/succession_bt.py                 当前参数回放 + 统计 + 指定案例命中情况
  python lab/tools/succession_bt.py --sweep         参数扫描
  python lab/tools/succession_bt.py --fetch         重建数据集
  python lab/tools/succession_bt.py --list 2026-11-26 2026-12-03   打印指定日期的信号"""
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
START = "2025-12-01"                    # 回放起点(数据集自2025-08起, 留足老龙头回看窗口)
CASES = [("000158", "常山北明", ["2026-11-18", "2026-11-26"]),      # 现在的常山承接
         ("002242", "九阳股份", ["2026-11-17", "2026-11-23"]),      # 最近的九阳承接
         ("000547", "航天发展", ["2026-02-03", "2026-02-25"]),      # 平潭之后成交的航天发展(滞后承接)
         ("000592", "平潭发展", ["2026-01-23", "2026-03-31"])]


def fetch():
    """重建数据集: 代码/名称(交易所官网) -> 新浪日K(4线程) -> 强势股概念(ifind)"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    import requests
    import akshare as ak
    codes, names = set(), {}
    df = ak.stock_info_sz_name_code(symbol="A股列表")
    for c, n in zip(df["A股代码"].astype(str), df["A股简称"]):
        codes.add(c)
        names[c] = n
    for sym in ("主板A股", "科创板"):
        df = ak.stock_info_sh_name_code(symbol=sym)
        for c, n in zip(df["证券代码"].astype(str), df["证券简称"]):
            codes.add(c)
            names[c] = n
    codes = sorted(c for c in codes if c[0] in "603")
    json.dump(codes, open(os.path.join(BASE, "codes.json"), "w"))
    json.dump(names, open(os.path.join(BASE, "names.json"), "w", encoding="utf-8"), ensure_ascii=False)

    def one(code):
        pre = ("sh" if code.startswith("6") else "sz") + code
        for a in range(3):
            try:
                j = requests.get(
                    "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
                    params={"symbol": pre, "scale": 240, "ma": "no", "datalen": 330},
                    timeout=10, headers={"User-Agent": "Mozilla/5.0",
                                         "Referer": "https://finance.sina.com.cn"}).json()
                if len(j) > 10:
                    return code, [[r["day"], float(r["open"]), float(r["close"]), float(r["high"]),
                                   float(r["low"]), float(r["volume"]) / 100.0, None] for r in j]
            except Exception:
                pass
            time.sleep(1)
        return code, None
    os.makedirs(BASE, exist_ok=True)
    uni = {}
    with ThreadPoolExecutor(4) as p:
        for c, rows in p.map(one, codes):
            if rows:
                uni[c] = rows
    pickle.dump(uni, open(os.path.join(BASE, "uni.pkl"), "wb"))
    print("日K", len(uni))


def load():
    uni = pickle.load(open(os.path.join(BASE, "uni.pkl"), "rb"))
    names = json.load(open(os.path.join(BASE, "names.json"), encoding="utf-8"))
    con = json.load(open(os.path.join(BASE, "concepts.json"), encoding="utf-8"))
    return uni, names, con


def snaps(uni, names):
    """逐日快照: [{"date","zt":{code:连板},"rets":{code:涨幅}}]; 连板由日K收盘价推算"""
    cal = sorted({r[0] for rs in uni.values() for r in rs})
    out = [{"date": d, "zt": {}, "rets": {}} for d in cal]
    idx = {d: i for i, d in enumerate(cal)}
    for c, rs in uni.items():
        st = "ST" in (names.get(c) or "")
        run, prev = 0, None
        for r in rs:
            if prev is not None and prev > 0:
                lim = 0.2 if c.startswith(("30", "68")) else (0.05 if st else 0.1)
                i = idx[r[0]]
                if not st:
                    out[i]["rets"][c] = r[2] / prev - 1
                    run = run + 1 if r[2] >= round(prev * (1 + lim), 2) - 0.0051 else 0
                    if run:
                        out[i]["zt"][c] = run
                elif run:
                    run = 0
            prev = r[2]
    return out


def run(sn, con, picks=None, quiet=True):
    """回放: 返回 (信号列表[(date, cand)], 承接池逐日跟踪{date: {code: [逐日涨跌]}})"""
    succession.set_concepts(con)
    sig, pool, hist = [], {}, []
    for t in sn:
        if t["date"] < START:
            hist.append(t)
            continue
        res = succession.step(hist, t)
        p = {}
        for c, e in pool.items():
            e["days"].append(t["rets"].get(c))
            if len(e["days"]) < config.SUCC_TRACK_DAYS:
                p[c] = e
        for r in res["cands"]:
            if r["code"] not in pool:
                pool[r["code"]] = e = dict(r, days=[])
                p[r["code"]] = e
                sig.append((t["date"], r, e))
        pool = p
        if not quiet:
            print(t["date"], "切换征兆" if res["switch"] else "-", len(t["zt"]), "涨停 | 断板龙头",
                  len(res["leaders"]), "| 候选", [(r["code"], r["lb"], r["sec"], r["sec_zt"]) for r in res["cands"]])
        hist.append(t)
    return sig


def stat(sig):
    """入池日收盘买入: 1/3/5日累计收益均值与胜率, 5日内最大单日涨幅均值"""
    def avg(k):
        v = [sum(x for x in e["days"][:k] if x is not None) for _, _, e in sig if len(e["days"]) >= k]
        return (sum(v) / len(v), sum(1 for x in v if x > 0) / len(v), len(v)) if v else (0, 0, 0)
    mx = [max([x for x in e["days"] if x is not None] or [0]) for _, _, e in sig]
    return avg(1), avg(3), avg(5), (sum(mx) / len(mx) if mx else 0)


def fmt(s, tag):
    (m1, w1, n1), (m3, w3, _), (m5, w5, _), mx = stat(s)
    return (f"{tag:<14} 信号{n1:>5}  1日{m1 * 100:+.2f}%/胜{w1 * 100:.0f}%  "
            f"3日{m3 * 100:+.2f}%/胜{w3 * 100:.0f}%  5日{m5 * 100:+.2f}%/胜{w5 * 100:.0f}%  "
            f"5日内最大单日{mx * 100:+.1f}%")


def cases(sig):
    hit = defaultdict(list)
    for d, r, e in sig:
        hit[r["code"]].append(d)
    for code, name, days in CASES:
        print(f"  {name}: 入池日 {[d[5:] for d in hit.get(code, [])] or '未入池'}"
              f" (关注日 {[d[5:] for d in days if d in hit.get(code, [])] or '均未命中'})")


if __name__ == "__main__":
    if "--fetch" in sys.argv:
        fetch()
        sys.exit()
    uni, names, con = load()
    sn = snaps(uni, names)
    if "--list" in sys.argv:
        days = sys.argv[sys.argv.index("--list") + 1:]
        sub = [t for t in sn if t["date"] <= max(days)]
        run(sub, con, quiet=False)
        sys.exit()
    sig = run(sn, con)
    print(f"回放区间 {START} ~ {sn[-1]['date']}, 交易日 {sum(1 for t in sn if t['date'] >= START)}")
    print(fmt(sig, "承接候选"))
    print(fmt([s for s in sig if s[1]["grade"] == 1], "  强承接档"))
    print(fmt([s for s in sig if s[1]["grade"] == 2], "  观察档"))
    bl = []                                # 基线: 同期全部低位涨停股(不做任何承接/板块筛选)
    for i, t in enumerate(sn):
        if t["date"] < START or i + config.SUCC_TRACK_DAYS >= len(sn):
            continue
        for c, lb in t["zt"].items():
            if lb <= config.SUCC_CAND_MAX_LB:
                bl.append((t["date"], c, {"days": [sn[j]["rets"].get(c) for j in range(i + 1, i + 6)]}))
    print(fmt(bl, "基线:低位涨停"))
    print("指定案例:")
    cases(sig)
    if "--sweep" in sys.argv:
        print("参数扫描:")
        grid = {"SUCC_SEC_MIN_DENS": [0.02, 0.03, 0.05, 0.08, 0.12, 0.2], "SUCC_SEC_MIN_ZT": [3],
                "SUCC_SEC_MIN_RET": [0.0], "SUCC_BREAK_MAX": [2, 3], "SUCC_LEADER_MIN_LB": [2, 3]}
        keys = list(grid)
        import itertools
        for vals in itertools.product(*(grid[k] for k in keys)):
            for k, v in zip(keys, vals):
                setattr(config, k, v)
            s = run(sn, con)
            if "--sweep" in sys.argv:
                got = {}
                for dd, r, _ in s:
                    got.setdefault(r["code"], []).append(dd)
                mark = "".join("✓" if day in got.get(c, []) else "✗"
                               for c, _, days in CASES for day in days[:2])
                print("  " + " ".join(f"{k[9:]}={getattr(config, k)}" for k in keys) + " | "
                      + fmt(s, "").strip() + " | 案例(常山11-18,11-26 九阳11-17,11-23 航天02-03,02-25 平潭01-23,03-31) " + mark)
            elif len(s) >= 30:
                print("  " + " ".join(f"{k[5:]}={getattr(config, k)}" for k in keys) + " | " + fmt(s, ""))
