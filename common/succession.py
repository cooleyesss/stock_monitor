# -*- coding: utf-8 -*-
"""主线承接判定(公共策略, 2026-12-07)
=========================================================================
回答"龙头是否正在切换、谁在承接主线", 供 ttrade 与 quant 共用(同一口径, 每日14:45调用一次)。
判定(step, 纯计算, 回测与实盘共用):
  ①老龙头: 近 SUCC_LOOKBACK 个交易日内出现过连板高度>=SUCC_LEADER_MIN_LB 的个股; 今日未涨停=断板,
    断板不超过 SUCC_BREAK_MAX 个交易日(再晚出现的新涨停不算同一次切换)
  ②龙头切换征兆: 存在断板老龙头 -> 才出承接候选; 有候选时 switch=True
  ③承接候选: 当日涨停的低位股(连板<=SUCC_CAND_MAX_LB, 自身不是高位老龙头), 且它所属的某个同花顺
    概念板块当日足够强: 概念内涨停家数>=SUCC_SEC_MIN_ZT、涨停占比>=SUCC_SEC_MIN_DENS、
    概念成分当日等权涨幅>=SUCC_SEC_MIN_RET(只有个股强而板块大跌的不算)
    按板块热度分档: 达到 SUCC_STRONG_* 的为强承接档(1), 否则为观察档(2)
  ④承接池: 候选入池, 自入池日起逐日记录涨跌, 跟踪 SUCC_TRACK_DAYS 个交易日后出池
概念归属: data/common/succession_concepts.json({代码: [同花顺概念]}, 强势股; 新面孔由 ifind 补查, 见 refresh_concepts)
用法: 子系统在14:45后调用 daily(now, dry)(结果落盘, 同一天幂等); 任意时刻 pool()/current() 读最近结果。
自检: python -m common.succession [--dry] [--date YYYY-MM-DD]
回测: python lab/tools/succession_bt.py"""
import datetime
import json
import os
import time

import config_common as config

DIR = os.path.join(config.DATA_DIR, "common")
STATE_FILE = os.path.join(DIR, "succession.json")
CONCEPTS_FILE = os.path.join(DIR, "succession_concepts.json")
GENERIC = ("样本股", "股通", "融资融券", "同花顺", "MSCI", "富时", "标普", "中证", "国证", "成份股",
           "成分股", "预增", "预盈", "预减", "预亏", "减持", "增持", "回购", "高送转", "昨日", "涨停",
           "破净", "参股", "举牌", "股权转让", "百日", "的新股")
_concepts, _members = {}, {}


def set_concepts(m):
    """设置概念归属 {code: [概念名]}; 剔除无主题意义的名册类概念, 并建立 概念->成分 反查"""
    global _concepts, _members
    _concepts = {c: [t for t in (v or []) if t and not any(g in t for g in GENERIC)]
                 for c, v in m.items()}
    _members = {}
    for c, ts in _concepts.items():
        for t in ts:
            _members.setdefault(t, []).append(c)


def load_concepts():
    try:
        set_concepts(json.load(open(CONCEPTS_FILE, encoding="utf-8")))
    except Exception:
        set_concepts({})
    return _concepts


