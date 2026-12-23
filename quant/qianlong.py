# -*- coding: utf-8 -*-
"""潜龙战法规则内核(2026-12-21 用户需求: 图片策略具现化到quant选股池, 打标"潜龙")

原文链条: 低位首板试盘 -> 放量断板不崩 -> 缩量守线洗盘 -> 二波主升
  - 只认涨停: 没有出现过涨停的票一律不做
  - 低位: 首板前60日累计涨幅<20%; 首板收盘处于近250日价格区间下40%
  - 涨停试盘: 实体阳线涨停(C-O)/昨收>3%(排除一字板), 连板1~2板; 连板期爆量换手为成色加分
  - 放量断板不崩: 断板日量>前一涨停日量; 跌幅>-5%; 不跌停; 收盘>=当日(H+L)/2
  - 生命线=断板日最低价(盘中破不算, 收盘跌破即失效); 平台高点=断板日最高价
  - 震荡洗盘: 均量<断板日量×0.7 且量能趋势递减; 收盘站上MA5且MA5上行; 重心抬高
  - 震荡3~15交易日(超期降级); 大势过滤=上证收盘>=MA20(可开关)
  - 买点A: 缩量回踩5日线/生命线不破低吸; B: 放量突破平台高点确认二波
完全无未来函数: 只使用截至评估日收盘的日K数据; 买点由引擎次日开盘执行。
本模块只做规则计算与候选产出, 不直接写账本/不落盘; 落池/打标由 quant/strategies/pool.py 负责。
"""
import datetime
import glob
import json
import os

import config_quant as config


def _no_permission(code):
    c = str(code)
    return c.startswith(tuple(config.PICK_EXCLUDE_PREFIX))


def _is_st(name):
    return "ST" in (name or "").upper()


def _limit_ratio(code):
    """涨停幅度: 创业板/科创板20%, 其余10%(ST/无权限已在前面剔除)"""
    return 0.195 if str(code)[:3] in ("300", "301", "688", "689") else 0.098


def _is_limit_up(prev_close, bar, code):
    if prev_close <= 0:
        return False
    return (bar["close"] / prev_close - 1 >= _limit_ratio(code)
            and bar["close"] >= bar["high"] - 0.005)


def _is_limit_down(prev_close, bar, code):
    if prev_close <= 0:
        return False
    return bar["close"] / prev_close - 1 <= -_limit_ratio(code) + 0.002


def _sma(closes, n, i):
    if i < n - 1:
        return None
    return sum(closes[i - n + 1:i + 1]) / n


