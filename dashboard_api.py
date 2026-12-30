# -*- coding: utf-8 -*-
"""实时看板数据聚合层(纯函数, 仅供 dashboard_server 调用)
================================================================
设计:
  - 只读现有落盘文件(sim_state.json / quant_state.json / mkt_view.json /
    mainline_flow.json / 各 CSV), 不写任何策略状态, 不抢盘中 runner 的写锁;
  - 持仓编辑复用 holdings_editor 的母表/分发逻辑, 不重复实现;
  - 所有读取失败返回 {"error": ...}, 前端显示"数据暂缺", 不抛异常导致页面挂掉;
  - 取数策略(2026-12-11): 优先本地落盘, 接口只补增量/缺失。
    行情快照 -> data/cache/store/quotes/<日期>.json (盘中 10s 内复用, 非盘中只补缺失代码)
    涨停池/涨跌停家数/实时主线 -> 独立数据集落盘, 历史与盘后只读本地
    个股日K -> data/cache/kline180 增量池; 失败时用本地兜底
不参与任何自动交易决策。
"""
import calendar
import csv
import datetime
import json
import os
import time

import config_common as config

_LABEL_CACHE = {}


def _daily_labels(code):
    """单票日级全量标签; 按(代码,末根bar日期)缓存, 盘中只判已收盘日"""
    empty = {"day": None, "day_all": [], "day_groups": {}, "day_metrics": {}}
    try:
        from common import quotes as _q
        from common import labels as _lb
        bars = _q.fetch_kline_bars_cached(code, klt=101, lmt=40) or []
        if not bars:
            return empty
        now = datetime.datetime.now()
        if ((bars[-1].get("dt") or "")[:10] == now.strftime("%Y-%m-%d")
                and now.hour < 15):
            bars = bars[:-1]                  # 盘中形成中bar不参与判定
        if not bars:
            return empty
        key = (code, (bars[-1].get("dt") or "")[:10])
        if key in _LABEL_CACHE:
            return _LABEL_CACHE[key]
        detail = _lb.daily_labels(bars)
        payload = {"day": detail["primary"], "day_all": detail["all"],
                   "day_groups": detail["groups"], "day_metrics": detail["metrics"]}
        _LABEL_CACHE[key] = payload
        return payload
    except Exception:
        return empty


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
def _live_quotes(codes):
    """批量取实时行情 {code:{price,pct,vr}}; 失败返回 {} (调用方退回存储价)
    新鲜期统一由 common.market_store 管理(本地优先/盘后不回源), 这里不再叠一层 TTL"""
    codes = [c for c in codes if c]
    if not codes:
        return {}
    try:
        from common import quotes
        q = quotes.fetch_quotes(codes) or {}
        out = {}
        for c in codes:
            d = q.get(c) or {}
            if d:
                out[c] = {"price": d.get("price"), "pct": d.get("pct"),
                          "vr": d.get("vr"), "name": d.get("name") or "",
                          "ts": d.get("ts")}
        return out
    except Exception:
        return {}


def _live_prices(codes):
    """批量取实时价 {code: price}; 失败返回 {}"""
    return {c: (v or {}).get("price") for c, v in _live_quotes(codes).items()}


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
def _market_realtime(asof):
    """今日盘面状态实时研判: 涨停/跌停/主线板块/情绪状态/空间龙头
    盘中取实时涨停池现算, 盘后取当日已落盘快照"""
    out = {"asof": asof, "live": False}
    try:
        ml = _mainline_realtime() or {}
        if ml:
            out.update({
                "live": True, "live_at": ml.get("live_at"), "dt": ml.get("dt"),
                "total_zt": ml.get("total_zt"), "total_dt": ml.get("total_dt"),
                "sector": ml.get("sector"), "sector_zt": ml.get("sector_zt"),
                "state": ml.get("state"), "tags": ml.get("tags"),
                "leader": ml.get("leader"), "break": ml.get("break"),
                "zt_chg": ml.get("zt_chg"),
                "breadth_up": ml.get("breadth_up"),
                "breadth_down": ml.get("breadth_down"),
            })
    except Exception:
        pass
    return out


# ================= 首页成交额条(2026-12-29) =================
# 口径: 沪深两市(上证1.000001+深成指0.399001)合计成交额
#   盘中 "较昨日" = 今日开盘至当前累计 vs 昨日同一时刻累计(与同花顺涨跌分布同口径)
#   "预测今日"   = 当前累计 / 近5个交易日同一时刻累计占全天比例的均值(占比外推,
#                  比纯线性×240/已开市分钟更贴合早盘成交集中的规律); 占比缺失才退线性
#   盘后/历史日  = 全天对全天, 预测值即实际全天
_AMT_BAR_CACHE = {"ts": 0.0, "data": None}
_AMT_BAR_TTL = 30.0
_AMT_TRENDS_STATE = [0, 0.0]      # [连续失败次数, 熔断到期epoch]
_AMT_TRENDS_FAIL_BREAK = 3
_AMT_TRENDS_DOWN_SEC = 180.0


def _amount_fetch_trends(secid, ndays=5):
    """东财指数1分钟分时(最近ndays个交易日): 返回 ['YYYY-MM-DD HH:MM,成交额(元)', ...]"""
    import requests
    r = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/trends2/get",
        params={"secid": secid,
                "fields1": "f1,f2,f3,f8", "fields2": "f51,f57",
                "iscr": 0, "ndays": ndays},
        timeout=8, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return ((r.json().get("data") or {}).get("trends")) or []


def _amount_fetch_sina():
    """新浪沪深指数实时累计成交额(元): sh000001+sz399001 -> (合计, 日期, HH:MM); 缺一返回None"""
    import requests
    r = requests.get(config.SINA_HQ_HOST + "/list=sh000001,sz399001",
                     timeout=8,
                     headers={"User-Agent": "Mozilla/5.0",
                              "Referer": "https://finance.sina.com.cn"})
    r.encoding = "gbk"
    total = 0.0
    dt = hm = None
    got = 0
    for ln in r.text.splitlines():
        try:
            body = ln.split('="', 1)[1]
            f = body.rstrip('";\r').split(",")
            amt = float(f[9])                    # 指数f9=今日累计成交额(元)
            if amt <= 0 or len(f) < 32:
                continue
            total += amt
            dt, hm = f[30], f[31][:5]
            got += 1
        except (IndexError, ValueError):
            continue
    return (total, dt, hm) if got == 2 and dt else None


_AMT_TX_STATE = [0, 0.0]      # 腾讯分时兜底源 [连续失败次数, 熔断到期epoch]


def _amount_fetch_trends_tx(secid):
    """腾讯指数历史分时(最近约5个交易日), 对齐 _amount_fetch_trends 的返回:
    ['YYYY-MM-DD HH:MM,累计成交额(元)', ...]。
    2026-12-29 东财 push2his 被IP限流(全子域 RemoteDisconnected)时的容灾源;
    实测沪深合计与新浪实时累计分毫不差, 12-28全天合计11346亿口径一致。"""
    import requests
    code = {"1.000001": "sh000001", "0.399001": "sz399001"}.get(secid)
    if not code:
        return []
    r = requests.get(
        "https://web.ifzq.gtimg.cn/appstock/app/day/query",
        params={"code": code}, timeout=8,
        headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    node = ((r.json().get("data") or {}).get(code)) or {}
    out = []
    for day in node.get("data") or []:
        if not isinstance(day, dict):
            continue
        ds = str(day.get("date") or "")
        if len(ds) != 8 or not ds.isdigit():
            continue
        d_iso = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
        prev_cum = 0.0
        for ln in day.get("data") or []:
            p = str(ln).split()
            # 行格式: "HHMM 现价 累计成交量(手) 累计成交额(元)" —— 末列是当日累计
            if len(p) < 4 or len(p[0]) != 4 or not p[0].isdigit():
                continue
            try:
                cum_amt = float(p[3])
            except ValueError:
                continue
            if cum_amt <= 0:
                continue
            if cum_amt < prev_cum:
                prev_cum = cum_amt          # 快照异常回退: 不产生负增量
                continue
            minute_amt = cum_amt - prev_cum  # 差分回单分钟增量, 对齐东财f57语义
            prev_cum = cum_amt
            out.append(f"{d_iso} {p[0][:2]}:{p[0][2:]},{minute_amt:.2f}")
    return out


# ================= 全市场实时涨跌家数(2026-12-29) =================
# 主源: 东财push2ex「涨跌分布」getTopicZDFenBu, 23个涨跌幅桶按正负汇总
#   (沪深A股口径, 与同花顺涨跌分布条一致); 兜底: iFinD实时报表 limit_counts
#   全失败返回 None, 前端隐藏家数行——不编造
_BREADTH_CACHE = {"ts": 0.0, "data": None}
_BREADTH_TTL_OK = 60.0
_BREADTH_TTL_FAIL = 15.0


def _market_breadth_live():
    age = time.time() - _BREADTH_CACHE["ts"]
    if _BREADTH_CACHE["ts"] and (
            (_BREADTH_CACHE["data"] is not None and age < _BREADTH_TTL_OK)
            or (_BREADTH_CACHE["data"] is None and age < _BREADTH_TTL_FAIL)):
        return _BREADTH_CACHE["data"]
    out = None
    try:
        import requests
        r = requests.get(
            "https://push2ex.eastmoney.com/getTopicZDFenBu",
            params={"ut": "7eea3edcaed734bea9cbfc24409ed989",
                    "dpt": "wz.ztzt", "Pageindex": 0, "pagesize": 200,
                    "sort": "zdf:desc"},
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0",
                     "Referer": "https://quote.eastmoney.com/ztb/"})
        data = r.json().get("data") or {}
        buckets = {}
        for d in data.get("fenbu") or []:
            for k, v in d.items():
                try:
                    buckets[int(k)] = int(v or 0)
                except (TypeError, ValueError):
                    continue
        if buckets:
            qd = str(data.get("qdate") or "")
            out = {"up": sum(v for k, v in buckets.items() if k > 0),
                   "down": sum(v for k, v in buckets.items() if k < 0),
                   "flat": buckets.get(0, 0),
                   "date": f"{qd[:4]}-{qd[4:6]}-{qd[6:8]}" if len(qd) == 8 else qd,
                   "src": "em_fenbu"}
    except Exception:
        out = None
    if out is None:
        try:
            from common import mkt_breadth
            lim = mkt_breadth.limit_counts(save=False) or {}
            if lim.get("up") is not None and lim.get("down") is not None:
                dt = str(lim.get("dt") or "")
                out = {"up": int(lim["up"]), "down": int(lim["down"]),
                       "flat": None,
                       "date": f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}" if len(dt) == 8 else dt,
                       "src": "ifind"}
        except Exception:
            out = None
    _BREADTH_CACHE.update(ts=time.time(), data=out)
    return out