# ================= 判定(纯计算, 不联网) =================
def step(hist, today):
    """hist: 往日快照(升序, 不含今日) [{"date", "zt": {code: 连板数}}];
    today: {"date", "zt": {code: 连板数}, "rets": {code: 当日涨幅}}(rets可缺: 缺则不校验板块涨幅)
    返回 {"date", "leaders": [断板老龙头code], "cands": [候选dict], "switch": bool}"""
    win = hist[-config.SUCC_LOOKBACK:]
    hi = {}                                    # code -> [最高连板, 最近一次涨停日在win中的下标]
    for i, h in enumerate(win):
        for c, lb in (h.get("zt") or {}).items():
            if c in hi:
                hi[c][0] = max(hi[c][0], lb)
                hi[c][1] = i
            else:
                hi[c] = [lb, i]
    zt = today.get("zt") or {}
    leaders = [c for c, (lb, i) in hi.items()
               if lb >= config.SUCC_LEADER_MIN_LB and c not in zt
               and len(win) - 1 - i < config.SUCC_BREAK_MAX]
    sec_zt = {}
    for c in zt:
        for t in _concepts.get(c) or ():
            sec_zt[t] = sec_zt.get(t, 0) + 1
    rets = today.get("rets") or {}
    if not leaders:                           # 无高位龙头断板 = 没有切换征兆, 不出承接候选
        return {"date": today["date"], "leaders": [], "cands": [], "switch": False}
    cands = []
    for c, lb in zt.items():
        if lb > config.SUCC_CAND_MAX_LB or hi.get(c, [0])[0] >= config.SUCC_LEADER_MIN_LB \
                or not _concepts.get(c):
            continue                           # 本身就是高位老龙头(即使回落到低位板)不算承接候选
        best = None
        link = [x for x in leaders if set(_concepts[c]) & set(_concepts.get(x) or ())]
        if config.SUCC_LINK_EN and not link:   # 开启时: 必须与断板龙头有共同概念(承接同一条主线)
            continue
        for t in _concepts[c]:                 # 板块强: 候选自己的概念里取当日最强的一个
            n = sec_zt.get(t, 0)
            size = len(_members[t])
            if n < config.SUCC_SEC_MIN_ZT or n < config.SUCC_SEC_MIN_DENS * size:
                continue                   # 板块不够强: 概念内涨停家数少/涨停占比低
            mem = [rets[m] for m in _members[t] if m in rets and m != c]
            ret = sum(mem) / len(mem) if mem else None
            if ret is not None and ret < config.SUCC_SEC_MIN_RET:
                continue                   # 板块大跌: 个股再强也不算
            # 分档: 1=强承接(板块很热), 2=观察(板块中等热度); 同一候选取更热的档与概念
            g = 1 if (n >= config.SUCC_STRONG_ZT and n >= config.SUCC_STRONG_DENS * size
                      and ret is not None and ret >= config.SUCC_STRONG_RET) else 2
            key = (g, n / size)
            if not best or key < best["_key"]:
                best = {"code": c, "lb": lb, "leader": link[0] if link else None, "sec": t,
                        "sec_zt": n, "sec_ret": ret, "grade": g, "_key": key}
        if best:
            best.pop("_key")
            cands.append(best)
    cands.sort(key=lambda r: (r["grade"], -r["sec_zt"], r["lb"]))
    return {"date": today["date"], "leaders": sorted(leaders), "cands": cands,
            "switch": bool(leaders) and bool(cands)}


# ================= 承接池跟踪 =================
def track(state, res, rets, names):
    """推进承接池: 已在池的标的记入今日涨跌, 满 SUCC_TRACK_DAYS 日出池; 新候选入池
    state: 承接池dict {code: {name, enter_date, days:[涨跌...], leader, sec, close}}
    rets: {code: 当日涨幅}; 返回本次新入池的候选列表"""
    n = config.SUCC_TRACK_DAYS
    for c in list(state):
        e = state[c]
        if e["enter_date"] != res["date"]:
            e["days"].append(rets.get(c))
            if len(e["days"]) >= n:
                e["done"] = True
                del state[c]
    new = []
    for r in res["cands"]:
        c = r["code"]
        if c in state:
            state[c]["hits"] = state[c].get("hits", 0) + 1
            continue
        state[c] = {"name": names.get(c, c), "enter_date": res["date"], "days": [], "hits": 1,
                    "lb": r["lb"], "grade": r.get("grade", 2), "sec": r["sec"], "sec_zt": r["sec_zt"]}
        new.append(r)
    return new


# ================= 实盘入口(14:45) =================
def _snapshot(rows, asof_hhmmss=None):
    """东财涨停池原始行 -> {code: 连板数}; asof给定时只保留该时点前封板且炸板不超限的"""
    zt = {}
    for x in rows or ():
        if asof_hhmmss and (int(x.get("fbt") or 999999) > asof_hhmmss
                            or int(x.get("zbc") or 0) > config.SUCC_MAX_ZB):
            continue
        zt[str(x["c"])] = int(x.get("lbc") or 1)
    return zt


