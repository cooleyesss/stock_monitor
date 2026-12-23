# -*- coding: utf-8 -*-
"""候选观察池(逐字迁自quant/engine.py): 入池/刷新/冷却/择优与每日扫描
"""
import config_quant as config
from quant import picker
from quant import account
from quant import qianlong
from quant.strategies.base import _is_hot, _is_st
from quant.strategies import mainline


_SUCC_POOL = [None]          # 本次扫描内的主线承接池缓存(只读状态文件, 不触发取数)


def _succ_pool():
    if _SUCC_POOL[0] is None:
        try:
            from common import succession
            _SUCC_POOL[0] = succession.pool()
        except Exception:
            _SUCC_POOL[0] = {}
    return _SUCC_POOL[0]


def _tags(p):
    """入选策略标签 [{n: 标签名, s: 分数(可选)}]: 六因子/主线/连板极端 用多因子综合分,
    主线承接·龙头/中军 来自 common/succession 承接池(无独立分数, 展示时排最后)"""
    tags = []
    if p.get("score") is not None and not p.get("ql"):
        tags.append({"n": "六因子", "s": p["score"]})
        if p.get("in_main"):
            tags.append({"n": "主线", "s": p["score"]})
        if p.get("extreme"):
            tags.append({"n": "连板极端", "s": p["score"]})
    s = _succ_pool().get(p["code"])
    if s:
        tags.append({"n": "主线承接·" + (s.get("role") or "")})
    if p.get("ql_signal") or p.get("ql"):
        tags.append({"n": getattr(config, "QL_TAG", "潜龙"),
                     "s": p.get("ql_score", p.get("score"))})
    return tags


def _pool_entry(p, rep_date):
    """候选池条目(剥离bars大对象, 只留展示/排序字段; v4含多因子分/因子值/截面z分)"""
    return {"code": p["code"], "name": p["name"],
            "board_kind_cn": p.get("board_kind_cn", ""),
            "board_name": p.get("board_name", ""),
            "board_disp": p.get("board_disp", ""),
            "board_mom": p.get("board_mom", 0.0),
            "mom": p["mom"], "close": p["close"],
            "score": p.get("score"), "m120": p.get("m120"),
            "mom20": p.get("mom20"),
            "r5": p.get("r5"), "bias": p.get("bias"), "vol20": p.get("vol20"),
            "vr": p.get("vr"),
            "z_m120": p.get("z_m120"), "z_mom20": p.get("z_mom20"),
            "z_vol20": p.get("z_vol20"), "z_bias": p.get("z_bias"),
            "z_vr": p.get("z_vr"),
            "brank": p.get("brank"), "z_brank": p.get("z_brank"),
            "first_close": p["close"],          # v5: 入池首日收盘价(入池后涨跌基准)
            "res1": p.get("res1"), "res2": p.get("res2"),   # v5: 压力位/强压力
            "sup1": p.get("sup1"), "sup2": p.get("sup2"),   # v5: MA20支撑/强支撑
            "pct_chg": p.get("pct_chg"),        # v5: 当日涨跌
            "reason": p.get("reason", ""),
            "extreme": p.get("extreme", False),
            "in_main": p.get("in_main", False),      # 主线内候选(2026-12-03 主线优先选股)
            # 潜龙战法字段(2026-12-21): 命中即打标[潜龙], 记录买点/生命线/平台高点等
            "ql": bool(p.get("ql")),
            "ql_signal": p.get("ql_signal", ""),
            "ql_stage": p.get("ql_stage", ""),
            "ql_life": p.get("ql_life"),
            "ql_platform": p.get("ql_platform"),
            "ql_osc_days": p.get("ql_osc_days"),
            "ql_break_dt": p.get("ql_break_dt", ""),
            "ql_score": p.get("ql_score"),
            "tags": _tags(p),
            "first_date": rep_date, "last_date": rep_date, "hits": 1}