def _market_amount_bar():
    """大盘研判卡片量能面板(成交额/较昨日/预测 + 涨跌家数); 只读+30秒缓存。"""
    cached = _AMT_BAR_CACHE["data"]
    if cached is not None and time.time() - _AMT_BAR_CACHE["ts"] < _AMT_BAR_TTL:
        return cached

    def _finish(out):
        if out.get("ok"):
            try:
                out["breadth"] = _market_breadth_live()
            except Exception:
                out["breadth"] = None
        _AMT_BAR_CACHE.update(ts=time.time(), data=out)
        return out

    now = datetime.datetime.now()
    today = now.date().isoformat()
    hm = now.strftime("%H:%M")

    # 1) 近5日分时, 沪深合并到 (日期, HH:MM) -> 成交额
    #    主源东财 push2his; 连续失败熔断期间或返回空时, 用腾讯 day/query 容灾
    merged = {}

    def _merge_rows(rows):
        n = 0
        for ln in rows:
            p = ln.split(",")
            if len(p) < 2 or " " not in p[0]:
                continue
            d, t = p[0].split(" ")
            merged[(d, t)] = merged.get((d, t), 0.0) + float(p[1])
            n += 1
        return n

    em_ok = False
    if time.time() >= _AMT_TRENDS_STATE[1]:
        try:
            for secid in ("1.000001", "0.399001"):
                _merge_rows(_amount_fetch_trends(secid))
            if not merged:
                raise RuntimeError("trends empty")
            _AMT_TRENDS_STATE[0] = 0
            em_ok = True
        except Exception:
            _AMT_TRENDS_STATE[0] += 1
            if _AMT_TRENDS_STATE[0] >= _AMT_TRENDS_FAIL_BREAK:
                _AMT_TRENDS_STATE[1] = time.time() + _AMT_TRENDS_DOWN_SEC
            merged = {}

    if not em_ok and time.time() >= _AMT_TX_STATE[1]:
        try:
            for secid in ("1.000001", "0.399001"):
                _merge_rows(_amount_fetch_trends_tx(secid))
            if not merged:
                raise RuntimeError("tx trends empty")
            _AMT_TX_STATE[0] = 0
        except Exception:
            _AMT_TX_STATE[0] += 1
            if _AMT_TX_STATE[0] >= _AMT_TRENDS_FAIL_BREAK:
                _AMT_TX_STATE[1] = time.time() + _AMT_TRENDS_DOWN_SEC

    by_day = {}
    for (d, t), amt in merged.items():
        by_day.setdefault(d, []).append((t, amt))
    dates = sorted(by_day)

    def _day_full_cum(d, upto=None):
        rows = sorted(by_day.get(d) or [])
        full = sum(a for _, a in rows)
        cum = sum(a for t, a in rows if upto is None or t <= upto)
        return full, cum

    # 2) 今日实时累计: 新浪优先, 东财今日分时兜底
    cur = cur_dt = cur_hm = None
    try:
        sr = _amount_fetch_sina()
        if sr:
            cur, cur_dt, cur_hm = sr
    except Exception:
        sr = None
    if cur is None and today in by_day:
        _, cur = _day_full_cum(today, hm)
        cur_dt, cur_hm = today, hm

    # 3) 锚定交易日 anchor 及其前一交易日 prev_date
    if cur_dt == today and cur is not None:
        anchor = today
    elif dates:
        anchor = dates[-1]                      # 盘前/周末/接口无今日: 最近交易日
        cur, _ = _day_full_cum(anchor)
        cur_dt, cur_hm = anchor, "15:00"
    else:
        return _finish({"ok": False})
    prev_dates = [d for d in dates if d < anchor]
    prev_date = prev_dates[-1] if prev_dates else None
    if prev_date is None or cur is None:
        return _finish({"ok": False})
    prev_full, _ = _day_full_cum(prev_date)
    _, prev_same = _day_full_cum(prev_date, cur_hm or hm)
    if prev_full <= 0:
        return _finish({"ok": False})

    # 4) 盘中(工作日且15:05前且锚定今日): 同时段对比 + 占比外推; 否则全天口径
    is_live = (anchor == today and now.weekday() < 5 and hm < "15:05")
    if is_live:
        ratios = []
        for d in [x for x in dates if x < today][-5:]:
            full, cum = _day_full_cum(d, cur_hm or hm)
            if full > 0 and 0.05 < cum / full < 0.98:
                ratios.append(cum / full)
        if ratios:
            ratio = sum(ratios) / len(ratios)
            pred = cur / ratio if ratio > 0 else None
            method = "ratio5"
        else:
            try:
                from common import quotes as _q
                om = _q._market_open_minutes(now)
            except Exception:
                om = 0
            pred = cur * 240.0 / om if om >= 10 else None
            ratio = None
            method = "linear"
        diff = cur - prev_same
        out = {
            "ok": True, "mode": "live", "basis": "same_time", "method": method,
            "date": anchor, "ts": cur_hm,
            "cur_yi": round(cur / 1e8, 1),
            "prev_yi": round(prev_full / 1e8, 1),
            "prev_same_yi": round(prev_same / 1e8, 1),
            "diff_yi": round(diff / 1e8, 1),
            "pred_yi": round(pred / 1e8, 1) if pred else None,
            "pred_chg": round(pred / prev_full - 1, 4) if pred else None,
            "pred_diff_yi": round(pred / 1e8 - prev_full / 1e8, 1) if pred else None,
            "ratio": round(ratio, 3) if ratio else None,
        }
    else:
        diff = cur - prev_full
        out = {
            "ok": True, "mode": "closed", "basis": "full_day", "method": "actual",
            "date": anchor, "ts": "15:00",
            "cur_yi": round(cur / 1e8, 1),
            "prev_yi": round(prev_full / 1e8, 1),
            "prev_same_yi": round(prev_full / 1e8, 1),
            "diff_yi": round(diff / 1e8, 1),
            "pred_yi": round(cur / 1e8, 1),
            "pred_chg": round(cur / prev_full - 1, 4),
            "pred_diff_yi": round(diff / 1e8, 1),
            "ratio": None,
        }
    return _finish(out)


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
    # 上证近120日OHLC/成交额: 供同花顺式K线、均线、成交量及副图指标使用, 只读缓存
    bars = []
    try:
        from common import mkt_data
        res = mkt_data.load()
        if res:
            sh = (res.get("index") or {}).get("上证指数") or []
            bars = [{"dt": str(b["dt"])[:10], "open": _num(b.get("open")),
                     "high": _num(b.get("high")), "low": _num(b.get("low")),
                     "close": _num(b.get("close")), "amount": _num(b.get("amount")),
                     "vol": _num(b.get("vol"))}
                    for b in sh[-120:]]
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
        "macd_dif": m.get("macd_dif"), "macd_dea": m.get("macd_dea"),
        "macd_hist": m.get("macd_hist"), "kdj_k": m.get("kdj_k"),
        "kdj_d": m.get("kdj_d"), "kdj_j": m.get("kdj_j"),
        "atr14": m.get("atr14"),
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
        "volume": (bars[-1].get("vol") if bars else None),   # 最近交易日成交量(手)
        "notes": v.get("notes") or [],
        "realtime": _market_realtime(home_asof),
        "amount_bar": _market_amount_bar(),
    }


# ================= 主线脉络 =================
_ML_LIVE = {"ts": 0.0, "data": None}
_ML_LIVE_TTL = 30.0


def _in_trading_window(now=None):
    """交易日 9:10~15:10 视为盘中(节假日由涨停池空数据自然回退)"""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 9 * 60 + 10 <= m <= 15 * 60 + 10


def _mainline_realtime():
    """盘中实时主线: 用当日涨停池现算当日记录(不落盘), 60s 进程内缓存。
    收盘K线尚未落盘, 故不经过 mainline_flow.build(它只遍历有K线的日期)。
    返回当日记录(dict)或 None; 失败静默回退到盘后缓存。"""
    if not _in_trading_window():
        # 非盘中: 优先复用当日已落盘的实时快照, 不回源
        try:
            from common import market_store
            rec = market_store.load("mainline_live").get("record")
            today = datetime.date.today().isoformat()
            if rec and str(rec.get("dt")) == today:
                return rec
        except Exception:
            pass
        return None
    now = time.time()
    if _ML_LIVE["data"] is not None and now - _ML_LIVE["ts"] < _ML_LIVE_TTL:
        return _ML_LIVE["data"]
    out = None
    try:
        from common import mainline_flow, mkt_breadth, mkt_data, quotes, market_store
        today = datetime.date.today().isoformat()
        rows = quotes.fetch_zt_pool_rows(today)
        if rows:
            cached = mainline_flow.load().get("days") or []      # 升序
            prev = next((d for d in reversed(cached)
                         if str(d.get("dt")) < today), None)
            prev_bar = None
            try:
                bars = ((mkt_data.load() or {}).get("index") or {}).get("上证指数") or []
                bm = {str(b["dt"])[:10]: b for b in bars}
                prev_bar = bm.get(str((prev or {}).get("dt")))
            except Exception:
                pass
            # 复用公共口径(缩量/断板/空间龙头/状态标签); 盘中无当日K线, 缩量判定不生效
            cur = mainline_flow._day_record(today, rows, prev, None, prev_bar)
            if cur:
                # 实时涨跌停家数: 先读本地, 缺失才回源, 取到后落盘复用
                lim = {}
                try:
                    lim = market_store.load("limit_counts").get(today) or {}
                    if not lim or not market_store.fresh("limit_counts"):
                        lim = mkt_breadth.limit_counts(save=False) or {}
                        if lim:
                            market_store.merge("limit_counts", {today: lim})
                except Exception:
                    lim = {}
                if str(lim.get("dt") or "")[:10] == today and lim.get("dt_cnt") is not None:
                    cur["total_dt"] = int(lim["dt_cnt"])
                if prev and prev.get("total_zt") and cur.get("total_zt") is not None:
                    cur["zt_chg"] = round(cur["total_zt"] / prev["total_zt"] - 1, 4)
                cur["live"] = True
                cur["live_at"] = datetime.datetime.now().strftime("%H:%M:%S")
                out = cur
                try:
                    market_store.save("mainline_live", {"record": cur})
                except Exception:
                    pass
    except Exception:
        out = None
    _ML_LIVE["ts"] = now
    _ML_LIVE["data"] = out
    return out