def _sector_rets(rows):
    """概念成分当日涨幅 {code: pct}: 只查"当日涨停股所属概念"的成分, 100只一批"""
    from common import quotes
    need = set()
    for x in rows or ():
        for t in _concepts.get(str(x["c"])) or ():
            need.update(_members.get(t, []))
    need = sorted(need)
    out = {}
    for i in range(0, len(need), 100):
        try:
            out.update({c: q["pct"] / 100.0 for c, q in quotes.fetch_quotes(need[i:i + 100]).items()})
        except Exception:
            pass
    return out


def daily(now=None, dry=False, push=True):
    """14:45判定(每日一次, 幂等): 更新承接池并落盘; 返回状态dict(非交易日/无涨停数据返回None)
    dry: 不落盘不推送。推送内容: 龙头切换征兆与新入池候选(当日只推一次)"""
    from common import quotes
    now = now or datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    st = _load()
    if not dry and st.get("date") == today:
        return st
    # 两个子系统都会在14:45后调用: 用锁文件保证同一天只由先到的一方计算与推送
    lock = STATE_FILE + ".lock"
    if not dry and os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 900:
        return None
    if not dry:
        os.makedirs(DIR, exist_ok=True)
        open(lock, "w").close()
    if not _concepts:
        load_concepts()
    rows = quotes.fetch_zt_pool_rows(today)
    if not rows:
        return None
    miss = {str(x["c"]): x.get("n") for x in rows      # 新面孔的强势股补查概念归属
            if str(x["c"]) not in _concepts and x.get("n")}
    if miss:
        try:
            refresh_concepts(miss, deadline=time.time() + config.SUCC_IFIND_BUDGET)
        except Exception as e:
            print("[主线承接] 概念补查失败(不影响判定):", str(e)[:60])
    hist = {h["date"]: h for h in st.get("hist", [])}
    for i in range(1, config.SUCC_HIST_DAYS + 1):
        d = (now.date() - datetime.timedelta(days=i)).isoformat()
        if d not in hist:
            r = quotes.fetch_zt_pool_rows(d)
            if r:
                hist[d] = {"date": d, "zt": _snapshot(r)}
    hist = [hist[k] for k in sorted(hist) if k < today][-config.SUCC_HIST_DAYS:]
    zt = _snapshot(rows, int(now.strftime("%H%M%S")))
    res = step(hist, {"date": today, "zt": zt, "rets": _sector_rets(rows)})
    names = {str(x["c"]): x.get("n", "") for x in rows}
    pool = st.get("pool", {})
    codes = sorted(set(pool) | {r["code"] for r in res["cands"]} | set(res["leaders"]))
    rets = {}
    for i in range(0, len(codes), 100):
        try:
            for c, q in quotes.fetch_quotes(codes[i:i + 100]).items():
                rets[c] = q["pct"] / 100.0
                if q.get("name"):
                    names.setdefault(c, q["name"])
        except Exception:
            pass
    for r in res["cands"]:
        r["name"] = names.get(r["code"], r["code"])
        r["leader_name"] = names.get(r["leader"], r["leader"]) if r.get("leader") else None
    new = track(pool, res, rets, names)
    st = {"date": today, "updated": now.strftime("%Y-%m-%d %H:%M:%S"), "hist": hist,
          "switch": res["switch"], "leaders": [names.get(c, c) for c in res["leaders"]],
          "cands": res["cands"],
          "new": [r["code"] for r in new], "pool": pool, "zt_n": len(zt)}
    if not dry:
        _save(st)
        if push and (new or res["switch"]):
            from common import notify
            notify.send(f"🔁 主线承接 {config.SUCC_TIME} · {today}", format_result(st))
    return st


def _load():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {}


def _save(st):
    os.makedirs(DIR, exist_ok=True)
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