def _pool_upsert(state, passing, rep_date):
    """过门槛候选入池/刷新(动量/close/板块/extreme/多因子分/因子值/截面z分更新,
    hits累计上榜次数)"""
    pool = state.setdefault("cand_pool", {})
    for p in passing:
        c = p["code"]
        if c in pool:
            e = pool[c]
            e.update({"mom": p["mom"], "close": p["close"],
                      "board_mom": p.get("board_mom", e.get("board_mom", 0.0)),
                      "board_name": p.get("board_name", e.get("board_name", "")),
                      "board_kind_cn": p.get("board_kind_cn",
                                             e.get("board_kind_cn", "")),
                      "board_disp": p.get("board_disp", e.get("board_disp", "")),
                      "extreme": p.get("extreme", e.get("extreme", False)),
                      "score": p.get("score", e.get("score")),
                      "m120": p.get("m120", e.get("m120")),
                      "mom20": p.get("mom20", e.get("mom20")),
                      "r5": p.get("r5", e.get("r5")),
                      "bias": p.get("bias", e.get("bias")),
                      "vol20": p.get("vol20", e.get("vol20")),
                      "vr": p.get("vr", e.get("vr")),
                      "z_m120": p.get("z_m120", e.get("z_m120")),
                      "z_mom20": p.get("z_mom20", e.get("z_mom20")),
                      "z_vol20": p.get("z_vol20", e.get("z_vol20")),
                      "z_bias": p.get("z_bias", e.get("z_bias")),
                      "z_vr": p.get("z_vr", e.get("z_vr")),
                      "brank": p.get("brank", e.get("brank")),
                      "z_brank": p.get("z_brank", e.get("z_brank")),
                      "pct_chg": p.get("pct_chg", e.get("pct_chg")),
                      "res1": p.get("res1", e.get("res1")),
                      "res2": p.get("res2", e.get("res2")),
                      "sup1": p.get("sup1", e.get("sup1")),
                      "sup2": p.get("sup2", e.get("sup2")),
                      "reason": p.get("reason", e.get("reason", "")),
                      # 潜龙字段按当日信号重建: 先清旧值, 当日有潜龙信号再由 _ql_scan_upsert 合并
                      "ql": False, "ql_signal": "", "ql_stage": "",
                      "ql_life": None, "ql_platform": None, "ql_osc_days": None,
                      "ql_break_dt": "", "ql_score": None,
                      "tags": _tags(p),
                      "last_date": rep_date})
            e["hits"] += 1
        else:
            pool[c] = _pool_entry(p, rep_date)


def _pool_upsert_ql(state, sigs, rep_date):
    """潜龙战法买点信号入池/合并(2026-12-21):
    - 新标的: 建池条目, score=潜龙成色分(与六因子同池排序), tags含[潜龙]
    - 已在池: 保留六因子既有score/因子字段, 追加[潜龙]标签与潜龙字段(不覆盖六因子口径)"""
    pool = state.setdefault("cand_pool", {})
    for p in sigs or []:
        c = p["code"]
        if c in pool:
            e = pool[c]
            if e.get("score") is None:
                e["score"] = p.get("ql_score")
            e["close"] = p.get("close", e.get("close"))
            e["mom"] = p.get("mom", e.get("mom"))
            e["pct_chg"] = p.get("pct_chg", e.get("pct_chg"))
            if not e.get("first_close"):
                e["first_close"] = p.get("close")
            e["ql"] = True
            e["ql_signal"] = p.get("ql_signal", "")
            e["ql_stage"] = p.get("ql_stage", "")
            e["ql_life"] = p.get("ql_life")
            e["ql_platform"] = p.get("ql_platform")
            e["ql_osc_days"] = p.get("ql_osc_days")
            e["ql_break_dt"] = p.get("ql_break_dt", "")
            e["ql_score"] = p.get("ql_score")
            tags = [t for t in (e.get("tags") or [])
                    if t.get("n") != getattr(config, "QL_TAG", "潜龙")]
            tags.append({"n": getattr(config, "QL_TAG", "潜龙"),
                         "s": p.get("ql_score")})
            e["tags"] = tags
            r = p.get("reason") or ""
            if r and r not in (e.get("reason") or ""):
                e["reason"] = ((e.get("reason") or "") + " | " + r).strip(" |")
            e["last_date"] = rep_date
            e["hits"] = int(e.get("hits") or 0) + 1
        else:
            e = _pool_entry(p, rep_date)
            e["first_close"] = p.get("close")
            pool[c] = e