# _day_leaders 结果缓存: key -> (expire_epoch, out)
# 历史交易日数据不可变 -> inf 永久; 当日盘中涨停池/题材原因会变化且接口可能限流抖动,
# 只短缓存 _LEADERS_TTL_TODAY 秒, 到期重算自愈(2026-12-29 修复空细分被永久冻结)
_LEADERS_CACHE = {}
_LEADERS_TTL_TODAY = 120


_SECTOR_STAT = {}


def _sector_dt_count(dt, sector):
    """主线板块当日跌停家数(跌停池按行业归属统计; 历史日走本地缓存可回溯)"""
    if not sector:
        return None
    key = ("dt", str(dt), sector)
    if key in _SECTOR_STAT:
        return _SECTOR_STAT[key]
    n = None
    try:
        from common import quotes
        rows = quotes.fetch_pool_rows("dt", dt) or []
        if rows:
            n = sum(1 for r in rows
                    if sector in (r.get("hybk") or "")
                    or (r.get("hybk") or "") in sector)
    except Exception:
        pass
    _SECTOR_STAT[key] = n
    return n


def _resolve_bk(sector, mp=None):
    """板块简称(涨停池hybk, 如"旅游及景") -> 东财BK代码; 精确->前缀->包含逐级匹配"""
    from common import quotes
    mp = mp if mp is not None else (quotes.fetch_industry_bk_map() or {})
    bk = mp.get(sector)
    if not bk:
        cands = [k for k in mp if k.startswith(sector) or sector.startswith(k)] \
            or [k for k in mp if sector in k]
        if cands:
            bk = mp[min(cands, key=len)]
    return bk or quotes.fetch_board_bk_by_name(sector)


def _median(vals):
    vals = sorted(v for v in vals if isinstance(v, (int, float)))
    if len(vals) < 5:
        return None
    m = len(vals) // 2
    return round(vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2, 2)


def _median_clist(sector):
    """东财板块成分股涨跌幅中位数(主路径)"""
    from common import quotes
    bk = _resolve_bk(sector)
    if not bk:
        return None
    pcts, pn = [], 1
    while pn <= 4:
        total, diff = quotes._clist(f"b:{bk}", "f3", 100, "f12,f14,f3", pn=pn)
        for d in diff or []:
            pcts.append(d.get("f3"))
        if not diff or len(pcts) >= (total or 0):
            break
        pn += 1
    return _median(pcts)


def _median_ifind(sector):
    """东财成分股接口故障时: ifind行业宇宙成员(成交额前N) -> 实时行情 -> 中位数"""
    from common import ifind, quotes
    u = ifind.universe() or {}
    mem = (u.get("members") or {}).get("IFIND:" + sector) or []
    if not mem:
        for k, v in (u.get("members") or {}).items():
            nm = str(k).split(":", 1)[-1]
            if sector in nm or nm in sector:
                mem, sector = v, nm
                break
    codes = [m.get("code") for m in mem if m.get("code")][:80]
    if len(codes) < 5:
        return None
    q = quotes.fetch_quotes(codes) or {}
    return _median([(v or {}).get("pct") for v in q.values()])


def _sector_pct_median(dt, sector):
    """主线板块成分股涨幅中位数(%): 仅当日可算(历史行情无法回溯), 缺失返回 None
    取成分股涨跌幅排序取中位, 结果按日/板块落盘复用"""
    if not sector:
        return None
    key = ("med", str(dt), sector)
    if key in _SECTOR_STAT:
        return _SECTOR_STAT[key]
    val = None
    if str(dt)[:10] == datetime.date.today().isoformat():
        try:
            from common import market_store
            cur = market_store.load("sector_median") or {}
            hit = (cur.get(str(dt)) or {}).get(sector)
            if isinstance(hit, (int, float)):
                val = hit
            else:
                for fn in (_median_clist, _median_ifind):
                    try:
                        val = fn(sector)
                    except Exception:
                        val = None
                    if val is not None:
                        break
                if val is not None:
                    cur.setdefault(str(dt), {})[sector] = val
                    market_store.save("sector_median", cur)
        except Exception:
            pass
    _SECTOR_STAT[key] = val
    return val


def _day_leaders(dt, sector, fam=None):
    """某日领涨/中军/未上板核心: 有题材族时按族取(跨行业, 领涨与中军不重复),
    无强题材时回退主线行业口径; segments=细分赛道分组(弹窗折叠区)"""
    key = (str(dt), str(sector), str(fam))
    _hit = _LEADERS_CACHE.get(key)
    if _hit and time.time() < _hit[0]:
        return _hit[1]
    out = {"leaders": [], "core": [], "offboard": [], "segments": [], "scope": ""}
    try:
        from common import quotes, theme_tag

        def pack(r):
            return {"name": r.get("n") or r.get("name"), "code": str(r.get("c") or r.get("code")),
                    "lbc": r.get("lbc") or 1, "amount": r.get("amount") or 0,
                    "fund": r.get("fund") or 0, "tags": r.get("tags") or []}

        rows_all = quotes.fetch_zt_pool_rows(dt) or []
        mem = theme_tag.family_members(dt, fam) if fam else []
        # 族内家数不足5家或占当日涨停不到25%时视为"无强题材", 回退行业口径(避免弱族把杂票当中军)
        if len(mem) >= 5 and len(mem) >= 0.25 * max(len(rows_all), 1):
            maxlb = max(x.get("lbc") or 1 for x in mem)          # 领涨=连板最高那一档, 其余全部归中军
            ld = [x for x in sorted(mem, key=lambda x: -(x.get("amount") or 0))
                  if (x.get("lbc") or 1) == maxlb][:2]
            seen = {x["code"] for x in ld}
            core = [x for x in sorted(mem, key=lambda x: -(x.get("amount") or 0))
                    if x["code"] not in seen][:6]
            out = {"leaders": [pack(x) for x in ld], "core": [pack(x) for x in core],
                   "offboard": theme_tag.family_offboard(dt, fam),
                   "segments": theme_tag.family_segments(dt, fam),
                   "scope": f"{fam}产业链"}
        else:
            sec = [r for r in rows_all
                   if sector and (sector in (r.get("hybk") or "")
                                  or (r.get("hybk") or "") in sector)]
            pool = sec or rows_all
            maxlb = max((r.get("lbc") or 1) for r in pool) if pool else 1
            ld = [r for r in sorted(pool, key=lambda r: -(r.get("amount") or 0))
                  if (r.get("lbc") or 1) == maxlb][:2]
            seen = {str(r.get("c")) for r in ld}
            core = [r for r in sorted(pool, key=lambda r: -(r.get("amount") or 0))
                    if str(r.get("c")) not in seen][:6]
            out = {"leaders": [pack(r) for r in ld], "core": [pack(r) for r in core],
                   "offboard": [], "segments": [], "scope": sector or ""}
    except Exception:
        pass
    _is_today = str(dt)[:10] == datetime.date.today().isoformat()
    _expire = (time.time() + _LEADERS_TTL_TODAY) if _is_today else float("inf")
    _LEADERS_CACHE[key] = (_expire, out)
    return out


