# -*- coding: utf-8 -*-
"""实时看板数据聚合层(纯函数, 仅供 dashboard_server 调用)
================================================================
设计:
  - 只读现有落盘文件(sim_state.json / quant_state.json / mkt_view.json /
    mainline_flow.json / 各 CSV), 不写任何策略状态, 不抢盘中 runner 的写锁;
  - 持仓编辑复用 holdings_editor 的母表/分发逻辑, 不重复实现;
  - 所有读取失败返回 {"error": ...}, 前端显示"数据暂缺", 不抛异常导致页面挂掉;
  - 实时行情用 common.quotes.fetch_quotes, 带进程内短 TTL 缓存, 避免 10s 轮询风暴。
不参与任何自动交易决策。
"""
import calendar
import csv
import datetime
import json
import os
import time

import config_common as config

# ---- 行情进程内缓存(8s TTL) ----
_LIVE_CACHE = {}           # {code: price}
_LIVE_TS = 0.0
_LIVE_TTL = 8.0


# ================= 通用读写(容错) =================
def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _read_csv(path):
    """返回 (headers, rows); 不存在返回 ([], [])"""
    if not os.path.exists(path):
        return [], []
    for _ in range(2):          # 容忍 runner 正在 os.replace 写盘
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            return (rows[0], rows[1:]) if rows else ([], [])
        except Exception:
            time.sleep(0.1)
    return [], []


def _fmt(v, nd=2):
    if isinstance(v, (int, float)):
        return round(v, nd)
    return v