def _avg(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _vol_prior_avg(bars, i, n=5):
    if i < n:
        return None
    return sum(b["vol"] for b in bars[i - n:i]) / n


def market_ok(idx_bars, rep_date=None, ma_n=None):
    """大势过滤: 上证截至 rep_date 收盘 >= MA20; 数据不足时放行(fail-open)"""
    ma_n = ma_n or config.QL_MKT_MA
    if not idx_bars:
        return True
    bars = [b for b in idx_bars if not rep_date or str(b["dt"])[:10] <= rep_date]
    if len(bars) < ma_n:
        return True
    closes = [b["close"] for b in bars]
    return closes[-1] >= sum(closes[-ma_n:]) / ma_n


def _low_ok(bars, f):
    """首板日f的低位检查 -> (ok, pre_gain, range_pos)"""
    if f < 1:
        return False, None, None
    pd_ = config.QL_LOW_PRE_DAYS
    base_i = f - 1 - pd_
    if base_i < 0 or bars[base_i]["close"] <= 0:
        return False, None, None
    pre_gain = bars[f - 1]["close"] / bars[base_i]["close"] - 1
    if pre_gain >= config.QL_LOW_PRE_MAX:
        return False, pre_gain, None
    lb = config.QL_LOW_LOOKBACK
    start = max(0, f - lb + 1)
    if f - start + 1 < 120:                 # 生产缓存约190根, 至少120根起算
        return False, pre_gain, None
    win = bars[start:f + 1]
    hi = max(b["high"] for b in win)
    lo = min(b["low"] for b in win)
    if hi <= lo:
        return False, pre_gain, None
    pos = (bars[f]["close"] - lo) / (hi - lo)
    if pos > config.QL_LOW_POS_MAX:
        return False, pre_gain, pos
    return True, pre_gain, pos


def _empty(why=""):
    return {"in_pattern": False, "stage": "", "signal": "", "score": None,
            "life": None, "platform": None, "osc_days": 0,
            "break_dt": "", "board_dt": "", "reason": why, "checks": {}}


def _score_of(r):
    if r["signal"] == "B":
        s = config.QL_SCORE_B
    elif r["signal"] == "A":
        s = config.QL_SCORE_A
    else:
        return None
    if r.get("ht"):
        s += config.QL_SCORE_VOLTURN_BONUS
    if (r.get("shrink_ratio") is not None
            and r["shrink_ratio"] < 0.50):
        s += config.QL_SCORE_SHRINK_BONUS
    if r.get("pos") is not None and r["pos"] <= 0.20:
        s += config.QL_SCORE_LOW_BONUS
    return round(min(s, config.QL_SCORE_MAX), 2)


def _reason_of(r):
    sig = r.get("signal")
    life, pad, osc = r.get("life") or 0, r.get("platform") or 0, r.get("osc_days") or 0
    ratio = r.get("shrink_ratio")
    rt = f"{ratio:.0%}" if ratio is not None else "-"
    tail = []
    if r.get("ht"):
        tail.append("连板爆量")
    if not r.get("mkt_ok", True):
        tail.append("大势弱")
    tail_txt = ("·" + "/".join(tail)) if tail else ""
    if sig == "B":
        return (f"潜龙B号·放量突破平台{pad:.2f}(生命线{life:.2f}, 震荡{osc}日, "
                f"缩量{rt}, 突破量{r.get('brk_vol_x', 0):.1f}x5日均量{tail_txt})")
    if sig == "A":
        return (f"潜龙A号·缩量回踩5日线/生命线不破(生命线{life:.2f}, "
                f"平台{pad:.2f}, 震荡{osc}日, 缩量{rt}{tail_txt})")
    if r.get("stage") == "试盘":
        return f"潜龙观察·低位涨停试盘{r.get('boards', 1)}板(待次日断板)"
    if r.get("stage") == "断板":
        return f"潜龙观察·放量断板不崩(生命线{life:.2f}, 平台{pad:.2f}, 待震荡洗盘)"
    if r.get("stage") == "超期":
        return f"潜龙观察·震荡超{config.QL_OSC_MAX}日未启动(降级)"
    return f"潜龙观察·震荡洗盘第{osc}日(生命线{life:.2f}, 平台{pad:.2f}, 缩量{rt})"


def evaluate(bars, code, name="", idx_bars=None, rep_date=None, mkt_ok=None):
    """评估单只标的截至最后一根(或rep_date)的潜龙状态, 返回dict(无未来函数)
    stage: 试盘/断板/洗盘/A/B/超期; signal: A/B/''; in_pattern: 是否处于有效跟踪状态"""
    if not bars:
        return _empty("无日K")
    if rep_date:
        bars = [b for b in bars if str(b["dt"])[:10] <= rep_date]
    if len(bars) < config.QL_MIN_BARS:
        return _empty("日K不足")
    if _is_st(name):
        return _empty("ST")
    if _no_permission(code):
        return _empty("无权限")
    if bars[-1]["close"] < config.QL_PRICE_MIN:
        return _empty("低价")
    if mkt_ok is None:
        mkt_ok = market_ok(idx_bars, rep_date)
    j = len(bars) - 1
    closes = [b["close"] for b in bars]
    # 扫描近端可能的首板起点(回看窗口覆盖震荡上限+连板上限)
    start_i = max(1, j - (config.QL_OSC_MAX + config.QL_BOARDS_MAX + 4))
    results = []
    for f in range(start_i, j + 1):
        if not _is_limit_up(bars[f - 1]["close"], bars[f], code):
            continue
        if f >= 2 and _is_limit_up(bars[f - 2]["close"], bars[f - 1], code):
            continue                                    # 不是首板起点
        b = f
        while (b + 1 <= j and (b + 1 - f + 1) <= config.QL_BOARDS_MAX
               and _is_limit_up(bars[b]["close"], bars[b + 1], code)):
            b += 1
        L = b - f + 1
        if L > config.QL_BOARDS_MAX:
            continue
        # 实体阳线涨停(排除一字板)
        if not all((bars[d]["close"] - bars[d]["open"]) / bars[d - 1]["close"]
                   > config.QL_BODY_MIN for d in range(f, b + 1)):
            continue
        low_ok, pre_gain, pos = _low_ok(bars, f)
        if not low_ok:
            continue
        # 连板途中爆量换手(量能代理)
        ht = False
        for d in range(f, b + 1):
            if d >= 20:
                av20 = sum(x["vol"] for x in bars[d - 20:d]) / 20.0
                if av20 > 0 and bars[d]["vol"] > av20 * config.QL_VOLTURN_X:
                    ht = True
                    break
        if config.QL_VOLTURN_HARD and not ht:
            continue
        k = b + 1                                        # 断板日
        base = {"f": f, "b": b, "k": k, "boards": L, "ht": ht,
                "pre_gain": pre_gain, "pos": pos, "life": None, "platform": None,
                "board_dt": bars[f]["dt"][:10], "break_dt": "",
                "osc_days": 0, "signal": "", "shrink_ratio": None,
                "brk_vol_x": None, "mkt_ok": bool(mkt_ok), "in_pattern": True}
        if k > j:                                        # 今日仍处涨停试盘
            base.update({"stage": "试盘", "board_dt": bars[b]["dt"][:10],
                         "reason": ""})
            results.append(base)
            continue
        # 断板不崩 + 放量
        v_break, v_last = bars[k]["vol"], bars[b]["vol"]
        brk_pct = bars[k]["close"] / bars[k - 1]["close"] - 1
        mid = (bars[k]["high"] + bars[k]["low"]) / 2
        if not (v_break > v_last
                and brk_pct > config.QL_BREAK_DROP_MIN
                and not _is_limit_down(bars[k - 1]["close"], bars[k], code)
                and bars[k]["close"] >= mid):
            continue
        life, platform = bars[k]["low"], bars[k]["high"]
        base.update({"life": life, "platform": platform,
                     "break_dt": bars[k]["dt"][:10]})
        if k == j:
            base.update({"stage": "断板", "reason": ""})
            results.append(base)
            continue
        # 震荡期守线: 任一日收盘跌破生命线即失效
        if any(bars[d]["close"] < life for d in range(k + 1, j + 1)):
            continue
        osc_days = j - k
        base["osc_days"] = osc_days
        if osc_days > config.QL_OSC_MAX:
            base.update({"stage": "超期", "reason": ""})
            results.append(base)
            continue
        v_osc = [bars[d]["vol"] for d in range(k + 1, j + 1)]
        v_osc_avg = _avg(v_osc)
        shrink_ratio = v_osc_avg / v_break if v_break > 0 else 1.0
        shrink = shrink_ratio < config.QL_SHRINK_X
        ma5_j, ma5_p = _sma(closes, 5, j), _sma(closes, 5, j - 1)
        ma5_up = bool(ma5_j is not None and ma5_p is not None and ma5_j > ma5_p)
        close_ok = bool(ma5_j is not None and closes[j] > ma5_j)
        center_up = closes[j] >= closes[k + 1] if osc_days >= 1 else False
        m2 = min(2, len(v_osc))
        vol_trend = (_avg(v_osc[-m2:]) <= _avg(v_osc[:m2]) * 1.05) if m2 else True
        pv5 = _vol_prior_avg(bars, j, 5)
        vj = bars[j]["vol"]
        brk_vol_x = (vj / pv5) if pv5 and pv5 > 0 else 0.0
        base.update({"shrink_ratio": shrink_ratio, "brk_vol_x": brk_vol_x,
                     "ht_vol": ht})
        sig = ""
        if (config.QL_OSC_MIN <= osc_days <= config.QL_OSC_MAX
                and len(v_osc) >= 1):
            # B: 放量突破平台高点(断板日最高价), 震荡期缩量用突破前一日口径
            if (config.QL_BUY_B_EN and closes[j] > platform
                    and closes[j] > bars[j]["open"] and pv5
                    and vj > pv5 * config.QL_BREAKOUT_VOL_X):
                if osc_days >= 2:
                    v_prev = _avg([bars[d]["vol"] for d in range(k + 1, j)])
                    prev_shrink = v_prev < v_break * config.QL_SHRINK_X
                else:
                    prev_shrink = True
                if prev_shrink and ma5_up and close_ok and center_up:
                    sig = "B"
            # A: 缩量回踩5日线/生命线不破低吸
            if not sig and config.QL_BUY_A_EN:
                touch = ((ma5_j is not None and bars[j]["low"]
                          <= ma5_j * (1 + config.QL_TOUCH_TOL))
                         or bars[j]["low"] <= life * (1 + config.QL_TOUCH_TOL))
                if (touch and ma5_j is not None and closes[j] >= ma5_j
                        and closes[j] >= life and pv5
                        and vj < pv5 * config.QL_PULLBACK_VOL_X
                        and shrink and ma5_up and close_ok and center_up
                        and vol_trend):
                    sig = "A"
        if sig and config.QL_MKT_FILTER_EN and not mkt_ok:
            sig = ""                                     # 大势过滤未过: 仅跟踪不触发买点
        base["signal"] = sig
        base["stage"] = sig or "洗盘"
        base["checks"] = {"shrink": shrink, "ma5_up": ma5_up,
                          "close_gt_ma5": close_ok, "center_up": center_up,
                          "vol_trend": vol_trend, "mkt_ok": bool(mkt_ok),
                          "boards": L, "ht": ht, "pre_gain": pre_gain,
                          "pos": pos, "shrink_ratio": shrink_ratio}
        base["score"] = _score_of(base) if sig else None
        base["reason"] = _reason_of(base)
        results.append(base)
    if not results:
        return _empty("未匹配潜龙形态")
    # 有信号优先(按B>A, 同信号取最近首板); 否则取最近的跟踪阶段
    pri = {"B": 7, "A": 6, "洗盘": 5, "断板": 4, "试盘": 3, "超期": 2}
    results.sort(key=lambda r: (pri.get(r["stage"], 0), r["f"]), reverse=True)
    best = results[0]
    out = {k: v for k, v in best.items() if k not in ("f", "b", "k")}
    out.update({"f": best["f"], "b": best["b"], "k": best["k"]})
    return out


def _read_cache_bars(code):
    """读本地日K缓存(不触发外呼); 失败返回[]"""
    try:
        p = os.path.join(config.KLINE_CACHE_DIR, f"101_{code}.json")
        rec = json.load(open(p, encoding="utf-8"))
        return rec.get("bars") or []
    except Exception:
        return []


def _load_names():
    """本地名称缓存(仅离线缓存宇宙/兜底展示用): 优先 names.json, 其次状态文件"""
    names = {}
    for p in (os.path.join(config.DATA_DIR, "cache", "succ", "names.json"),):
        try:
            with open(p, encoding="utf-8") as f:
                names.update(json.load(f))
        except Exception:
            pass
    return names


def _cached_universe():
    """本地日K缓存池 -> [{code,name}](仅单跑诊断/离线扫描用)"""
    names = _load_names()
    out = []
    for p in glob.glob(os.path.join(config.KLINE_CACHE_DIR, "101_*.json")):
        code = os.path.basename(p)[4:-5]
        if _no_permission(code) or _is_st(names.get(code, "")):
            continue
        out.append({"code": code, "name": names.get(code, code)})
    return out


def scan(rep_date, state, universe=None, idx_bars=None, now=None,
         use_cache_universe=False):
    """潜龙每日扫描: 当日选股宇宙 + state['ql_watch']监控池 -> A/B买点信号 + 更新监控池
    universe: [{code,name,board_bk,board_name,board_kind_cn,...}](picker扫描结果附带)
    use_cache_universe: 单跑/离线时用本地日K缓存池代替当日选股宇宙
    返回 {"signals": [...], "watch": [...], "mkt_ok": bool, "scanned": int}"""
    if not getattr(config, "QIANLONG_EN", False):
        return {"signals": [], "watch": [], "mkt_ok": True, "scanned": 0}
    from common import quotes                       # 惰性导入(纯规则函数可离线复用)
    now = now or datetime.datetime.now()
    info = {}
    for u in (universe or []):
        if u.get("code"):
            info[str(u["code"])] = dict(u)
    if use_cache_universe and not info:
        names = _load_names()
        for u in _cached_universe():
            info[u["code"]] = {"code": u["code"],
                               "name": names.get(u["code"], u["code"])}
    watch = state.get("ql_watch") if isinstance(state, dict) else {}
    watch = watch if isinstance(watch, dict) else {}
    codes = set(info) | set(watch)
    mkt_ok_val = market_ok(idx_bars, rep_date)
    signals, new_watch = [], {}
    # 仅丢弃"真实当前交易日盘中未完成bar"(用系统时钟判定, 兼容run_strategy --date回放历史日)
    real_now = datetime.datetime.now()
    today = real_now.strftime("%Y-%m-%d")
    intraday = real_now.hour < 15
    for code in sorted(codes):
        meta = info.get(code) or watch.get(code) or {}
        name = meta.get("name") or code
        if _is_st(name) or _no_permission(code):
            continue
        bars = _read_cache_bars(code)
        if not use_cache_universe and (not bars or (
                rep_date and str(bars[-1]["dt"])[:10] < rep_date)):
            # 当日宇宙标的已由选股scan刷新缓存(直接读文件, 不重复外呼);
            # 仅监控池中掉出当日宇宙的标的(或缓存缺失)才做增量刷新
            try:
                bars = quotes.fetch_kline_bars_cached(
                    code, klt=101, lmt=config.QL_FETCH_LMT)
            except Exception:
                continue
        if not bars:
            continue
        if not bars:
            continue
        if intraday:                                 # 盘中丢弃未完成当日bar
            bars = [b for b in bars if str(b["dt"])[:10] < today] or bars
        if rep_date:
            bars = [b for b in bars if str(b["dt"])[:10] <= rep_date]
        if not bars:
            continue
        last_dt = str(bars[-1]["dt"])[:10]
        if use_cache_universe and rep_date and last_dt != rep_date:
            continue                                 # 离线扫描要求数据对齐评估日
        r = evaluate(bars, code, name, idx_bars=idx_bars, rep_date=rep_date,
                     mkt_ok=mkt_ok_val)
        if not r.get("in_pattern"):
            continue
        close = bars[-1]["close"]
        mom20 = (close / bars[-21]["close"] - 1) if len(bars) >= 21 else 0.0
        pct = (close / bars[-2]["close"] - 1) if len(bars) >= 2 else 0.0
        if r.get("signal"):
            bn = meta.get("board_name") or "潜龙战法"
            bd = meta.get("board_disp") or (f"行业·{bn}" if meta.get("board_name")
                                            else "潜龙战法")
            sig_item = {
                "code": code, "name": name,
                "board_bk": meta.get("board_bk", ""),
                "board_name": bn, "board_kind": meta.get("board_kind", "industry"),
                "board_kind_cn": meta.get("board_kind_cn", "行业"),
                "board_disp": bd, "board_mom": meta.get("board_mom", 0.0),
                "mom": mom20, "mom20": mom20, "close": close, "pct_chg": pct,
                "score": r["score"], "ql": True, "ql_score": r["score"],
                "ql_signal": r["signal"], "ql_stage": r["stage"],
                "ql_life": r.get("life"), "ql_platform": r.get("platform"),
                "ql_osc_days": r.get("osc_days", 0),
                "ql_break_dt": r.get("break_dt", ""),
                "ql_checks": r.get("checks", {}),
                "reason": r.get("reason", ""), "extreme": False,
            }
            signals.append(sig_item)
        if r.get("stage") in ("试盘", "断板", "洗盘"):
            new_watch[code] = {
                **(meta if isinstance(meta, dict) else {}),
                "code": code, "name": name, "stage": r.get("stage"),
                "life": r.get("life"), "platform": r.get("platform"),
                "osc_days": r.get("osc_days", 0),
                "signal": r.get("signal", ""),
                "first_date": meta.get("first_date") or rep_date,
                "last_date": rep_date,
                "reason": r.get("reason", ""),
            }
    if isinstance(state, dict):
        state["ql_watch"] = dict(
            sorted(new_watch.items(),
                   key=lambda kv: kv[1].get("last_date", ""), reverse=True)
            [:(getattr(config, "QL_WATCH_MAX", 200))])
    return {"signals": signals,
            "watch": list((state.get("ql_watch") or {}).values()),
            "mkt_ok": mkt_ok_val,
            "scanned": len(codes)}