def mainline():
    out = {"error": None}
    try:
        from common import mainline_flow, theme, succession
    except Exception as e:
        return {"error": f"主线模块不可用: {e}"}
    home_asof = _default_home_asof()
    ml = mainline_flow.load()
    days = [d for d in (ml.get("days") or []) if str(d.get("dt", "")) <= home_asof]
    # 盘中实时记录允许晚于 home_asof(收盘K线尚未落盘)
    live = _mainline_realtime()
    if live and live.get("dt"):
        same = next((d for d in days if str(d.get("dt")) == str(live["dt"])), None)
        if same and not _in_trading_window():
            live = None      # 盘后以落盘记录为准(含收盘家数与题材板块涨幅), 盘中快照只用于盘中/落盘缺失
        else:
            if same:         # 盘中快照可能由旧版本生成: 用落盘记录补齐缺失字段
                for k, v in same.items():
                    if live.get(k) is None and v is not None:
                        live[k] = v
            days = [d for d in days if str(d.get("dt")) != str(live["dt"])] + [live]
    days_desc = sorted(days, key=lambda d: d.get("dt", ""), reverse=True)
    latest = days_desc[0] if days_desc else {}
    timeline = []
    for d in days_desc[:12]:
        timeline.append({
            "dt": d.get("dt"), "state": d.get("state"), "tags": d.get("tags"),
            "sector": d.get("sector"), "sector_zt": d.get("sector_zt"),
            "sector_first": d.get("sector_first"),
            # 板块内跌停家数 + 板块成分股涨幅中位数(2026-12-11用户需求):
            # 卡片改为板块口径, 不再重复展示全市场涨跌停
            "sector_dt": _sector_dt_count(d.get("dt"), d.get("sector")),
            "sector_pct_median": _sector_pct_median(d.get("dt"), d.get("sector")),
            "total_zt": d.get("total_zt"), "total_dt": d.get("total_dt"),
            "zt_chg": d.get("zt_chg"), "shrink": d.get("shrink"),
            "sh_pct": d.get("sh_pct"),
            "leader": d.get("leader"), "market_leader": d.get("market_leader"),
            "break": d.get("break"),
            "tag_theme": d.get("tag_theme"),     # 题材口径(涨停原因标签+产业链族), 取不到为None
            "live": bool(d.get("live")),
            "leaders": _day_leaders(d.get("dt"), d.get("sector"),
                                    next(iter(((d.get("tag_theme") or {}).get("families") or [])),
                                         {}).get("name")),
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
    out.update({"asof": (live or {}).get("dt") or home_asof,
                "data_asof": latest.get("dt") or "",
                "home_asof": home_asof,
                "home_fallback": home_asof < datetime.date.today().isoformat(),
                "live": bool(live), "live_at": (live or {}).get("live_at"),
                "updated": ml.get("updated"),
                "latest": latest, "timeline": timeline,
                "theme": th, "succession": sc})
    return out


# ================= ttrade 实时 =================
def _state_ttrade():
    return _read_json(config.STATE_PATH, {}) or {}


def _pending_pos_add():
    """看板新增持仓待入账笔数(pos_add.json标记, 2026-12-30)"""
    try:
        from ttrade import state as tstate
        return len(tstate.read_pos_add())
    except Exception:
        return 0


# ---- 持仓股日K + 做T操作点 (供前端 K 线组件) ----
_T_KLT, _T_BARS = 101, 120


def _stock_ops():
    """做T成交流水 -> {code: [{date,time,kind,side_txt,qty,price,reason,ai}]}; kind=BUY/SELL/STOP"""
    import csv as _csv
    try:
        from ttrade import config_ttrade as _tc
        path = _tc.TRADES_CSV
        since = getattr(_tc, "DASH_SINCE", "")
    except Exception:
        return {}
    if not os.path.exists(path):
        return {}
    def _kind(s):
        if "止损" in (s or ""):
            return "STOP"
        if s in ("买入", "buy"):
            return "BUY"
        return "SELL"
    out = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            for row in _csv.DictReader(f):
                code = (row.get("代码") or "").strip()
                if not code:
                    continue
                d = (row.get("日期") or "")[:10]
                if since and d < since:
                    continue
                try:
                    price = float(row.get("价格") or 0)
                    qty = int(float(row.get("股数") or 0))
                except ValueError:
                    continue
                reason, _, ai = (row.get("备注") or "").partition(" | AI:")
                out.setdefault(code, []).append({
                    "date": d, "time": (row.get("时间") or "")[:8],
                    "kind": _kind(row.get("方向") or ""),
                    "side_txt": row.get("方向") or "",
                    "qty": qty, "price": price,
                    "reason": reason.strip(), "ai": ai.strip()})
    except Exception:
        pass
    return out


def _build_stocks(positions, live, last_prices, now=None):
    """每只持仓股的日K窗口 + 均线 + 操作点 + 多周期聚合 -> {code: {...}}; 失败静默跳过单股
    默认窗口 since=14 个交易日(约2周), 并发后应<3s"""
    import concurrent.futures as _cf
    import datetime as _dt
    now = now or datetime.datetime.now()
    try:
        from ttrade import config_ttrade as _tc
        from ttrade import account as _tacc
        from core.indicators import build_ind
        from common import quotes as _q
        from common import labels as _labels
        from quant import estim as _estim
    except Exception:
        return {}
    # ① since 默认14天 (2周交易日窗口)
    _since_cfg = getattr(_tc, "DASH_SINCE", "")
    if not _since_cfg:
        _since_cfg = (now - _dt.timedelta(days=21)).strftime("%Y-%m-%d")   # 21天≈15交易日≈3周窗口留缓冲
    since = _since_cfg
    ops = _stock_ops()
    codes = list(positions.keys())

    # ---- 日线 bar 聚合 (5日/周/月) ----
    def _aggregate_bars(bars, period):
        """period: 'd'=原日线, '5d'=5日线, 'w'=周, 'm'=月; 分时另处理"""
        if period == "d":
            return bars
        if not bars:
            return []
        out = []
        bucket = None
        for b in bars:
            dt_str = (b.get("dt") or "")[:10]
            try:
                d = datetime.date.fromisoformat(dt_str)
            except Exception:
                continue
            if period == "5d":
                key = d.toordinal() // 5
            elif period == "w":
                key = d.isocalendar()[0] * 100 + d.isocalendar()[1]
            elif period == "m":
                key = d.year * 100 + d.month
            else:
                continue
            if bucket is None or bucket["_k"] != key:
                if bucket:
                    out.append(bucket["bar"])
                bucket = {"_k": key, "_first": d, "bar": {
                    "dt": dt_str, "open": b["open"], "high": b["high"],
                    "low": b["low"], "close": b["close"],
                    "vol": b.get("vol") or 0}}
            else:
                bucket["bar"]["high"] = max(bucket["bar"]["high"], b["high"])
                bucket["bar"]["low"] = min(bucket["bar"]["low"], b["low"])
                bucket["bar"]["close"] = b["close"]
                bucket["bar"]["vol"] = (bucket["bar"]["vol"] or 0) + (b.get("vol") or 0)
        if bucket:
            out.append(bucket["bar"])
        return out

    # ---- 多周期均线 ----
    def _ma_arr(bars, n):
        out = [None] * len(bars)
        s = 0
        for i, b in enumerate(bars):
            v = b.get("close") or 0
            s += v
            if i >= n - 1:
                out[i] = round(s / n, 3)
                s -= bars[i - n + 1].get("close") or 0
        return out

    def _one(code):
        p = positions.get(code, {})
        if not p:
            return code, None
        try:
            bars = _q.fetch_kline_bars_cached(code, klt=_T_KLT, lmt=_T_BARS)
        except Exception:
            return code, None
        if not bars:
            return code, None
        if (bars[-1].get("dt") or "")[:10] == now.strftime("%Y-%m-%d") and now.hour < 15:
            bars = bars[:-1]
        ind = build_ind(bars)
        k0 = next((k for k, b in enumerate(bars) if (b.get("dt") or "")[:10] >= since), 0)
        win = bars[k0:]
        if not win:
            return code, None
        wdates = {(b.get("dt") or "")[:10] for b in win}
        lq = live.get(code) or {}
        px = lq.get("price") or last_prices.get(code) or win[-1].get("close")
        bc = _tacc.basis_cost(p)
        prev0 = bars[k0 - 1].get("close") if k0 > 0 else None
        chg = []
        for i, b in enumerate(win):
            pc = win[i - 1].get("close") if i > 0 else prev0
            chg.append(round(b["close"] / pc - 1, 4) if pc else None)
        _day = _labels.daily_labels(bars)
        base = {
            "name": p.get("name") or "", "shares": int(p.get("shares") or 0),
            "cost": round(bc, 3) if bc else None,
            "close": round(px, 3) if px else None,
            "pnl_pct": round((px / bc - 1) * 100, 2) if bc and px else None,
            "float_pnl": round(int(p.get("shares") or 0) * (px - bc), 2) if bc and px else None,
            "range_chg": round(px / win[0]["close"] - 1, 4) if px and win else None,
            "ops": [o for o in ops.get(code, []) if o["date"] in wdates],
            # 关键价位(2026-12-11): 与量化报告同口径 quant.estim.snapshot,
            # 支撑=MA20/20日低, 压力=20日高/60日高; 以已收盘日K为准, 盘中不变
            "levels": {k: (round(v, 3) if isinstance(v, (int, float)) else None)
                       for k, v in _estim.snapshot(bars).items()
                       if k in ("sup1", "sup2", "res1", "res2")},
            # 日级全量标签(2026-12-15): 多类别同时命中; 盘中标签单列, 未收盘仅供参考
            "labels": {"day": _day["primary"], "day_all": _day["all"],
                       "day_groups": _day["groups"], "day_metrics": _day["metrics"],
                       "intra": _labels.intraday_label(lq.get("pct"), lq.get("vr"))},
            # 原始日线(全量, 供多周期聚合)
            "raw_daily": bars,
        }
        # ② 多周期: d / 5d / w / m (聚合后再 since 过滤窗口)
        periods = {}
        for period in ("d", "5d", "w", "m"):
            agg = _aggregate_bars(bars, period)
            # 全量聚合 bar 用来算均线 (MA 需要前面足够多 bar)
            full_bars = agg
            # 过滤 since 后的 bar 作为展示窗口
            agg_win = [b for b in agg if (b.get("dt") or "") >= since]
            if not agg_win:
                agg_win = agg[-15:] if len(agg) >= 15 else agg   # 保底至少15根
            periods[period] = {
                "bars": [{"dt": (b.get("dt") or "")[:10],
                          "open": round(b["open"], 3), "close": round(b["close"], 3),
                          "high": round(b["high"], 3), "low": round(b["low"], 3),
                          "vol": round((b.get("vol") or 0), 1)} for b in agg_win],
                "days": [(b.get("dt") or "")[:10] for b in agg_win],
                "ma5": _ma_arr(full_bars, 5)[-len(agg_win):],
                "ma10": _ma_arr(full_bars, 10)[-len(agg_win):],
                "ma20": _ma_arr(full_bars, 20)[-len(agg_win):],
            }
        base["periods"] = periods
        base.update(periods["d"])   # 兼容前端默认用 d 字段
        return code, base
    out = {}
    with _cf.ThreadPoolExecutor(max_workers=8) as ex:
        for code, data in ex.map(_one, codes):
            if data:
                out[code] = data
    return out


def _tt_live_pnl(st, px):
    """盘中实时「今日净T盈亏」(2026-12-29):
    daily_history 的今日收盘行只在收盘 EOD 流程写入, 盘中 dh[-1] 仍是上一交易日,
    直接取会让看板卡片整天冻结在昨日数字。这里与 ttrade.account.build_eod_summary 同口径:
    T腿FIFO配对(闭合腿=已回补, 未闭合腿按现价浮动), 腿盈亏已扣双边费用;
    累计净 = cum_ledger 台账浮动盈亏 - 累计费用(同 EOD net_cum 公式)。"""
    try:
        from ttrade.account import t_leg_pairs
        from ttrade.ledger import t_pnl
        trades = st.get("today_trades") or []
        _info, rows = t_leg_pairs(trades, px or {})
        realized = floating = 0.0
        for r in rows:
            pn = float(r[5] or 0.0)
            if str(r[6] or "").startswith("已闭合"):
                realized += pn
            else:
                floating += pn
        last_prices = st.get("last_prices") or {}
        gross_cum = 0.0
        for c, led in (st.get("cum_ledger") or {}).items():
            gross_cum += t_pnl(led, float((px or {}).get(c)
                                          or last_prices.get(c) or 0))
        return {
            "today_net": round(realized + floating, 2),
            "today_realized": round(realized, 2),
            "today_floating": round(floating, 2),
            "today_fees": st.get("today_fee") or 0,
            "cum_net": round(gross_cum - float(st.get("cum_fee") or 0), 2),
        }
    except Exception:
        return None


def _tt_trade_enrich(trades, px):
    """今日逐笔成交补充展示字段(2026-12-29 用户需求):
      基础价 = 该笔配对腿的成交价(未回补/未平腿用最新价作浮动基准)
      单笔盈亏 = 该笔成交分摊的价差盈亏, 已扣本笔分摊费用
      同一T的两条腿各摊一半, 因此该列合计 ≈ 今日净T盈亏, 不会重复计量
    返回 {id(成交记录): {base_price, pnl, pnl_kind}}
    """
    res = {}
    try:
        from ttrade.account import t_leg_pairs
        _info, rows, details = t_leg_pairs(trades, px or {}, with_detail=True)
    except Exception:
        return res

    def acc(t, base, qty, pnl, kind, state, is_open=False):
        d = res.setdefault(id(t), {"base": 0.0, "bq": 0, "pnl": 0.0,
                                   "kind": kind, "state": state,
                                   "mq": 0, "oq": 0})
        if base:
            d["base"] += float(base) * qty
            d["bq"] += qty
        d["pnl"] += float(pnl or 0)
        d["oq" if is_open else "mq"] += qty

    for pair, legs in zip(rows, details):
        if not legs:
            continue
        status = str(pair[6] or "")
        if len(legs) == 1:                       # 隔日T / 未回补单腿
            t, q = legs[0]
            if status.startswith("未平") or status.startswith("未回补"):
                st_short = "未回补" if status.startswith("未回补") else "未平T仓"
                acc(t, (px or {}).get(t.get("code")) or t.get("price"),
                    q, pair[5], "浮动", st_short, is_open=True)
            else:                                # 隔日T: 昨买价为基础价
                acc(t, t.get("yday_buy") or pair[2], q, pair[5], "已实现", "已闭合")
            continue
        buy = next((x for x in legs if x[0].get("side") == "buy"), None)
        sell = next((x for x in legs if x[0].get("side") == "sell"), None)
        if not buy or not sell:
            continue
        q = buy[1]
        bp = float(buy[0].get("price") or 0)
        sp = float(sell[0].get("price") or 0)
        gross = q * (sp - bp)
        for t, qq in legs:
            other = sp if t is buy[0] else bp       # 对手腿价 = 本笔基础价
            f_all = float(t.get("fee") or 0)
            f_share = f_all * (qq / t["qty"]) if t.get("qty") else 0.0
            acc(t, other, qq, gross / 2.0 - f_share, "已实现", "已闭合")
    # 状态以"是否仍有未配对股数"为准: 同一笔可能既参与闭合配对又有余量未配对,
    # 只要 oq>0 就按未回补/未平T仓展示(2026-12-29 修复全部误判为已闭合)
    for t in trades:
        d = res.get(id(t))
        if d and d["oq"] > 0:
            d["state"] = "未回补" if t.get("side") == "sell" else "未平T仓"
    for d in res.values():
        d["base_price"] = round(d["base"] / d["bq"], 3) if d["bq"] else None
        d["pnl"] = round(d["pnl"], 2)
    return res


def _tt_overview(st, dh, today_trades, unclosed, total_asset, cash,
                 live_pnl=None):
    """T 侧账户概况(与日报 summary 同口径):
    当前总资产/可用现金/累计费用/今日·累计净T/今日买卖笔数/历史胜率。
    今日盈亏优先级: 收盘已写入的今日 daily_history 行 > 盘中实时试算 live_pnl
    > 最近一个交易日行(开盘前/rollover 后无当日成交时)。"""
    today_key = st.get("today") or ""
    idx = next((i for i, d in enumerate(dh) if d.get("date") == today_key), -1)
    if idx >= 0:
        today_dh = dh[idx]
        prev = dh[idx - 1] if idx >= 1 else {}
    elif live_pnl:
        today_dh = {}
        prev = dh[-1] if dh else {}      # 最新历史行=上一交易日, 作"较昨日"基准
    else:
        today_dh = dh[-1] if dh else {}
        prev = dh[-2] if len(dh) >= 2 else {}
    trades = today_trades or []
    if live_pnl and idx < 0:
        v_net = live_pnl["today_net"]
        v_real = live_pnl["today_realized"]
        v_float = live_pnl["today_floating"]
        v_fees = live_pnl["today_fees"]
        v_cum = live_pnl["cum_net"]
    else:
        v_net = today_dh.get("t_pnl_net")
        v_real = today_dh.get("t_realized")
        v_float = today_dh.get("t_floating")
        v_fees = today_dh.get("fees")
        v_cum = today_dh.get("cum_net")
    buy = sum(1 for t in trades
              if "买" in (t.get("side_txt") or "")
              or str(t.get("side") or "").upper().startswith("B"))
    sell = sum(1 for t in trades
               if "卖" in (t.get("side_txt") or "")
               or str(t.get("side") or "").upper().startswith("S"))
    days = [d for d in dh if (d.get("n_trades") or 0) > 0]
    wins = [d for d in days if (d.get("t_pnl_net") or 0) > 0]
    prev_total = _fmt(prev.get("total_asset"))
    return {
        "total_asset": _fmt(total_asset),
        "cash": _fmt(cash),
        "cum_fee": _fmt(st.get("cum_fee") or 0),
        "prev_total": prev_total,
        "day_chg": (round(total_asset - prev_total, 2)
                    if prev_total and total_asset else None),
        "today_net": v_net,
        "today_realized": v_real,
        "today_floating": v_float,
        "today_fees": v_fees,
        "cum_net": v_cum,
        "prev_cum_net": prev.get("cum_net"),
        "today_buy": buy, "today_sell": sell,
        "today_unclosed": len(unclosed or []),
        "trade_days": len(days), "win_days": len(wins),
        "win_rate": round(len(wins) / len(days) * 100, 1) if days else None,
        "hold_n": len(st.get("positions") or {}),
    }


# ================= ttrade 关注个股(2026-12-22) =================
WATCH_PATH = os.path.join(config.TT_DATA_DIR, "watchlist.json")


def _watch_load():
    """关注个股 {code: name}(保持添加顺序); 兼容旧格式 [code, ...]"""
    d = _read_json(WATCH_PATH, {}) or {}
    if isinstance(d, list):
        return {str(c).strip()[:6]: "" for c in d if str(c).strip()}
    if isinstance(d, dict):
        return {str(k).strip()[:6]: str(v or "")
                for k, v in d.items() if str(k).strip()}
    return {}


def _watch_save(m):
    try:
        os.makedirs(os.path.dirname(WATCH_PATH), exist_ok=True)
        tmp = WATCH_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WATCH_PATH)
        return True
    except Exception:
        return False


def _resolve_stock(query):
    """代码或名称 -> (code, name); 失败 (None, 错误信息)
    支持: 6位代码 / sh600519 / 中文简称 或拼音(东财suggest优先, 腾讯smartbox兜底)"""
    import re as _re
    s = str(query or "").strip()
    if not s:
        return None, "请输入股票代码或名称"
    m = _re.match(r"^(?:sh|sz|bj)?(\d{6})$", s, _re.I)
    if m:
        code = m.group(1)
        name = ""
        try:
            from common import quotes as _q
            qt = (_q.fetch_quotes([code]) or {}).get(code) or {}
            name = qt.get("name") or ""
        except Exception:
            pass
        if not name:
            return None, f"未找到股票: {s}"
        return code, name
    try:
        import requests
        r = requests.get("http://searchapi.eastmoney.com/api/suggest/get",
                         params={"input": s, "type": 14,
                                 "token": "D43BF722C8E33BDC906FB84D85E326E8",
                                 "count": 10},
                         timeout=8, headers={"User-Agent": "Mozilla/5.0"},
                         proxies={"http": None, "https": None})
        rows = ((r.json().get("QuotationCodeTable") or {}).get("Data") or [])
        cands = [(str(d.get("Code") or ""), str(d.get("Name") or ""))
                 for d in rows
                 if d.get("MktNum") in ("0", "1")
                 and _re.match(r"^\d{6}$", str(d.get("Code") or ""))]
        for c, nm in cands:                    # 精确/包含优先
            if nm == s or (s and (s in nm or nm in s)):
                return c, nm
        if cands:
            return cands[0]
    except Exception:
        pass
    try:                                       # 腾讯smartbox兜底: v_hint="sh~600519~贵州茅台~gzmt~GP-A"
        import requests
        r = requests.get("https://smartbox.gtimg.cn/s3/",
                         params={"v": 2, "q": s, "t": "all"}, timeout=8,
                         headers={"User-Agent": "Mozilla/5.0"})
        mm = _re.search(r"(?:sh|sz|bj)~(\d{6})~([^~]+)~", r.text or "")
        if mm:
            try:
                nm = json.loads('"' + mm.group(2) + '"')
            except Exception:
                nm = mm.group(2)
            return mm.group(1), nm
    except Exception:
        pass
    return None, f"未找到匹配股票: {s}"


def watch_add(query):
    code, name = _resolve_stock(query)
    if not code:
        return {"ok": False, "msg": name}
    w = _watch_load()
    w[code] = name or w.get(code) or ""
    if not _watch_save(w):
        return {"ok": False, "msg": "关注列表写入失败"}
    return {"ok": True, "code": code, "name": w[code]}


def watch_remove(code):
    code = str(code or "").strip()[:6]
    w = _watch_load()
    if code in w:
        w.pop(code, None)
        if not _watch_save(w):
            return {"ok": False, "msg": "关注列表写入失败"}
    return {"ok": True}


def ttrade_pos_add(q, shares, cost):
    """ttrade 实时持仓手动新增(2026-12-30): 不直写 sim_state.json(盘中runner内存态
    会覆盖外部修改), 落标记 data/ttrade/pos_add.json 由 runner 启动/每轮合并入账"""
    code, name = _resolve_stock(str(q or "").strip())
    if not code:
        return {"ok": False, "msg": name}
    try:
        shares = int(shares)
        cost = float(cost)
    except (TypeError, ValueError):
        return {"ok": False, "msg": "股数/成本需为数字"}
    if shares <= 0 or shares % 100:
        return {"ok": False, "msg": "股数需为100的整数倍"}
    if cost <= 0:
        return {"ok": False, "msg": "成本需大于0"}
    try:
        from ttrade import state as tstate
    except Exception as e:
        return {"ok": False, "msg": f"ttrade模块加载失败: {e}"}
    st = _state_ttrade()
    if code in (st.get("positions") or {}):
        return {"ok": False, "msg": f"{name or code} 已在实时持仓中, 无需重复新增"}
    if any(str(m.get("code")) == code for m in tstate.read_pos_add()):
        return {"ok": False, "msg": f"{name or code} 已提交待入账, 请勿重复提交"}
    marker = {"code": code, "name": name or code, "shares": shares, "cost": cost,
              "ts": datetime.datetime.now().strftime("%m-%d %H:%M")}
    ok, dmsg = tstate.commit_pos_add_direct(marker)
    if ok:
        # 同步落标记: runner下一轮消费标记对齐内存态(防其周期性落盘覆盖本次新增)
        tstate.append_pos_add(marker)
        return {"ok": True, "code": code, "name": name or code,
                "msg": f"{name or code} 已入账: {shares}股@{cost}, "
                       f"现金扣减{round(shares * cost, 2):,.2f}"}
    # 直接入账失败(状态文件缺失/损坏): 退化为标记队列, runner下轮/启动时入账
    tstate.append_pos_add(marker)
    return {"ok": True, "code": code, "name": name or code,
            "msg": f"{name or code} 已登记 {shares}股@{cost}, 待runner入账({dmsg})"}


def _attach_concept(*lists):
    """给个股行附细分题材标签(同花顺概念; 本地缓存优先, 缺失的后台渐进补齐, 不阻塞接口)"""
    codes = [str(r.get("code")) for lst in lists for r in (lst or []) if r.get("code")]
    if not codes:
        return
    try:
        from common import stock_concept
        tags = stock_concept.get_tags(list(dict.fromkeys(codes)))
    except Exception:
        return
    for lst in lists:
        for r in (lst or []):
            r["concept"] = tags.get(str(r.get("code"))) or []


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

    watch_map = _watch_load()
    wcodes = [c for c in watch_map if c not in positions]
    codes = list(positions.keys()) + wcodes
    live = _live_quotes(codes) if codes else {}
    # 最新数据获取时间(2026-12-22): 实时行情时间戳(epoch秒) -> 看板标题旁展示
    _tsl = [v.get("ts") for v in live.values() if isinstance(v.get("ts"), (int, float))]
    data_ts = int(max(_tsl)) if _tsl else None
    # 持仓股日K+操作点 (异步一次性拉完)
    stocks = _build_stocks(positions, live, last_prices)

    pos_rows = []
    total_mv = 0.0
    for code, p in positions.items():
        name = p.get("name") or ""
        shares = int(p.get("shares") or 0)
        cost = float(p.get("cost") or 0)
        lq = live.get(code) or {}
        px = lq.get("price") or last_prices.get(code)
        if px is None:
            px = 0.0
        mv = px * shares
        total_mv += mv
        pnl = (px - cost) * shares if cost and px else None
        pctr = (px / cost - 1) if cost and px else None
        env = v3_env.get(code) or {}
        # 当日涨跌幅: 优先实时行情, 缺失时用 v3 前收盘价推算
        day_pct = lq.get("pct")
        prev_close = _num(env.get("prev_close"))
        if day_pct is None and prev_close and px:
            day_pct = (px / prev_close - 1) * 100
        leg = v3_legs.get(code)
        row = {
            "code": code, "name": name, "shares": shares, "cost": _fmt(cost),
            "last_price": _fmt(px) or 0, "market_value": _fmt(mv),
            "floating_pnl": _fmt(pnl), "pct": _pct(pctr),
            "day_pct": round(day_pct, 2) if isinstance(day_pct, (int, float)) else None,
            "prev_close": prev_close,
            "day_pnl": (round((px - prev_close) * shares, 2)
                        if prev_close and px else None),
            "env": {"gap": _pct(env.get("gap")), "weak": env.get("weak"),
                    "flat": env.get("flat"), "one_way_dn": env.get("one_way_dn"),
                    "prev_close": env.get("prev_close"), "ma20": _fmt(env.get("ma20")),
                    "atr": _fmt(env.get("atr"))},
            "leg": ({"sell_price": leg.get("sell_price"), "qty0": leg.get("qty0"),
                     "qty": leg.get("qty"), "fills": leg.get("fills"),
                     "n_legs": leg.get("n_legs")} if leg else None),
            "spike_peak": v3_spike.get(code),
            "idle": code in v3_idle,
            # 支撑/压力位: 复用已拉取的日K价位快照(缺失显示 -)
            "levels": (stocks.get(code) or {}).get("levels"),
            # 日级量价标签(2026-12-13) + 盘中实时量价标签(2026-12-14)
            "labels": (stocks.get(code) or {}).get("labels"),
            "vr": lq.get("vr") if isinstance(lq.get("vr"), (int, float)) else None,
        }
        pos_rows.append(row)
    # 关注个股(2026-12-22 用户需求): 与实时持仓同格式同指标; 无持股/成本/盈亏, 无 v3环境/T腿
    watch_rows = []
    if wcodes:
        wpos = {c: {"name": watch_map.get(c) or (live.get(c) or {}).get("name") or c,
                    "shares": 0, "cost": 0} for c in wcodes}
        try:
            stocks.update(_build_stocks(wpos, live, last_prices))
        except Exception:
            pass
        for code in wcodes:
            lq = live.get(code) or {}
            sd = stocks.get(code) or {}
            bars = sd.get("raw_daily") or []
            name = watch_map.get(code) or lq.get("name") or code
            px = lq.get("price") or (bars[-1].get("close") if bars else None)
            prev_close = bars[-1].get("close") if bars else None
            day_pct = lq.get("pct")
            if day_pct is None and prev_close and px:
                day_pct = (px / prev_close - 1) * 100
            watch_rows.append({
                "code": code, "name": name, "shares": None, "cost": None,
                "last_price": _fmt(px) or 0, "market_value": None,
                "floating_pnl": None, "pct": None,
                "day_pct": round(day_pct, 2) if isinstance(day_pct, (int, float)) else None,
                "prev_close": _fmt(prev_close),
                "day_pnl": None, "env": {}, "leg": None,
                "spike_peak": None, "idle": False,
                "levels": sd.get("levels"), "labels": sd.get("labels"),
                "vr": lq.get("vr") if isinstance(lq.get("vr"), (int, float)) else None,
            })
    total_asset = cash + total_mv
    _attach_concept(pos_rows, watch_rows)
    base_total = float(baseline.get("total_asset") or 0)
    today_dh = next((d for d in dh if d.get("date") == today), {})
    # 盘中 daily_history 尚无今日行(EOD 收盘流程才写入): 用实时价对成交流水试算,
    # 否则"今日净T盈亏"卡片会一直显示上一交易日数字(2026-12-29 修复)
    px_all = dict(last_prices)
    for _c, _q in (live or {}).items():
        if isinstance(_q, dict) and _q.get("price"):
            px_all[_c] = _q["price"]
    live_pnl = (_tt_live_pnl(st, px_all)
                if (today_trades or st.get("today_ledger")) else None)
    if today_dh:
        pnl_net, pnl_real, pnl_float, pnl_fees, cum_net = (
            today_dh.get("t_pnl_net"), today_dh.get("t_realized"),
            today_dh.get("t_floating"), today_dh.get("fees"),
            today_dh.get("cum_net"))
    elif live_pnl:
        pnl_net, pnl_real, pnl_float, pnl_fees, cum_net = (
            live_pnl["today_net"], live_pnl["today_realized"],
            live_pnl["today_floating"], live_pnl["today_fees"],
            live_pnl["cum_net"])
    else:
        _last_dh = dh[-1] if dh else {}
        pnl_net, pnl_real, pnl_float, pnl_fees, cum_net = (
            _last_dh.get("t_pnl_net"), _last_dh.get("t_realized"),
            _last_dh.get("t_floating"), _last_dh.get("fees"),
            _last_dh.get("cum_net"))
    unclosed = [{"code": c, **(v3_legs[c] or {})} for c in v3_legs
                if (v3_legs.get(c) or {}).get("qty", 0) > 0]
    trades_desc = sorted(today_trades, key=lambda t: (t.get("date", ""), t.get("time", "")),
                         reverse=True)
    # 逐笔补充基础价/单笔盈亏(2026-12-29): 需对原始成交记录算, 用 id() 映射回描述列表
    tr_extra = _tt_trade_enrich(today_trades, px_all)
    tr_rows = []
    for t in trades_desc:
        ex = tr_extra.get(id(t)) or {}
        tr_rows.append({"date": t.get("date"), "time": t.get("time"),
                        "code": t.get("code"), "name": t.get("name"),
                        "side": t.get("side"), "side_txt": t.get("side_txt"),
                        "qty": t.get("qty"), "price": t.get("price"),
                        "amount": t.get("amount"), "fee": t.get("fee"),
                        "shares_before": t.get("shares_before"),
                        "shares_after": t.get("shares_after"),
                        "base_price": ex.get("base_price"),
                        "pnl": ex.get("pnl"), "pnl_kind": ex.get("kind"),
                        "state": ex.get("state"),
                        "note": t.get("note"), "strat": t.get("strat")})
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
        "today_pnl_net": pnl_net,
        "today_realized": pnl_real,
        "today_floating": pnl_float,
        "today_fees": pnl_fees,
        "today_trades_count": len(today_trades),
        "cum_net": cum_net,
        "positions": pos_rows,
        "watch": watch_rows,
        "pending_add": _pending_pos_add(),
        "today_trades": tr_rows,
        "unclosed_legs": unclosed,
        "daily_history": [{"date": d.get("date"), "n_trades": d.get("n_trades"),
                           "t_pnl_net": d.get("t_pnl_net"),
                           "total_asset": d.get("total_asset"),
                           "cum_net": d.get("cum_net"),
                           "account_pnl": d.get("account_pnl")} for d in dh[-30:]],
        "plan": plan,
        "data_ts": data_ts,
        "stocks": stocks,
        # 账户概况(2026-12-11): 与 T 侧日报同口径, 供看板"账户概况·资金曲线"使用
        "overview": _tt_overview(st, dh, today_trades, unclosed, total_asset, cash,
                                 live_pnl=live_pnl),
    }


