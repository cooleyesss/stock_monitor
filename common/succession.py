# -*- coding: utf-8 -*-
"""主线承接判定(公共策略, 2026-12-08 简化版)
=========================================================================
回答"旧龙是否衰竭、谁在领涨承接、新龙头和中军是谁", 供 ttrade 与 quant 共用(每日14:45调用一次)。
不扫描全市场个股, 只用三样数据: 东财涨停池/炸板池/跌停池(自带行业) + 行业板块当日涨跌幅。
判定(step, 纯计算, 回测与实盘共用):
  ①旧龙: 状态里只维护一只"当前旧龙"(市场连板最高的涨停股, 连板相同取封单大者)
  ②衰竭: 龙头衰竭 = 今日断板且当日涨幅<=SUCC_OLD_WEAK_PCT(或炸板/跌停);
         板块衰竭 = 旧龙所在行业今日无涨停, 或行业当日涨幅<=SUCC_SEC_WEAK_PCT, 或净涨停<=0
  ③承接: 旧龙衰竭当日(或其后SUCC_WAIT_DAYS个交易日内)找领涨板块: 行业当日涨幅排名靠前且
         涨停家数>=SUCC_LEAD_MIN_ZT、净涨停>0(板块强); 旧龙板块未衰竭时同一板块也算, 已衰竭则换板块
  ④选股: 龙头 = 板块内连板最高(相同取封单大)的涨停股; 中军 = 板块内成交额最大且非龙头的涨停股
     (成交额>=SUCC_MID_MIN_AMT)。两者进承接池, 自入池日起逐日跟踪 SUCC_TRACK_DAYS 个交易日; 新龙头成为新的旧龙
行业涨幅来源: 东财行业板块实时行情(板块名->BK代码->实时涨幅); 取不到时用"涨停家数/净涨停"代替排名。
用法: 子系统在14:45后调用 daily(now, dry)(结果落盘, 同一天幂等); 任意时刻 current()/pool() 读最近结果。
自检: python -m common.succession [--dry] [--date YYYY-MM-DD]
回测: python lab/tools/succession_bt.py"""
import datetime
import json
import os
import time

import config_common as config

DIR = os.path.join(config.DATA_DIR, "common")
STATE_FILE = os.path.join(DIR, "succession.json")


# ================= 判定(纯计算, 不联网) =================
def _key(zt, c):
    r = zt[c]
    return (r.get("lb", 1), r.get("fund") or 0)


def _as_old(code, zt):
    r = zt[code]
    return {"code": code, "name": r.get("name", code), "sec": r["sec"], "lb": r.get("lb", 1),
            "peak": r.get("lb", 1), "weak_days": 0}