def current():
    """最近一次判定结果(文件); 超过3个自然日未更新返回None"""
    st = _load()
    try:
        age = (datetime.date.today() - datetime.date.fromisoformat(st["date"])).days
    except (KeyError, TypeError, ValueError):
        return None
    return st if 0 <= age <= 3 else None


def pool():
    """当前承接池 {code: 条目}(已剔除到期标的); 文件过期返回{}"""
    return dict((current() or {}).get("pool") or {})


def format_result(st):
    """判定结果(推送/日志用): 切换征兆 + 强承接候选 + 观察候选 + 承接池跟踪"""
    ls = "、".join(st.get("leaders", [])[:6]) or "无"
    lines = [f"龙头切换征兆: {'是' if st.get('switch') else '否'} | 断板老龙头: {ls}"]
    new = st.get("cands", [])
    pct = lambda v: "%.2f%%" % (v * 100) if v is not None else "n/a"
    for g, tag, cap in ((1, "强承接", 10), (2, "观察", 8)):
        rows = [r for r in new if r.get("grade") == g]
        if rows:
            lines.append(f"{tag}候选: " + " | ".join(
                f"{r.get('name') or r['code']}({r['lb']}板) {r['sec']} 涨停{r['sec_zt']}/板块{pct(r.get('sec_ret'))}"
                for r in rows[:cap]) + (f" …共{len(rows)}只" if len(rows) > cap else ""))
        elif g == 1:
            lines.append("强承接候选: 无")
    p = st.get("pool") or {}
    old = [e for e in p.values() if e["enter_date"] != st.get("date") and e.get("grade") == 1]
    if old:
        lines.append("强承接池跟踪: " + " | ".join(
            f"{e['name']}({e['enter_date'][5:]}入池)"
            f"{''.join('%+.0f ' % (x * 100) for x in e['days'] if x is not None)}"
            for e in old[:10]))
    lines.append(f"承接池共{len(p)}只(跟踪{config.SUCC_TRACK_DAYS}个交易日, 强承接"
                 f"{sum(1 for e in p.values() if e.get('grade') == 1)}只)")
    return "\n".join(lines)


# ================= 概念归属周更(ifind; 只查近期出现过2板以上的强势股) =================
def refresh_concepts(names, deadline=None):
    """names: {code: 名称} 待查股票; 结果合并写入CONCEPTS_FILE。返回新增条数"""
    from common import ifind
    if not ifind.available():
        return 0
    have = dict(_concepts) if _concepts else load_concepts()
    todo = sorted(c for c in names if c not in have and names[c])
    ns = list(todo)
    clean = {c: names[c].replace(" ", "") for c in ns}
    by = {clean[c]: c for c in ns}
    for i in range(0, len(ns), 10):
        if deadline and time.time() > deadline:
            break
        grp = ns[i:i + 10]
        try:
            head, rs = ifind._md_table(ifind.answer_tables(ifind.call(
                "stock", "get_stock_info",
                {"query": "、".join(clean[c] for c in grp) + "的所属同花顺概念指数"}))[0])
        except (RuntimeError, IndexError, KeyError):
            continue
        ci = ifind._col(head, "所属同花顺概念指数")
        for c in grp:
            have.setdefault(c, [])
        for r in rs:
            if ci is not None and len(r) > ci and r[1].replace(" ", "") in by:
                have[by[r[1].replace(" ", "")]] = [x.strip() for x in r[ci].split(",") if x.strip()]
    set_concepts(have)
    os.makedirs(DIR, exist_ok=True)
    json.dump(_concepts, open(CONCEPTS_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    return len(todo)


if __name__ == "__main__":
    import sys
    dry = "--dry" in sys.argv
    now = datetime.datetime.now()
    if "--date" in sys.argv:
        now = datetime.datetime.combine(
            datetime.date.fromisoformat(sys.argv[sys.argv.index("--date") + 1]),
            datetime.time(14, 45))
    s = daily(now=now, dry=dry, push=False)
    print(format_result(s) if s else "无涨停池数据(非交易日?)")
