# -*- coding: utf-8 -*-
"""市场主线判定(公共策略, 2026-12-03)
=========================================================================
回答"当前市场主线是哪几个板块、是否已确认", 供量化选股优先在主线内择股(quant/strategies/mainline.py)。
判定方法(每日收盘后计算一次, 结果落盘 data/common/theme.json):
  ①跟踪板块: 行业板块 + 概念板块。板块日序列由成分股日K自建(不用数据商的板块均价, 其口径不稳定):
     成交额=成分股当日成交额合计; 涨幅指数=成分股日收益等权平均的累计(起点为1)
  ②截面打分(逐日, 只用截至当日的数据): 5/20/60日涨幅排名 + 近20日成交额占比相对前20日的变化,
    四项各取截面分位(0~1)后按 THEME_W 加权 = 综合分; 只对成交额占比达标(THEME_MIN_SHARE)
    且20日上涨的板块排名, 剔除小题材与下跌方向
  ③持续性确认: 当日综合分前 THEME_TOP_N 记为"当日居前"; 近 THEME_CONFIRM_DAYS 个交易日里
    居前不少于 THEME_CONFIRM_HITS 次且当日居前, 才认定为主线; 自当日向前连续居前的首日记为主线起点
成分股来源(概念归属每周刷新一次, 缓存7天):
  行业: ifind兜底宇宙(成交额前300按同花顺一级行业分组, 每行业成交额前15只)
  概念: 成交额榜前300只个股所属的同花顺概念, 按个股成交额汇总取前 THEME_IFIND_CONCEPT_N 个;
       ifind不可用时只有行业(东财行业板每板成交额前15只)
用法: 收盘后 refresh() 更新; 选股时 picks() 读取最近一次已确认的主线成分股(次日选股生效)。
局限: 阈值为首版经验值, 无回测依据; 板块成分按刷新当日口径, 历史回放存在成分变动偏差;
      板块序列只用成交额榜个股(非板块全部成分), 需要数据商接口可用。
自检: python -m common.theme [--dry] [--date YYYY-MM-DD]"""
import bisect
import datetime
import json
import os
import sys
import time

import config_common as config

DIR = os.path.join(config.DATA_DIR, "common")
STATE_FILE = os.path.join(DIR, "theme.json")
CONCEPTS_FILE = os.path.join(DIR, "theme_concepts.json")
NEED_BARS = 60                              # 60日动量所需最少日K根数
_GENERIC = ("样本股", "股通", "融资融券", "同花顺", "MSCI", "富时", "标普", "中证", "国证",
            "成份股", "成分股", "预增", "预盈", "预减", "预亏", "减持", "增持", "回购", "高送转",
            "昨日", "涨停", "破净", "参股", "举牌", "股权转让", "百日", "的新股")
STOCKS_N, BATCH = 300, 10                   # 概念发现用成交额榜前N只 / 每次查询主体数上限
POOL = "__pool__"                           # series中的股票池总成交额序列(非板块, 不参与排名)
MIN_MEMBERS = 5                             # 概念板块至少成员数(成交额池内)


def group_of(name):
    """板块归属的大方向(展示用); 归不进任何一组返回None"""
    for g, keys in config.THEME_GROUPS.items():
        if any(k in name for k in keys):
            return g
    return None


# ================= 判定(纯计算, 不联网; 供当日判定与历史回放共用) =================
def _pct_rank(vals):
    """截面分位: 值小于自己的板块占比(0~1), 并列取低值"""
    s = sorted(vals.values())
    n = len(s)
    return {k: (bisect.bisect_left(s, v) / (n - 1) if n > 1 else 0.5)
            for k, v in vals.items()}