# ================= quant 实时 =================
def _quant_plans(held):
    """日后操作计划(结构化): 复用 core.adaptive.build_exit_plan, 与量化日报同口径
    返回每只持仓的明日动作、出场线、阶梯止盈分档"""
    out = []
    try:
        from core import adaptive
        from common import quotes as _q
    except Exception:
        return out
    for code, a in (held or {}).items():
        bars = None
        # 只读本地增量缓存, 不联网(缺缓存时用账户内 px 兜底)
        loader = getattr(_q, "_k180_load", None)
        if loader:
            try:
                bars = (loader(code) or {}).get("bars") or None
            except Exception:
                bars = None
        else:
            try:
                bars = _q.fetch_kline_bars_cached(code, klt=101, lmt=120)
            except Exception:
                bars = None
        ep = None
        try:
            # 盘中剔除今日未收盘bar(与runner/EOD同口径), 避免ATR/收盘未定导致出场线漂移
            if bars:
                _now = datetime.datetime.now()
                if ((bars[-1].get("dt") or "")[:10] == _now.strftime("%Y-%m-%d")
                        and _now.hour < 15):
                    bars = bars[:-1]
            ep = adaptive.build_exit_plan(a, bars)
        except Exception:
            ep = None
        p = a.get("pending") or {}
        act, cond = "持有", ""
        if p.get("act") == "SELL":
            act, cond = "卖出", "已挂卖出单 · 明日开盘执行"
        elif p.get("act") == "BUY_ADD":
            act, cond = "加仓", "补足仓位 · 明日开盘执行"
        out.append({
            "code": code, "name": a.get("name"), "shares": int(a.get("sh") or 0),
            "cost": _fmt(a.get("cost")),
            "close": _fmt(ep.get("close")) if ep else _fmt(a.get("px")),
            "pf_pct": (round(ep["pf"] * 100, 2)
                       if ep and ep.get("pf") is not None else None),
            "hmax": _fmt(ep.get("hmax")) if ep else None,
            "act": act, "cond": cond,
            "lines": [{"kind": l.get("kind"), "price": _fmt(l.get("price")),
                       "note": l.get("note")} for l in (ep or {}).get("lines") or []],
            "tiers": [{"band": t.get("band"), "line": _fmt(t.get("line")),
                       "est": t.get("est"), "cur": t.get("cur")}
                      for t in (ep or {}).get("tiers") or []],
        })
    return out