def step(old, t):
    """old: 上一交易日留下的旧龙状态dict(无则None); t: 当日快照
    {"date", "zt": {code: {"lb","amount","fund","sec","name"}}, "zb": [code], "dt": [code],
      "pct": {code: 当日涨幅}, "sec_pct": {行业: 板块当日涨幅}}  (zb/dt/pct/sec_pct可缺)
    返回 {"date","old","dragon_weak","sec_weak","exhaust","lead":[行业dict],"leader","mid","switch","note"}"""
    zt = t.get("zt") or {}
    res = {"date": t["date"], "old": None, "dragon_weak": False, "sec_weak": False,
           "exhaust": False, "lead": [], "leader": None, "mid": None, "switch": False, "note": ""}
    if not zt:
        return res
    ztn = {}
    for r in zt.values():
        ztn[r["sec"]] = ztn.get(r["sec"], 0) + 1
    dt, zb, pct, spct = set(t.get("dt") or ()), set(t.get("zb") or ()), t.get("pct") or {}, t.get("sec_pct") or {}
    net = {s: n - sum(1 for c in zb if zt.get(c, {}).get("sec") == s) for s, n in ztn.items()}
    top = max(zt, key=lambda c: _key(zt, c))
    if not old:
        res["old"] = _as_old(top, zt)                # 没有旧龙: 以当日最高连板股建立(不是切换信号)
        return res
    oc = old["code"]
    if oc in zt:                                    # 旧龙今日仍涨停
        cur = zt[oc]
        if zt[top]["lb"] > cur["lb"]:               # 出现更高连板: 高位股易主
            res["old"] = _as_old(top, zt)
            res["note"] = f"高位股易主({zt[top].get('name', top)})"
            return res
        res["old"] = dict(old, lb=cur["lb"], peak=max(old.get("peak", 0), cur["lb"]), weak_days=0)
        return res
    if old.get("peak", 0) < config.SUCC_LEADER_MIN_LB:   # 从未达到龙头高度, 谈不上衰竭
        res["old"] = _as_old(top, zt)
        res["note"] = "旧龙高度不足, 重新建立"
        return res
    # ---- 今日断板: 判断龙头与板块是否衰竭 ----
    p = pct.get(oc)
    dragon_weak = oc in dt or oc in zb or p is None or p <= config.SUCC_OLD_WEAK_PCT
    sec = old["sec"]
    sp = spct.get(sec)
    sec_weak = (ztn.get(sec, 0) == 0 or net.get(sec, 0) < 0
                or (sp is not None and sp <= config.SUCC_SEC_WEAK_PCT))
    res.update(old=old, dragon_weak=dragon_weak, sec_weak=sec_weak, exhaust=dragon_weak)
    if not dragon_weak:                             # 断板但仍强势: 不算衰竭, 继续观察
        res["old"] = dict(old, weak_days=0)
        res["note"] = f"旧龙断板但仍强({p * 100:+.1f}%), 未衰竭"
        return res
    cands = [s for s, n in ztn.items()
             if n >= config.SUCC_LEAD_MIN_ZT and net.get(s, 0) > 0
             and (not sec_weak or s != sec)
             and (spct.get(s) is None or spct[s] >= config.SUCC_LEAD_PCT)]
    cands.sort(key=lambda s: (-(spct.get(s) if spct.get(s) is not None else -9), -ztn[s], -net[s]))
    res["lead"] = [{"sec": s, "zt": ztn[s], "net": net[s], "pct": spct.get(s)} for s in cands[:config.SUCC_LEAD_N]]
    if not cands:
        if old.get("weak_days", 0) < config.SUCC_WAIT_DAYS:    # 当天没找到 -> 次日再找
            res["old"] = dict(old, weak_days=old.get("weak_days", 0) + 1)
            res["note"] = "旧龙衰竭, 当日无领涨板块, 次日再找"
        else:
            res["old"] = _as_old(top, zt)
            res["note"] = "旧龙衰竭后无承接, 重新建立旧龙"
        return res
    s = cands[0]
    mem = [c for c in zt if zt[c]["sec"] == s]
    lc = max(mem, key=lambda c: _key(zt, c))
    res["leader"] = {"code": lc, "name": zt[lc].get("name", lc), "sec": s, "lb": zt[lc]["lb"],
                     "amount": zt[lc].get("amount")}
    rest = [c for c in mem if c != lc]
    if rest:
        mc = max(rest, key=lambda c: zt[c].get("amount") or 0)
        if (zt[mc].get("amount") or 0) >= config.SUCC_MID_MIN_AMT:
            res["mid"] = {"code": mc, "name": zt[mc].get("name", mc), "sec": s, "lb": zt[mc]["lb"],
                          "amount": zt[mc].get("amount")}
    res["switch"] = True
    res["old"] = _as_old(lc, zt)
    res["note"] = f"旧龙{old.get('name', oc)}衰竭, 承接板块{s}"
    return res


# ================= 承接池跟踪 =================
def track(state, res, rets):
    """推进承接池: 在池标的记入今日涨跌, 满 SUCC_TRACK_DAYS 日出池; 新龙头/中军入池。返回新入池条目"""
    for c in list(state):
        e = state[c]
        if e["enter_date"] != res["date"]:
            e["days"].append(rets.get(c))
            if len(e["days"]) >= config.SUCC_TRACK_DAYS:
                del state[c]
    new = []
    for role in ("leader", "mid"):
        r = res.get(role)
        if r and r["code"] not in state:
            state[r["code"]] = {"name": r["name"], "role": "龙头" if role == "leader" else "中军",
                                "sec": r["sec"], "enter_date": res["date"], "days": []}
            new.append(dict(r, role=role))
    return new


# ================= 实盘入口(14:45) =================
def _sector_pcts(names):
    """行业板块当日涨幅 {行业名: 涨幅}: 东财 板块名->BK代码->实时行情; 任一步失败返回{}"""
    from common import quotes
    bks = {}
    for n in names:
        try:
            bk = quotes.fetch_board_bk_by_name(n)
            if bk:
                bks["90." + bk] = n
        except Exception:
            pass
    out = {}
    for i in range(0, len(bks), 50):
        items = list(bks.items())[i:i + 50]
        try:
            for k, q in quotes.fetch_quotes([b for b, _ in items]).items():
                if isinstance(q.get("pct"), (int, float)):
                    out[dict(items).get(k, k)] = q["pct"] / 100.0
        except Exception:
            pass
    return out