def _score_at(series, d):
    """以d日为截止日的截面打分: 返回按综合分降序的[(name, row)]; series见judge"""
    w = config.THEME_W
    el = {}
    for name, s in series.items():
        if name == POOL:
            continue
        ds, cl, am = s["dt"], s["close"], s["amount"]
        i = bisect.bisect_right(ds, d) - 1
        if i < NEED_BARS or ds[i] != d or cl[i - 60] <= 0:
            continue
        el[name] = {"r5": cl[i] / cl[i - 5] - 1, "r20": cl[i] / cl[i - 20] - 1,
                    "r60": cl[i] / cl[i - 60] - 1,
                    "a20": sum(am[i - 19:i + 1]) / 20.0,
                    "ap": sum(am[i - 39:i - 19]) / 20.0}
    if not el:
        return []
    # 成交额占比的分母 = 跟踪股票池总成交额(build_series给出的POOL序列; 无则退回板块合计)。
    # 不能用"各板块成交额之和": 大概念相互重叠会把分母撑大, 窄而强的题材(如华为昇腾)会被误删
    tot = totp = None
    pool = series.get(POOL)
    if pool:
        i = bisect.bisect_right(pool["dt"], d) - 1
        if i >= 39 and pool["dt"][i] == d:
            tot = sum(pool["amount"][i - 19:i + 1]) / 20.0
            totp = sum(pool["amount"][i - 39:i - 19]) / 20.0
    if not tot or not totp:
        tot = sum(e["a20"] for e in el.values()) or 1.0
        totp = sum(e["ap"] for e in el.values()) or 1.0
    big = {}
    for n, e in el.items():
        e["share"] = e["a20"] / tot
        e["dshare"] = e["a20"] / tot - e["ap"] / totp
        if e["share"] >= config.THEME_MIN_SHARE and e["r20"] > config.THEME_MIN_R20:
            big[n] = e
    if not big:
        return []
    rk = {k: _pct_rank({n: e[k] for n, e in big.items()})
          for k in ("r5", "r20", "r60", "dshare")}
    for n, e in big.items():
        e["score"] = (w["m5"] * rk["r5"][n] + w["m20"] * rk["r20"][n]
                      + w["m60"] * rk["r60"][n] + w["amt"] * rk["dshare"][n])
    return sorted(big.items(), key=lambda kv: -kv[1]["score"])


def _uniq(xs):
    return list(dict.fromkeys(xs))


def judge(series, asof):
    """主线判定: series={name: {"kind","dt","close","amount"}}(各序列升序, 可含POOL总额序列),
    asof="YYYY-MM-DD"(只用该日及以前的数据)。返回dict(date/confirmed/main/top/theme/since/board_n/note)
    持续性按"大方向"统计(THEME_GROUPS归类, 归不进的板块自成一组): 同一大方向下的细分板块会轮动,
    但大方向会持续居前; 主线 = 已确认大方向下当日排名居前的板块"""
    series = {n: s for n, s in series.items() if n != POOL}
    days = sorted({d for s in series.values() for d in s["dt"] if d <= asof})
    days = days[-(NEED_BARS + config.THEME_CONFIRM_DAYS):]
    if not days or days[-1] != asof:
        return {"date": asof, "confirmed": False, "main": [], "top": [],
                "theme": None, "since": None, "board_n": len(series),
                "note": f"{asof}无板块数据"}
    grp = lambda n: group_of(n) or n
    ranked = {d: _score_at(series, d) for d in days}
    tops = {d: [n for n, _ in ranked[d][:config.THEME_TOP_N]] for d in days}
    gtops = {d: _uniq(grp(n) for n in tops[d]) for d in days}
    win = days[-config.THEME_CONFIRM_DAYS:]
    top = []
    for n, e in ranked[asof][:config.THEME_TOP_N + 5]:
        row = dict(e, name=n, kind=series[n]["kind"], group=grp(n))
        row["hits"] = sum(1 for d in win if n in tops[d])
        k = len(days) - 1
        while k >= 0 and n in tops[days[k]]:
            k -= 1
        row["since"] = (days[k + 1] if k + 1 < len(days) else days[0]) \
            if n in tops[asof] else None      # 当日未居前: 无"持续居前起点"
        top.append(row)
    ok = {g for g in gtops[asof]
          if sum(1 for d in win if g in gtops[d]) >= config.THEME_CONFIRM_HITS}
    main = [r for r in top if r["group"] in ok][:config.THEME_TOP_N + 2]
    gs = _uniq(r["group"] for r in main)
    g = gs[0] if gs else None
    k = len(days) - 1
    while g and k >= 0 and g in gtops[days[k]]:
        k -= 1
    return {"date": asof, "confirmed": bool(main), "main": main, "top": top,
            "theme": "、".join(gs) if gs else None, "board_n": len(series),
            "since": days[k + 1] if g else None, "note": ""}