def _ql_scan_upsert(state, rep_date, universe, idx_bars=None, dry=False):
    """潜龙战法每日扫描+入池(供调仓日与非调仓日统一调用, 全天只扫一次)"""
    if not getattr(config, "QIANLONG_EN", False):
        return None
    try:
        res = qianlong.scan(rep_date, state, universe=universe,
                            idx_bars=idx_bars)
    except Exception as e:
        print("[量化] 潜龙战法扫描失败:", e)
        account.append_log(f"{rep_date} 潜龙战法扫描失败: {e}", dry=dry)
        return None
    sigs = res.get("signals") or []
    if sigs:
        _pool_upsert_ql(state, sigs, rep_date)
    account.append_log(
        f"{rep_date} 潜龙战法: 扫描{res.get('scanned', 0)}只, "
        f"监控池{len(res.get('watch', []))}只, 买点信号{len(sigs)}只"
        + (f"[{'/'.join(p['name'] + '(' + p['code'] + ')' + p.get('ql_signal', '') for p in sigs[:8])}]"
           if sigs else ""), dry=dry)
    return res


def _pool_cool(state, cd, cal, rep_date):
    """候选池标的冷却判定(卖出后PICK_COOLDOWN个交易日内禁再入选)"""
    sd = state.get("last_sell", {}).get(cd)
    return bool(sd and cal and sd in cal and rep_date in cal
                and (cal.index(rep_date) - cal.index(sd)) < config.PICK_COOLDOWN)


def _pool_best(state, cal, rep_date, extra_exclude=()):
    """候选池择优: 排除持仓/挂单/有现金/冷却/额外排除, 取前PICK_TOPK
    v3口径(与回测一致): 只认当日刷新的候选(全市场每日重扫, 无需跨日累积),
    按多因子分排序(极端沉底), 连板行情判定停用
    冷却豁免(2026-11-10 用户规则): 特别好机会(_is_hot达标)忽略冷却期参与择优"""
    v3 = config.PICK_V3_EN
    zt_on = (picker.limitup_market_on()
             if config.PICK_EXTREME_EN and not v3 else False)
    out = []
    for c, e in state.get("cand_pool", {}).items():
        if _is_st(e.get("name")):
            continue                            # 死规则: ST股不入建仓目标
        if v3 and e.get("last_date") != rep_date:
            continue                            # v3: 只用当日快照(同回测"当日cands")
        a = state["accounts"].get(c)
        if a and (a["sh"] > 0 or a.get("pending") or a["cash"] > 0):
            continue
        if c in extra_exclude:
            continue
        if _pool_cool(state, c, cal, rep_date) and not _is_hot(e):
            continue                            # 冷却中, 除非特别好机会豁免
        if (e.get("ql_signal") and not getattr(config, "QL_TRADE_EN", True)
                and not any(t.get("n") == "六因子" for t in (e.get("tags") or []))):
            continue                            # 潜龙开关关闭时仅展示不入建仓择优
        out.append(e)
    if v3:
        out.sort(key=mainline._key)             # 主线内候选优先(无主线标记时顺序不变)
    else:
        ex_first = (not config.PICK_EXTREME_EN) or zt_on
        out.sort(key=lambda x: ((not x.get("extreme", False)) if ex_first
                                else (x.get("extreme", False)), -x["mom"]))
    return out[:config.PICK_TOPK], zt_on