def quant():
    from quant import account as qacc
    st = _read_json(qacc.STATE_PATH, {}) or {}
    if not st:
        return {"error": f"未找到 quant 状态文件: {qacc.STATE_PATH}"}
    accounts = st.get("accounts") or {}
    cand_pool = st.get("cand_pool") or {}
    day_plan = st.get("day_plan") or {}
    equity = st.get("equity") or []
    # 今日 = 权益/计划/流水中的最新日期(盘中引擎尚未写当日权益时也能看到当日计划与成交)
    qh, qr = _read_csv(qacc.TRADES_CSV)
    _dates = [(equity[-1].get("date") if equity else "") or ""]
    _dates += [d for d in day_plan.keys() if d]
    _dates += [r[0] for r in qr if r and r[0]]
    today = max(_dates) if _dates else ""
    pool_cash = float(st.get("pool_cash") or 0)
    baseline_total = float(st.get("baseline_total") or 0)
    # 子账户现金合计: 与引擎/日报口径一致(engine.py: total=Σ(cash+sh*px)+pool_cash)
    # 注意: state 里的 free_cash 是初始化时的死快照, 不代表当前现金, 不可参与估值
    acc_cash = sum(float(a.get("cash") or 0) for a in accounts.values())

    held = {c: a for c, a in accounts.items() if int(a.get("sh") or 0) > 0}
    live = _live_quotes(list(held.keys())) if held else {}
    # 实时持仓参考 ttrade 格式(2026-12-23 用户需求): 复用 _build_stocks 补
    # 支撑/压力位、日级全量标签+盘中量价标签(与 ttrade 实时持仓同口径)
    try:
        _qpos_in = {c: {"name": a.get("name") or "", "shares": int(a.get("sh") or 0),
                        "cost": float(a.get("cost") or 0)} for c, a in held.items()}
        qstocks = _build_stocks(_qpos_in, live, {}) if _qpos_in else {}
    except Exception:
        qstocks = {}
    _today_s = datetime.date.today().isoformat()
    pos_rows = []
    total_mv = 0.0
    for code, a in held.items():
        sh = int(a.get("sh") or 0)
        cost = float(a.get("cost") or 0)
        lq = live.get(code) or {}
        px = lq.get("price") or a.get("px") or 0
        mv = px * sh
        total_mv += mv
        pnl = (px - cost) * sh if cost and px else None
        pctr = (px / cost - 1) if cost and px else None
        sd = qstocks.get(code) or {}
        # 昨收: 优先日K(逐日窗口)中今日之前的最后一根收盘, 缺失时用实时涨跌幅反推
        prev_close = None
        for b in reversed(sd.get("raw_daily") or []):
            if (b.get("dt") or "")[:10] < _today_s:
                prev_close = b.get("close")
                break
        if prev_close is None and px and isinstance(lq.get("pct"), (int, float)):
            prev_close = px / (1 + lq["pct"] / 100.0)
        day_pnl = round((px - prev_close) * sh, 2) if prev_close and px else None
        pos_rows.append({
            "code": code, "name": a.get("name") or "", "shares": sh,
            "cost": _fmt(cost), "last_price": _fmt(px) or 0,
            "market_value": _fmt(mv), "floating_pnl": _fmt(pnl), "pct": _pct(pctr),
            "day_pct": (round(lq["pct"], 2)
                        if isinstance(lq.get("pct"), (int, float)) else None),
            "day_pnl": day_pnl, "prev_close": _fmt(prev_close),
            "hold_d": a.get("hold_d"), "last_date": a.get("last_date"),
            "entry_px": a.get("entry_px"), "hmax": a.get("hmax"),
            "pending": a.get("pending"),
            "levels": sd.get("levels"),
            "vr": (lq.get("vr") if isinstance(lq.get("vr"), (int, float)) else None),
            "labels": sd.get("labels") or _daily_labels(code),  # 含盘中量价(ttrade同口径)
        })
    total_asset = acc_cash + pool_cash + total_mv
    # 候选观察池: 沿用日报按综合分排序的Top12口径, 只读状态文件
    pool_sorted = sorted(cand_pool.values(),
                         key=lambda e: -(e.get("score") if e.get("score") is not None else -1e9))
    # 潜龙战法当日买点信号始终展示(即使分数未进Top12)
    pool_show = list(pool_sorted[:12])
    pool_show += [e for e in pool_sorted
                  if e.get("ql_signal") and e not in pool_show][:6]
    candidate_rows = []
    for e in pool_show:
        code = str(e.get("code") or "")
        first_close = e.get("first_close")
        chg_in = (e.get("close") / first_close - 1) if first_close else None
        tags = sorted(e.get("tags") or [],
                      key=lambda t: (t.get("s") is not None, t.get("s") or 0), reverse=True)
        tag_names = [str(t.get("n") or "") for t in tags if t.get("n")]
        if len(tag_names) > 3:
            tag_names = tag_names[:3] + [f"+{len(tag_names) - 3}"]
        candidate_rows.append({
            "code": code, "name": e.get("name") or (accounts.get(code) or {}).get("name") or "",
            "board": e.get("board_disp") or "·".join(
                x for x in (e.get("board_kind_cn"), e.get("board_name")) if x),
            "score": _fmt(e.get("score")), "mom_pct": _pct(e.get("mom")),
            "close": _fmt(e.get("close")), "pct_chg": _pct(e.get("pct_chg")),
            "chg_in_pct": _pct(chg_in), "first_date": e.get("first_date"),
            "last_date": e.get("last_date"), "hits": e.get("hits"),
            "tags": tag_names, "held": code in held, "in_main": e.get("in_main"),
            "extreme": e.get("extreme"), "sup1": e.get("sup1"), "res1": e.get("res1"),
            "reason": e.get("reason"),
        })
    # 当日计划(今日)
    today_plan = []
    dp_today = day_plan.get(today) or {}
    for code, v in dp_today.items():
        if code == "_meta" or not isinstance(v, dict):
            continue
        name = (v.get("name") or (v.get("rec") or {}).get("name")
                or (accounts.get(code) or {}).get("name")
                or (cand_pool.get(code) or {}).get("name") or "")
        today_plan.append({"code": code, "name": name, "act": v.get("act"),
                           "status": v.get("status"), "price": v.get("price"),
                           "reason": v.get("reason"), "note": v.get("note"),
                           "ts": v.get("ts"), "rec": v.get("rec")})
    today_plan.sort(key=lambda x: x.get("ts") or "")
    # 当日成交(从 quant_trades.csv 过滤今日)
    today_trades = []
    for r in qr:
        if r and r[0] == today:
            d = {k: (r[i] if i < len(r) else "") for i, k in enumerate(qh)}
            code = str(d.get("code") or "")
            d["name"] = (d.get("name") or (accounts.get(code) or {}).get("name")
                         or (cand_pool.get(code) or {}).get("name") or "")
            today_trades.append(d)
    today_trades.reverse()
    # 今日计划/成交合并表(2026-12-17用户需求): 计划与成交合成一张表, 已成交计划
    # 直接带上成交明细(股数/价/金额), 成交中无对应计划的补行; 不再重复列两条
    _ACT_CN = {"SELL": "卖出", "BUY_TREND": "趋势买入", "BUY_SCALP": "超跌买入",
               "BUY_ADD": "加仓", "BUY": "买入", "HOLD": "持有"}
    _ST_CN = {"pending": "待执行", "filled": "已成交", "cancelled": "已取消"}
    _SIDE_CN = {"BUY": "买入", "SELL": "卖出"}
    flow, seen = [], set()
    for p in today_plan:
        rec = p.get("rec") or {}
        if rec:
            p["qty"] = rec.get("qty")
            p["amount"] = rec.get("amount")
            p["fee"] = rec.get("fee")
            if rec.get("price") is not None:
                p["price"] = rec.get("price")
            if rec.get("reason"):
                p["reason"] = rec.get("reason")
            seen.add((str(p.get("code")), str(rec.get("date") or today),
                      str(rec.get("side") or ""), str(rec.get("qty"))))
        else:
            p.setdefault("qty", None)
            p.setdefault("amount", None)
            p.setdefault("fee", None)
        p["act_cn"] = _ACT_CN.get(p.get("act"), p.get("act") or "-")
        p["status_cn"] = _ST_CN.get(p.get("status"), p.get("status") or "-")
        flow.append(p)
    for t in today_trades:
        key = (str(t.get("code")), str(t.get("date")),
               str(t.get("side") or ""), str(t.get("qty")))
        if key in seen:
            continue
        flow.append({
            "code": t.get("code"), "name": t.get("name") or "",
            "act": t.get("side"), "act_cn": _SIDE_CN.get(t.get("side"), t.get("side") or "-"),
            "status": "filled", "status_cn": "已成交",
            "qty": t.get("qty"), "price": t.get("price"),
            "amount": t.get("amount"), "fee": t.get("fee"),
            "reason": t.get("reason") or "", "note": t.get("leg") or "",
            "ts": t.get("ts") or None,
        })
    # 历史清仓记录: 由成交流水还原每轮建仓→清仓(按清仓日倒序)
    closed_history = qacc.closed_rounds()
    # 历史操作日志(2026-12-23用户需求): 逐笔成交明细(买入/卖出/加减仓), 时间精确到时分秒
    _side_cn = {"BUY": "买入", "SELL": "卖出"}
    trade_log = []
    for r in qr:
        if not r:
            continue
        d = {k: (r[i] if i < len(r) else "") for i, k in enumerate(qh)}
        code = str(d.get("code") or "")
        try:
            qty = int(float(d.get("qty") or 0))
        except (TypeError, ValueError):
            qty = d.get("qty")
        trade_log.append({
            "date": d.get("date"), "ts": (d.get("ts") or "").strip(),
            "code": code,
            "name": d.get("name") or (accounts.get(code) or {}).get("name") or "",
            "side": d.get("side"), "side_cn": _side_cn.get(d.get("side"), d.get("side") or "-"),
            "qty": qty, "price": _num(d.get("price")),
            "amount": _num(d.get("amount")), "fee": _num(d.get("fee")),
            "reason": (d.get("reason") or "").strip(), "leg": d.get("leg") or "",
        })
    trade_log.sort(key=lambda x: (x["date"] or "", x["ts"] or ""), reverse=True)
    _attach_concept(pos_rows, candidate_rows)
    return {
        "init_date": st.get("init_date"), "today": today,
        "baseline_total": _fmt(baseline_total),
        "free_cash": _fmt(acc_cash), "pool_cash": _fmt(pool_cash),
        "total_asset": _fmt(total_asset),
        "account_pnl_vs_baseline": _fmt(total_asset - baseline_total) if baseline_total else None,
        "positions": pos_rows,
        "candidate_pool": candidate_rows, "candidate_pool_count": len(cand_pool),
        "today_plan": today_plan,
        "today_trades": today_trades,
        "today_flow": flow,
        "closed_history": closed_history,
        "trade_log": trade_log,
        "equity": [{"date": e.get("date"), "total": e.get("total")} for e in equity[-30:]],
        # 总览 + 日后操作计划(2026-12-11): 对齐 dashboard_quant 口径
        "overview": {
            "total": _fmt(total_asset), "baseline_total": _fmt(baseline_total),
            "chg": _fmt(total_asset - baseline_total) if baseline_total else None,
            "chg_pct": (round((total_asset - baseline_total) / baseline_total * 100, 2)
                        if baseline_total else None),
            "daily_pnl": _quant_daily_pnl(equity),
            "daily_pnl_pct": _quant_daily_pnl(equity, pct=True),
            "pool_cash": _fmt(pool_cash), "cum_fee": _fmt(st.get("cum_fee") or 0),
            "day_trades": len(today_trades), "init_date": st.get("init_date"),
        },
        "plans": _quant_plans(held),
    }