def summarize(res):
    """判定结果一句话(日报/日志用)"""
    if not res:
        return "主线判定不可用"
    fmt = lambda r: (f"{r['name']}(5日{r['r5'] * 100:+.0f}%/20日{r['r20'] * 100:+.0f}%, "
                     f"额占池{r['share'] * 100:.1f}%)")
    if res["confirmed"]:
        return (f"主线已确认[{res['theme']}]: " + "、".join(r["name"] for r in res["main"])
                + f", 该方向自{res['since']}起持续居前; "
                + " | ".join(fmt(r) for r in res["main"]))
    cand = "、".join(fmt(r) for r in res["top"][:config.THEME_TOP_N]) or "无(无板块同时满足"
    return f"主线未确认(居前方向持续性不足): {cand}"


# ================= 跟踪股票池: 行业分组 + 概念归属(概念周缓存) =================
def _universe(deadline):
    """跟踪股票池(概念归属每周查一次, 缓存CONCEPTS_FILE) -> {code: {name, amount, industry, concepts}}
    行业归属: ifind兜底宇宙(成交额榜按同花顺一级行业分组, 缓存7天); 概念归属: 成交额榜前STOCKS_N只
    逐批查所属同花顺概念。ifind不可用时退回东财行业板(每板成交额前15只, 无概念)"""
    from common import ifind
    stocks, rec = {}, {}
    try:
        u = ifind._cache_get("universe", 7)
        if not u and ifind.available():
            u = ifind.universe()
        for bk, ms in (u or {}).get("members", {}).items():
            for m in ms:
                stocks[m["code"]] = {"name": m["name"], "amount": m["amount"],
                                     "industry": bk.split(":", 1)[-1], "concepts": []}
    except Exception as e:
        print(f"[主线] ifind宇宙不可用: {str(e)[:60]}")
    try:
        rec = json.load(open(CONCEPTS_FILE, encoding="utf-8"))
    except Exception:
        rec = {}
    for c, r in (rec.get("rows") or {}).items():
        s = stocks.setdefault(c, {"name": r["name"], "amount": r["amount"],
                                  "industry": None, "concepts": []})
        s["concepts"] = r["concepts"]
        s["amount"] = s["amount"] or r["amount"]
    fresh = bool(rec.get("rows")) and (
        datetime.datetime.now() - datetime.datetime.fromisoformat(rec["ts"])).days < 7
    if not fresh and ifind.available():
        try:
            for t in ifind.top_turnover(config.IFIND_UNIVERSE_TOPN):
                stocks.setdefault(t["code"], {"name": t["name"], "amount": t["amount"],
                                              "industry": None, "concepts": []})
        except RuntimeError as e:
            print(f"[主线] ifind成交额榜不可用: {str(e)[:60]}")
        ms = sorted(stocks.items(), key=lambda kv: -(kv[1]["amount"] or 0))[:STOCKS_N]
        rows = {}
        for i in range(0, len(ms), BATCH):
            if time.time() > deadline:
                break
            grp = ms[i:i + BATCH]
            try:
                head, rs = ifind._md_table(ifind.answer_tables(ifind.call(
                    "stock", "get_stock_info",
                    {"query": "、".join(m["name"] for _, m in grp)
                     + "的所属同花顺概念指数"}))[0])
            except (RuntimeError, IndexError):
                continue
            ci = ifind._col(head, "所属同花顺概念指数")
            by_name = {m["name"]: c for c, m in grp}
            for r in rs:
                if ci is None or len(r) <= ci or r[1] not in by_name:
                    continue
                c = by_name[r[1]]
                stocks[c]["concepts"] = [x.strip() for x in r[ci].split(",")
                                         if x.strip() and not any(g in x for g in _GENERIC)]
                rows[c] = {"name": r[1], "amount": stocks[c]["amount"],
                           "concepts": stocks[c]["concepts"]}
        if rows:
            os.makedirs(DIR, exist_ok=True)
            json.dump({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                       "rows": rows}, open(CONCEPTS_FILE, "w", encoding="utf-8"),
                      ensure_ascii=False)
    if not stocks and not ifind.available():     # 仅剩东财: 只有行业, 无概念
        try:
            from common import quotes
            for b in quotes.fetch_board_list("industry", 95):
                for m in quotes.fetch_board_members(b["bk"], 15):
                    stocks.setdefault(m["code"], {"name": m["name"], "amount": m["amount"],
                                                  "industry": b["name"], "concepts": []})
        except Exception as e:
            print(f"[主线] 东财行业宇宙不可用: {str(e)[:60]}")
    return stocks