def _daily_pool_scan(state, rep_date, cal, dry, sel=None, idx_bars=None):
    """每日候选观察池扫描(用户规则②: 随时选股累积入池, 调仓日池内择优建仓)
    ①超龄出池: last_date距今≥PICK_POOL_KEEP个交易日(无日历则清空重建)
    ②扫描: 调仓日复用_rebalance结果(择优建仓模式下其已入池, 不重复);
        非调仓日独立跑picker.select(失败容错跳过)
    ③入池/刷新: 过门槛候选更新动量与last_date, hits累计上榜次数
    ④每日计算池内择优(与建仓同口径): 调仓日按此实际建仓, 非调仓日日报展示
    返回 (snapshot, obs_best, zt_on, res); res=本轮picker.select原始结果
    (非调仓日好机会旁路时传给_rebalance复用, 全天仅一次全市场扫描), 未扫描为None;
    总开关关闭时返回 (None, None, None, None)"""
    if not (config.PICK_DAILY_EN or config.PICK_POOL_OBS):
        return None, None, None, None
    res = None
    pool = state.setdefault("cand_pool", {})
    for c in list(pool):                            # 死规则: ST股清除出候选池
        if _is_st(pool[c].get("name")):
            del pool[c]
    if cal and rep_date in cal:
        ri = cal.index(rep_date)
        for c in list(pool):
            ld = pool[c]["last_date"]
            if ld not in cal or ri - cal.index(ld) >= config.PICK_POOL_KEEP:
                del pool[c]                      # 超龄未再上榜, 出池
    else:
        pool.clear()                             # 无交易日历无法判保鲜, 清空重建
    if sel is not None:
        passing = [] if config.PICK_POOL_REAL_EN else (sel.get("passing") or [])
    elif config.PICK_DAILY_EN:
        held = {c for c, a in state["accounts"].items() if a["sh"] > 0}
        try:
            res = mainline.select(held=held, cool_dates=state.get("last_sell", {}),
                                  rep_date=rep_date)
            passing = res.get("passing") or []
            _lag = (res.get("skip") or {}).get("数据滞后") or 0
            if _lag:
                print(f"[量化] 候选池扫描跳过数据滞后{_lag}只(末根日K早于{rep_date}, 不参与打分/入池)")
                account.append_log(f"{rep_date} 候选池扫描跳过数据滞后{_lag}只"
                                   f"(K线未更新到当日)", dry=dry)
            if res and res.get("note"):
                print("[量化] 候选池扫描未完成:", res["note"])
                account.append_log(f"{rep_date} 候选池扫描未完成: "
                                   f"{res['note']}", dry=dry)
            elif res is not None and res.get("cand_n") == 0:
                # 盘前东财clist实时价格字段为空 -> 成分股全被过滤, 宇宙为0
                print("[量化] 候选池扫描宇宙为空(疑似盘前无实时行情), "
                      "本轮池未刷新")
                account.append_log(f"{rep_date} 候选池扫描宇宙为空"
                                   f"(疑似盘前无实时行情), 池未刷新", dry=dry)
        except Exception as e:
            print("[量化] 每日候选池扫描失败:", e)
            account.append_log(f"{rep_date} 候选池扫描失败: {e}", dry=dry)
            passing = []
    else:
        passing = []
    _pool_upsert(state, passing, rep_date)
    # 潜龙战法扫描(2026-12-21): 调仓日已由 rebalance._rebalance 入池(sel非None时跳过),
    # 非调仓日在此扫描当日宇宙+监控池并入池打标
    if sel is None:
        _ql_scan_upsert(state, rep_date, (res or {}).get("universe") or [],
                        idx_bars=idx_bars, dry=dry)
    # 每日都计算池内择优(调仓日按此实际建仓; 非调仓日供日报展示当前Top)
    invested = {x["code"] for x in (sel or {}).get("invested", [])}
    obs_best, zt_on = _pool_best(state, cal, rep_date, extra_exclude=invested)
    if config.PICK_V3_EN:
        snap = sorted(pool.values(),
                      key=lambda x: -(x["score"] if x.get("score") is not None
                                      else -1e9))[:config.PICK_POOL_TOPN]
        # 潜龙当日买点信号必须进入快照(即使分数未进TopN), 供日报/看板展示
        qls = [e for e in pool.values()
               if e.get("ql_signal") and e.get("last_date") == rep_date
               and e not in snap]
        qls.sort(key=lambda x: -(x.get("ql_score") if x.get("ql_score") is not None
                                 else -1e9))
        snap = snap + qls[:6]
    else:
        snap = sorted(pool.values(), key=lambda x: -x["mom"])[:config.PICK_POOL_TOPN]
    account.append_log(
        f"{rep_date} 候选观察池: 在池{len(pool)}只, 今日过门槛{len(passing)}只"
        f", 池内择优{[e['name'] for e in obs_best]}"
        f"({'连板行情' if zt_on else '非连板行情'})", dry=dry)
    return snap, obs_best, zt_on, res


# ================= 插件封装 =================
from core.strategy import Action, Strategy  # noqa: E402
from quant.strategies import REGISTRY  # noqa: E402


@REGISTRY.register
class Pool(Strategy):
    name, label, order = "pool", "候选观察池", 40

    def scan(self, ctx, sel):
        return _daily_pool_scan(ctx.state, ctx.rep_date, ctx.cal, ctx.dry, sel=sel,
                                idx_bars=ctx.idx_bars)

    def evaluate(self, ctx):
        return [Action("POOL_SCAN", note="每日扫描刷新候选池(入池/刷新/超龄出池/择优)")]

    def execute(self, ctx, actions):
        ctx.obs = self.scan(ctx, ctx.sel)