def _num(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").replace("+", ""))
    except (TypeError, ValueError):
        return None


def _pct(v):
    return round(v * 100, 2) if isinstance(v, (int, float)) else None


# ================= 实时行情 =================
def _live_prices(codes):
    """批量取实时价 {code: price}; 失败返回 {} (调用方退回存储价)"""
    global _LIVE_CACHE, _LIVE_TS
    codes = [c for c in codes if c]
    now = time.time()
    if codes and (now - _LIVE_TS < _LIVE_TTL) and all(c in _LIVE_CACHE for c in codes):
        return _LIVE_CACHE
    try:
        from common import quotes
        q = quotes.fetch_quotes(codes)
        out = {c: (q.get(c) or {}).get("price") for c in codes if q.get(c)}
        if out:
            _LIVE_CACHE = out
            _LIVE_TS = now
        return out
    except Exception:
        return {}


# ================= 首页默认交易日 =================
def _default_home_asof(today=None):
    """当天已有行情则取当天，否则回退到最近实际交易日(含周末/节假日)。"""
    today = (today or datetime.date.today()).isoformat()
    dates = []
    try:
        from common import mkt_data
        res = mkt_data.load() or {}
        bars = (res.get("index") or {}).get("上证指数") or []
        dates.extend(str(b.get("dt", ""))[:10] for b in bars)
    except Exception:
        pass
    # 行情缓存不可用时，仍可按首页两份缓存的最近日期降级展示。
    for filename in ("mkt_view.json", "mainline_flow.json"):
        data = _read_json(os.path.join(config.DATA_DIR, "common", filename), {}) or {}
        dates.append(str(data.get("asof") or ""))
        days = data.get("days") or {}
        if isinstance(days, dict):
            dates.extend(str(d) for d in days)
    valid = [d for d in dates if len(d) == 10 and d <= today]
    return max(valid) if valid else today


# ================= 大盘研判 =================
def market():
    """首页默认取当天；当天未开盘/无行情时取上一实际交易日。"""
    try:
        from common import mkt_view
    except Exception as e:
        return {"error": f"大盘研判模块不可用: {e}"}
    home_asof = _default_home_asof()
    v = mkt_view.view(asof=home_asof)
    if not v:
        return {"error": "mkt_view 数据不可用"}
    m = v.get("index_metrics") or {}
    br = v.get("breadth") or {}
    fl = v.get("flow") or {}
    # 上证近30日收盘序列(首页分时用) —— 从 mkt_data 缓存读, 不联网
    bars = []
    try:
        from common import mkt_data
        res = mkt_data.load()
        if res:
            sh = (res.get("index") or {}).get("上证指数") or []
            bars = [{"dt": str(b["dt"])[:10], "close": float(b["close"])}
                    for b in sh[-30:]]
    except Exception:
        pass
    return {
        "asof": v.get("asof"),
        "home_asof": home_asof,
        "home_fallback": home_asof < datetime.date.today().isoformat(),
        "updated": v.get("updated"),
        "situation": v.get("situation"),
        "regime5": v.get("regime5") or m.get("regime5"),
        "phase": m.get("phase"),
        "close": m.get("close"), "ret1": m.get("ret1"), "ret5": m.get("ret5"),
        "ret10": m.get("ret10"), "ret20": m.get("ret20"),
        "ma5": m.get("ma5"), "ma10": m.get("ma10"), "ma20": m.get("ma20"), "ma60": m.get("ma60"),
        "bias20": m.get("bias20"), "rsi14": m.get("rsi14"),
        "amount": m.get("amount"), "amt_ratio": m.get("amt_ratio"),
        "consensus": v.get("consensus"),
        "strategies": [{"name": s.get("name"), "directions": s.get("directions"),
                        "confidence": s.get("confidence"), "reason": s.get("reason")}
                       for s in (v.get("strategies") or [])],
        "levels": v.get("levels"),
        "scenario": v.get("scenario"),
        "invalidation": v.get("invalidation"),
        "breadth": {"up_ratio": br.get("up_ratio"), "ma20_ratio": br.get("ma20_ratio"),
                    "zt": br.get("zt"), "dt_cnt": br.get("dt_cnt"),
                    "lb_max": br.get("lb_max"), "n": br.get("n"),
                    "truth": m.get("truth")},
        "flow": {"main": fl.get("main"), "main_pct": fl.get("main_pct"),
                 "amount": fl.get("amount")},
        "index_bars": bars,
        "notes": v.get("notes") or [],
    }


# ================= 主线脉络 =================
def mainline():
    out = {"error": None}
    try:
        from common import mainline_flow, theme, succession
    except Exception as e:
        return {"error": f"主线模块不可用: {e}"}
    home_asof = _default_home_asof()
    ml = mainline_flow.load()
    days = [d for d in (ml.get("days") or []) if str(d.get("dt", "")) <= home_asof]
    days_desc = sorted(days, key=lambda d: d.get("dt", ""), reverse=True)
    latest = days_desc[0] if days_desc else {}
    timeline = []
    for d in days_desc[:12]:
        timeline.append({
            "dt": d.get("dt"), "state": d.get("state"), "tags": d.get("tags"),
            "sector": d.get("sector"), "sector_zt": d.get("sector_zt"),
            "sector_first": d.get("sector_first"),
            "total_zt": d.get("total_zt"), "total_dt": d.get("total_dt"),
            "zt_chg": d.get("zt_chg"), "shrink": d.get("shrink"),
            "sh_pct": d.get("sh_pct"),
            "leader": d.get("leader"), "market_leader": d.get("market_leader"),
            "break": d.get("break"),
        })
    th, sc = None, None
    try:
        th = theme.current()
    except Exception:
        pass
    try:
        sc = succession.current()
    except Exception:
        pass
    out.update({"asof": home_asof, "data_asof": latest.get("dt") or "",
                "home_asof": home_asof,
                "home_fallback": home_asof < datetime.date.today().isoformat(),
                "updated": ml.get("updated"),
                "latest": latest, "timeline": timeline,
                "theme": th, "succession": sc})
    return out


# ================= ttrade 实时 =================
def _state_ttrade():
    return _read_json(config.STATE_PATH, {}) or {}


def ttrade():
    st = _state_ttrade()
    if not st:
        return {"error": f"未找到 ttrade 状态文件: {config.STATE_PATH}"}
    today = st.get("today") or ""
    last_prices = st.get("last_prices") or {}
    cash = float(st.get("cash") or 0)
    positions = st.get("positions") or {}
    v3_env = st.get("v3_env") or {}
    v3_legs = st.get("v3_legs") or {}
    v3_spike = st.get("v3_spike_peak") or {}
    v3_idle = st.get("v3_idle") or {}
    dh = st.get("daily_history") or []
    today_trades = st.get("today_trades") or []
    baseline = st.get("baseline") or {}

    codes = list(positions.keys())
    live = _live_prices(codes) if codes else {}

    pos_rows = []
    total_mv = 0.0
    for code, p in positions.items():
        name = p.get("name") or ""
        shares = int(p.get("shares") or 0)
        cost = float(p.get("cost") or 0)
        px = live.get(code) or last_prices.get(code)
        if px is None:
            px = 0.0
        mv = px * shares
        total_mv += mv
        pnl = (px - cost) * shares if cost and px else None
        pctr = (px / cost - 1) if cost and px else None
        env = v3_env.get(code) or {}
        leg = v3_legs.get(code)
        row = {
            "code": code, "name": name, "shares": shares, "cost": _fmt(cost),
            "last_price": _fmt(px) or 0, "market_value": _fmt(mv),
            "floating_pnl": _fmt(pnl), "pct": _pct(pctr),
            "env": {"gap": _pct(env.get("gap")), "weak": env.get("weak"),
                    "flat": env.get("flat"), "one_way_dn": env.get("one_way_dn"),
                    "prev_close": env.get("prev_close"), "ma20": _fmt(env.get("ma20")),
                    "atr": _fmt(env.get("atr"))},
            "leg": ({"sell_price": leg.get("sell_price"), "qty0": leg.get("qty0"),
                     "qty": leg.get("qty"), "fills": leg.get("fills"),
                     "n_legs": leg.get("n_legs")} if leg else None),
            "spike_peak": v3_spike.get(code),
            "idle": code in v3_idle,
        }
        pos_rows.append(row)
    total_asset = cash + total_mv
    base_total = float(baseline.get("total_asset") or 0)
    today_dh = next((d for d in dh if d.get("date") == today), {})
    unclosed = [{"code": c, **(v3_legs[c] or {})} for c in v3_legs
                if (v3_legs.get(c) or {}).get("qty", 0) > 0]
    trades_desc = sorted(today_trades, key=lambda t: (t.get("date", ""), t.get("time", "")),
                         reverse=True)
    # t_plan
    plan_head, plan_rows = _read_csv(config.T_PLAN_CSV)
    plan = []
    for r in plan_rows:
        if not r:
            continue
        plan.append({k: (r[i] if i < len(r) else "") for i, k in enumerate(plan_head)})
    return {
        "today": today, "cash": _fmt(cash), "baseline": baseline,
        "total_asset": _fmt(total_asset),
        "account_pnl_vs_baseline": _fmt(total_asset - base_total) if base_total else None,
        "today_pnl_net": today_dh.get("t_pnl_net"),
        "today_realized": today_dh.get("t_realized"),
        "today_floating": today_dh.get("t_floating"),
        "today_fees": today_dh.get("fees"),
        "today_trades_count": len(today_trades),
        "cum_net": (dh[-1].get("cum_net") if dh else None),
        "positions": pos_rows,
        "today_trades": [{"date": t.get("date"), "time": t.get("time"),
                          "code": t.get("code"), "name": t.get("name"),
                          "side": t.get("side"), "side_txt": t.get("side_txt"),
                          "qty": t.get("qty"), "price": t.get("price"),
                          "note": t.get("note"), "strat": t.get("strat")}
                         for t in trades_desc],
        "unclosed_legs": unclosed,
        "daily_history": [{"date": d.get("date"), "n_trades": d.get("n_trades"),
                           "t_pnl_net": d.get("t_pnl_net"),
                           "total_asset": d.get("total_asset"),
                           "cum_net": d.get("cum_net"),
                           "account_pnl": d.get("account_pnl")} for d in dh[-30:]],
        "plan": plan,
    }


# ================= quant 实时 =================
def quant():
    from quant import account as qacc
    st = _read_json(qacc.STATE_PATH, {}) or {}
    if not st:
        return {"error": f"未找到 quant 状态文件: {qacc.STATE_PATH}"}
    accounts = st.get("accounts") or {}
    day_plan = st.get("day_plan") or {}
    equity = st.get("equity") or []
    today = (equity[-1].get("date") if equity else "") or ""
    free_cash = float(st.get("free_cash") or 0)
    pool_cash = float(st.get("pool_cash") or 0)
    baseline_total = float(st.get("baseline_total") or 0)

    held = {c: a for c, a in accounts.items() if int(a.get("sh") or 0) > 0}
    live = _live_prices(list(held.keys())) if held else {}
    pos_rows = []
    total_mv = 0.0
    for code, a in held.items():
        sh = int(a.get("sh") or 0)
        cost = float(a.get("cost") or 0)
        px = live.get(code) or a.get("px") or 0
        mv = px * sh
        total_mv += mv
        pnl = (px - cost) * sh if cost and px else None
        pctr = (px / cost - 1) if cost and px else None
        pos_rows.append({
            "code": code, "name": a.get("name") or "", "shares": sh,
            "cost": _fmt(cost), "last_price": _fmt(px) or 0,
            "market_value": _fmt(mv), "floating_pnl": _fmt(pnl), "pct": _pct(pctr),
            "hold_d": a.get("hold_d"), "last_date": a.get("last_date"),
            "entry_px": a.get("entry_px"), "hmax": a.get("hmax"),
            "pending": a.get("pending"),
        })
    total_asset = free_cash + pool_cash + total_mv
    # 当日计划(今日)
    today_plan = []
    dp_today = day_plan.get(today) or {}
    for code, v in dp_today.items():
        if code == "_meta" or not isinstance(v, dict):
            continue
        today_plan.append({"code": code, "name": v.get("name"), "act": v.get("act"),
                           "status": v.get("status"), "price": v.get("price"),
                           "reason": v.get("reason"), "note": v.get("note"),
                           "ts": v.get("ts")})
    today_plan.sort(key=lambda x: x.get("ts") or "")
    # 当日成交(从 quant_trades.csv 过滤今日)
    qh, qr = _read_csv(qacc.TRADES_CSV)
    today_trades = []
    for r in qr:
        if r and r[0] == today:
            d = {k: (r[i] if i < len(r) else "") for i, k in enumerate(qh)}
            today_trades.append(d)
    today_trades.reverse()
    return {
        "init_date": st.get("init_date"), "today": today,
        "baseline_total": _fmt(baseline_total),
        "free_cash": _fmt(free_cash), "pool_cash": _fmt(pool_cash),
        "total_asset": _fmt(total_asset),
        "account_pnl_vs_baseline": _fmt(total_asset - baseline_total) if baseline_total else None,
        "positions": pos_rows,
        "today_plan": today_plan,
        "today_trades": today_trades,
        "equity": [{"date": e.get("date"), "total": e.get("total")} for e in equity[-30:]],
    }


# ================= 周期聚合 =================
def _date(s):
    try:
        return datetime.date.fromisoformat(s)
    except Exception:
        return None


def resolve_range(rng, start=None, end=None, n=None):
    today = datetime.date.today()
    if rng == "today":
        return (today, today)
    if rng == "custom":
        s, e = _date(start), _date(end)
        return (s or today, e or today)
    if rng == "this_week":
        m = today - datetime.timedelta(days=today.weekday())
        return (m, m + datetime.timedelta(days=6))
    if rng == "last_week":
        m = today - datetime.timedelta(days=today.weekday() + 7)
        return (m, m + datetime.timedelta(days=6))
    if rng == "this_month":
        return (today.replace(day=1), today)
    if rng == "last_month":
        last = today.replace(day=1) - datetime.timedelta(days=1)
        return (last.replace(day=1), last)
    if rng == "week_n":
        y, w = today.year, int(n or today.isocalendar()[1])
        m = datetime.date.fromisocalendar(y, w, 1)
        return (m, m + datetime.timedelta(days=6))
    if rng == "month_n":
        y, mo = today.year, int(n or today.month)
        last = calendar.monthrange(y, mo)[1]
        return (datetime.date(y, mo, 1), datetime.date(y, mo, last))
    return (today, today)


def history(rng="today", start=None, end=None, n=None):
    s, e = resolve_range(rng, start, end, n)
    s_str, e_str = s.isoformat(), e.isoformat()

    # ttrade
    st = _state_ttrade()
    dh = st.get("daily_history") or []
    t_rows = [d for d in dh if s_str <= str(d.get("date", "")) <= e_str]
    t_curve = [{"date": d.get("date"), "total_asset": d.get("total_asset"),
                "cum_net": d.get("cum_net"), "t_pnl_net": d.get("t_pnl_net")}
               for d in t_rows]
    t_sum = {
        "days": len(t_rows),
        "trades": sum(d.get("n_trades") or 0 for d in t_rows),
        "t_pnl_net_sum": round(sum(d.get("t_pnl_net") or 0 for d in t_rows), 2),
        "fees_sum": round(sum(d.get("fees") or 0 for d in t_rows), 2),
    }
    if t_rows:
        t_sum["first_total"] = t_rows[0].get("total_asset")
        t_sum["last_total"] = t_rows[-1].get("total_asset")
        t_sum["account_pnl_chg"] = round(
            (t_rows[-1].get("account_pnl") or 0) - (t_rows[0].get("account_pnl") or 0), 2)

    # quant
    from quant import account as qacc
    qst = _read_json(qacc.STATE_PATH, {}) or {}
    eq = qst.get("equity") or []
    q_rows = [d for d in eq if s_str <= str(d.get("date", "")) <= e_str]
    q_curve = [{"date": d.get("date"), "total": d.get("total")} for d in q_rows]
    q_sum = {"days": len(q_rows), "trades": 0, "first_total": None, "last_total": None,
             "return": None}
    if q_rows:
        q_sum["first_total"] = q_rows[0].get("total")
        q_sum["last_total"] = q_rows[-1].get("total")
        ft = q_rows[0].get("total") or 0
        lt = q_rows[-1].get("total") or 0
        q_sum["return"] = round(lt / ft - 1, 4) if ft else None
    # 成交笔数
    qh, qr = _read_csv(qacc.TRADES_CSV)
    q_sum["trades"] = sum(1 for r in qr if r and s_str <= r[0] <= e_str)

    return {
        "range": rng, "start": s_str, "end": e_str,
        "ttrade": {"summary": t_sum, "curve": t_curve},
        "quant": {"summary": q_sum, "curve": q_curve},
    }


# ================= 持仓编辑(复用 holdings_editor) =================
def holdings_get():
    import holdings_editor as he
    head, rows = he._read_csv(config.CSV_PATH)
    return {"headers": head, "rows": rows,
            "csv_path": config.CSV_PATH,
            "tt_holdings": config.TT_HOLDINGS_CSV,
            "qt_holdings": config.QT_HOLDINGS_CSV}


def holdings_save(rows, auto=False):
    import holdings_editor as he
    head, _ = he._read_csv(config.CSV_PATH)
    rows = [[str(c) for c in r] for r in (rows or [])]
    rows = [r[:len(head)] + [""] * (len(head) - len(r)) for r in rows]
    rows = he._recalc_holdings(head, rows)
    try:
        he._save_csv(config.CSV_PATH, head, rows)
    except OSError as e:
        return {"ok": False, "msg": f"保存失败: {e}"}
    msg = f"已保存{len(rows)}行(备份 mystock_test.csv.bak, 市值/盈亏已重算)"
    if auto:
        try:
            msg += "；" + he._distribute()
        except OSError as e:
            msg += f"；分发失败: {e}"
    return {"ok": True, "msg": msg, "table": he._grid(head, rows)}


def holdings_distribute(tt=True, qt=True):
    import holdings_editor as he
    try:
        return {"ok": True, "msg": he._distribute(tt=tt, qt=qt)}
    except OSError as e:
        return {"ok": False, "msg": f"分发失败: {e}"}