def _boards(stocks):
    """跟踪板块 -> [(name, kind, [成分股代码])]: 行业全部 + 概念按成分成交额取前N(成员>=MIN_MEMBERS)"""
    ind, con, amt = {}, {}, {}
    for c, s in stocks.items():
        if s["industry"]:
            ind.setdefault(s["industry"], []).append(c)
        for n in s["concepts"]:
            con.setdefault(n, []).append(c)
            amt[n] = amt.get(n, 0.0) + (s["amount"] or 0.0)
    top = [n for n in sorted(amt, key=lambda n: -amt[n])[:config.THEME_IFIND_CONCEPT_N]
           if len(con[n]) >= MIN_MEMBERS]
    return ([(n, "行业", cs) for n, cs in ind.items()]
            + [(n, "概念", con[n]) for n in top])


# ================= 板块序列: 成分股日K自建(等权涨幅指数 + 成交额合计) =================
def _stock_rets(bars_by_code, asof):
    """个股日收益: {code: {date: (日收益, 成交额)}}; 只用asof及以前的bar"""
    out = {}
    for c, bars in bars_by_code.items():
        prev, d = None, {}
        for b in bars:
            dt = b["dt"][:10]
            if dt > asof:
                break
            if b["close"] > 0:
                if prev:
                    d[dt] = (b["close"] / prev - 1, b["amount"])
                prev = b["close"]
        out[c] = d
    return out


def build_series(boards, bars_by_code, asof):
    """由成分股日K构造板块序列(series, 供judge); 单日无成分数据的日期跳过"""
    rets = _stock_rets(bars_by_code, asof)
    series = {}
    for name, kind, codes in boards:
        ds, cl, am = [], [1.0], []
        for dt in sorted({d for c in codes if c in rets for d in rets[c]}):
            rs = [rets[c][dt] for c in codes if c in rets and dt in rets[c]]
            if not rs:
                continue
            ds.append(dt)
            cl.append(cl[-1] * (1 + sum(r[0] for r in rs) / len(rs)))
            am.append(sum(r[1] for r in rs))
        if len(ds) > NEED_BARS:
            series[name] = {"kind": kind, "dt": ds, "close": cl, "amount": am}
    if series:                                  # 跟踪股票池总成交额(成交额占比的分母)
        pd = sorted({d for r in rets.values() for d in r})
        pa = [sum(r[d][1] for r in rets.values() if d in r) for d in pd]
        series[POOL] = {"dt": pd, "amount": pa}
    return series