def _quant_daily_pnl(equity, pct=False):
    """当日盈亏 = 今日权益 − 昨日权益(与日报唯一口径一致)"""
    if len(equity or []) < 2:
        return None
    p0, p1 = equity[-2].get("total"), equity[-1].get("total")
    if not p0 or p1 is None:
        return None
    d = p1 - p0
    return round(d / p0 * 100, 2) if pct else round(d, 2)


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
    # 2026-12-14 用户需求: 界面不再显示券商/代码(隐藏随行保存), 只维护
    # 股票名称/成本/现价/持股/更新日期/备注; 市值/盈亏/盈亏比由前端自动算
    return {"headers": head, "rows": rows, "disp": he.HOLD_DISP,
            "hidden": ["券商", "代码"],
            "csv_path": config.CSV_PATH,
            "tt_holdings": config.TT_HOLDINGS_CSV,
            "qt_holdings": config.QT_HOLDINGS_CSV}


def holdings_save(rows, auto=False):
    import holdings_editor as he
    head, _ = he._read_csv(config.CSV_PATH)
    rows = [[str(c) for c in r] for r in (rows or [])]
    rows = [r[:len(head)] + [""] * (len(head) - len(r)) for r in rows]
    if "券商" in head:   # 券商列不显示: 手工新增行沿用母表默认值, 保持分发/剔除口径一致
        bi = head.index("券商")
        dft = he._default_broker()
        for r in rows:
            if not r[bi].strip() and dft:
                r[bi] = dft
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
    return {"ok": True, "msg": msg, "headers": head, "rows": rows}