def daily(now=None, dry=False, push=True):
    """14:45判定(每日一次, 幂等): 更新旧龙/承接池并落盘; 返回状态dict(无涨停数据返回None)
    dry: 不落盘不推送"""
    from common import quotes
    now = now or datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    st = _load()
    if not dry and st.get("date") == today:
        return st
    lock = STATE_FILE + ".lock"
    if not dry and os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 900:
        return None
    if not dry:
        os.makedirs(DIR, exist_ok=True)
        open(lock, "w").close()
    rows = quotes.fetch_pool_rows("zt", today)
    if not rows:
        return None
    asof = int(now.strftime("%H%M%S"))
    zt = {str(x["c"]): {"lb": int(x.get("lbc") or 1), "amount": x.get("amount") or 0,
                        "fund": x.get("fund") or 0, "sec": x.get("hybk") or "其他",
                        "name": (x.get("n") or "").replace(" ", "")}
          for x in rows
          if int(x.get("fbt") or 999999) <= asof and int(x.get("zbc") or 0) <= config.SUCC_MAX_ZB}
    zb = [str(x["c"]) for x in quotes.fetch_pool_rows("zb", today)]
    dt = [str(x["c"]) for x in quotes.fetch_pool_rows("dt", today)]
    old = st.get("old") if (st.get("date") or "") >= _prev_day(today, config.SUCC_STALE_DAYS) else None
    codes = sorted(set(([old["code"]] if old else []) + list(zt) + list((st.get("pool") or {}).keys())))
    pct = {}
    for i in range(0, len(codes), 100):
        try:
            pct.update({c: q["pct"] / 100.0 for c, q in quotes.fetch_quotes(codes[i:i + 100]).items()
                        if isinstance(q.get("pct"), (int, float))})
        except Exception:
            pass
    t = {"date": today, "zt": zt, "zb": zb, "dt": dt, "pct": pct,
         "sec_pct": _sector_pcts(sorted({r["sec"] for r in zt.values()}))}
    res = step(old, t)
    pool = st.get("pool") or {}
    new = track(pool, res, pct)
    st = {"date": today, "updated": now.strftime("%Y-%m-%d %H:%M:%S"), "old": res["old"],
          "result": {k: res[k] for k in ("dragon_weak", "sec_weak", "exhaust", "lead", "leader",
                                         "mid", "switch", "note")},
          "new": new, "pool": pool, "zt_n": len(zt)}
    if not dry:
        _save(st)
        if push and (new or res["exhaust"]):
            from common import notify
            notify.send(f"🔁 主线承接 {config.SUCC_TIME} · {today}", format_result(st))
    if not dry:
        try:
            os.remove(lock)
        except OSError:
            pass
    return st


def _prev_day(today, n):
    return (datetime.date.fromisoformat(today) - datetime.timedelta(days=n)).isoformat()


def _load():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {}


def _save(st):
    os.makedirs(DIR, exist_ok=True)
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


def current():
    """最近一次判定结果(文件); 超过 SUCC_STALE_DAYS 个自然日未更新返回None"""
    st = _load()
    try:
        age = (datetime.date.today() - datetime.date.fromisoformat(st["date"])).days
    except (KeyError, TypeError, ValueError):
        return None
    return st if 0 <= age <= config.SUCC_STALE_DAYS else None


def pool():
    """当前承接池 {code: 条目}(已剔除到期标的); 文件过期返回{}"""
    return dict((current() or {}).get("pool") or {})


def format_result(st):
    """判定结果(推送/日志用)"""
    r = st.get("result") or {}
    o = st.get("old") or {}
    if r.get("switch"):
        head = (f"龙头切换: 是 | 旧龙衰竭(龙头{'是' if r.get('dragon_weak') else '否'}/"
                f"板块{'是' if r.get('sec_weak') else '否'})")
    elif r.get("exhaust"):
        head = "龙头切换: 否 | " + ("旧龙已衰竭, 暂无领涨板块, 次日再找" if o else "旧龙衰竭后无承接")
    else:
        head = "龙头切换: 否"
    lines = [head, f"当前旧龙: {o.get('name', '无')}({o.get('sec', '')} {o.get('lb', 0)}板)"
             + (f" {r['note']}" if r.get("note") else "")]
    if r.get("lead"):
        lines.append("领涨板块: " + " | ".join(
            f"{x['sec']} 涨停{x['zt']}"
            + (f" 板块{x['pct'] * 100:+.2f}%" if x.get("pct") is not None else "") for x in r["lead"]))
    for role in ("leader", "mid"):
        x = r.get(role)
        if x:
            lines.append(f"{'新龙头' if role == 'leader' else '中军'}: {x['name']}({x['lb']}板, "
                         f"成交额{(x['amount'] or 0) / 1e8:.1f}亿) @ {x['sec']}")
    p = st.get("pool") or {}
    old = [e for e in p.values() if e["enter_date"] != st.get("date")]
    if old:
        lines.append("承接池跟踪: " + " | ".join(
            f"{e.get('name')}({e.get('role', '')},{e['enter_date'][5:]})"
            f"{''.join('%+.1f ' % (v * 100) for v in e['days'] if v is not None)}" for e in old[:8]))
    lines.append(f"承接池共{len(p)}只(跟踪{config.SUCC_TRACK_DAYS}个交易日)")
    return "\n".join(lines)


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