# ================= 主线成分股补全(供选股优先) =================
def _members(main, boards, stocks):
    """主线板块成分股 -> {code: name}: 跟踪股票池内成分 + 数据商全量成分
    (东财概念板/行业板按名称直查; 失败改ifind按概念/行业名查)"""
    from common import ifind, quotes
    out = {c: stocks[c]["name"] for _, _, cs in boards for c in cs}
    for r in main:
        got = []
        try:
            bk = quotes.fetch_board_bk_by_name(r["name"])
            if bk:
                got = quotes.fetch_board_members(bk, n=300)
        except Exception as e:
            print(f"[主线] 东财成分查询失败 {r['name']}: {str(e)[:60]}")
        if not got and ifind.available():
            try:
                got = ifind.search_stocks(
                    f"{r['name']}{'概念' if r['kind'] == '概念' else '行业'}的A股股票")
            except RuntimeError as e:
                print(f"[主线] ifind成分查询失败 {r['name']}: {str(e)[:60]}")
        for m in got:
            out[m["code"]] = m.get("name", m["code"])
    return out


# ================= 每日入口 =================
def compute(asof, stocks=None, bars_by_code=None, deadline=None):
    """计算截至asof的主线判定(不落盘); 返回判定结果dict(含members主线成分股)
    bars_by_code: {code: 日K bars}; 未给则按跟踪股票池从行情层取(带缓存, asof早于缓存起点时自动回放)"""
    deadline = deadline or time.time() + config.THEME_TIMEOUT
    stocks = stocks if stocks is not None else _universe(deadline)
    if not stocks:
        raise RuntimeError("跟踪股票池为空(ifind与东财行业板均不可用)")
    boards = _boards(stocks)
    if bars_by_code is None:
        from common import quotes
        bars_by_code = {}
        for c in stocks:
            if time.time() > deadline:
                break
            try:
                bars_by_code[c] = quotes.fetch_kline_bars_cached(c, klt=101, lmt=200)
            except Exception:
                pass
    series = build_series(boards, bars_by_code, asof)
    if len(series) < 20:
        raise RuntimeError(f"板块序列过少({len(series)}个)")
    res = judge(series, asof)
    res["generated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    res["members"] = _members(res["main"], boards, stocks) if res["confirmed"] else {}
    return res


def refresh(asof=None, save=True, now=None):
    """计算截至asof(默认最近交易日)的主线并落盘; 返回判定结果dict"""
    now = now or datetime.datetime.now()
    if not asof:                                # 默认: 收盘后取当日, 盘前/盘中取上一日
        d = now.date()
        asof = (d if now.hour >= 15 else d - datetime.timedelta(days=1)).isoformat()
    res = compute(asof, deadline=time.time() + config.THEME_TIMEOUT)
    if save:
        os.makedirs(DIR, exist_ok=True)
        json.dump(res, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"[主线] {res['board_n']}个板块 | {summarize(res)}")
    return res


def current():
    """最近一次判定结果(文件); 未生成或超过THEME_STALE_DAYS天未刷新返回None"""
    try:
        res = json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return None
    try:
        age = (datetime.date.today()
               - datetime.date.fromisoformat(res["date"])).days
    except (KeyError, TypeError, ValueError):
        return None
    return res if 0 <= age <= config.THEME_STALE_DAYS else None


def picks():
    """当前已确认的主线名称与成分股代码集合; 主线未确认/文件过期 -> (None, set())"""
    res = current()
    if not res or not res.get("confirmed") or not res.get("members"):
        return None, set()
    return [r["name"] for r in res["main"]], set(res["members"])


if __name__ == "__main__":
    dry = "--dry" in sys.argv
    asof = sys.argv[sys.argv.index("--date") + 1] if "--date" in sys.argv else None
    r = refresh(asof=asof, save=not dry)
    for row in r["top"]:
        print(f"  {row['name']:<10} {row['kind']} 综合{row['score']:.2f} "
              f"5日{row['r5'] * 100:+.1f}% 20日{row['r20'] * 100:+.1f}% "
              f"60日{row['r60'] * 100:+.1f}% 额占比{row['share'] * 100:.1f}% "
              f"({row['dshare'] * 100:+.1f}%) 居前{row['hits']}/{config.THEME_CONFIRM_DAYS} "
              f"自{row['since']}")
    print(f"  主线成分股 {len(r['members'])} 只")