def qmt_status():
    """国金QMT接入状态(看板诊断用): 装包/连接/客户端目录/账号"""
    from common import qmt_bridge as qmt
    return qmt.status()


def qmt_holdings():
    """从QMT拉当前持仓 -> 母表行(dict), 供看板一键同步; 同时带回可用资金"""
    from common import qmt_bridge as qmt
    try:
        rows = qmt.holdings_rows()
    except Exception as e:
        return {"ok": False, "rows": [], "msg": f"QMT同步失败: {e}"}
    try:
        a = qmt.assets()
    except Exception:
        a = None
    return {"ok": True, "rows": rows, "assets": a,
            "msg": f"已从QMT同步 {len(rows)} 只持仓"}


def holdings_quotes(codes):
    """持仓页"现价"自动匹配(2026-12-14用户需求: 现价不用手填):
    按代码批量取最新价, 前端打开抽屉/点刷新即回填并联动市值盈亏"""
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        return {"prices": {}, "ts": datetime.datetime.now().strftime("%H:%M:%S")}
    from common import quotes
    try:
        q = quotes.fetch_quotes(codes) or {}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    out = {}
    for c, v in q.items():
        p = (v or {}).get("price")
        if p:
            out[c] = {"price": p, "pct": (v or {}).get("pct")}
    return {"prices": out, "ts": datetime.datetime.now().strftime("%H:%M:%S")}


def holdings_ocr(img_b64):
    """持仓截图识别(复用 holdings_editor 的RapidOCR解析, 不写文件):
    返回 {ok, msg, rows:[{code,name,cost,px,qty,date,note,broker}], cash, warn}
    前端按 代码/股票名称 匹配已有行直接更新, 匹配不到则追加"""
    import base64
    import cv2
    import numpy as np
    import holdings_editor as he
    try:
        data = base64.b64decode(img_b64 or "")
        img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return {"ok": False, "msg": "图片解码失败, 请确认上传的是截图文件"}
        ocr = he._get_ocr()
        result, _ = ocr(img)
        rows, cash, warn = he._parse_shot(result or [], he._default_broker())
        n = len(rows)
        return {"ok": True, "rows": rows, "cash": cash, "warn": warn,
                "msg": (f"识别到 {n} 行持仓, 已高亮更新, 请核对后保存"
                        if n else "未识别到持仓行")}
    except RuntimeError as e:
        return {"ok": False, "msg": str(e)}
    except Exception as e:
        return {"ok": False, "msg": f"识别失败: {type(e).__name__}: {e}"}


def holdings_distribute(tt=True, qt=True):
    import holdings_editor as he
    try:
        return {"ok": True, "msg": he._distribute(tt=tt, qt=qt)}
    except OSError as e:
        return {"ok": False, "msg": f"分发失败: {e}"}
