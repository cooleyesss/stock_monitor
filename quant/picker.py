# -*- coding: utf-8 -*-
"""智能选股(量化账户选股池)
思路(与用户确认): 短期热门板块/题材 -> 取成分股 -> 硬过滤 + v2.1趋势门槛 -> 动量排序取TopK
  - 热点判定: 板块指数N日动量(实盘可点内时间计算); 当日涨幅榜仅用于"预筛"(实况, 回测不可复现)
  - 候选: 概念题材 + 行业板块各自取动量最高的前M个热门板块的成分股(按成交额取前N只)
  - 硬过滤: 排除ST/日K不足(近似上市未满60交易日)/低价(<3元)/流动性不足(N日均额<1亿)
  - 个股门槛: 复用v2.1趋势入场(收盘>MA20 & MA5>MA10 & 收盘>MA60 & MA20上行 & N日动量>门槛)
  - 排序: 按N日动量从高到低取TopK(默认2)
  - 冷却: 卖出后同一标的PICK_COOLDOWN个交易日内禁止再入选(用该标的自身日K定位日期, 与市场日历一致)
无未来函数: 全部指标只用截至最新一根已收盘日K; 实盘EOD扫描 -> 次日开盘成交(由engine负责)
"""
import datetime
import time
import config_quant as config
from common import quotes
from core.indicators import build_ind
from quant import estim


def _no_permission(code):
    """无交易权限板块: 科创板688/689 + 北交所(4/8开头, 920新号段)"""
    return code.startswith(tuple(config.PICK_EXCLUDE_PREFIX))


def _pass_hard(bars, name):
    """硬过滤: 返回 None=通过, 否则返回剔除原因"""
    if "ST" in (name or "").upper():
        return "ST"
    if len(bars) < config.PICK_MIN_BARS:
        return "日K不足"
    if bars[-1]["close"] < config.PICK_MIN_PRICE:
        return "低价"
    amt = sum(b["amount"] for b in bars[-20:]) / 20
    if amt < config.PICK_MIN_AMOUNT:
        return "流动性不足"
    return None


def _cooling(bars, last_sell_date, cooldown):
    """卖出后cooldown个交易日内禁再入候选(2026-12-02补定义, 与engine买回冷却同语义)
    bars: 该标的日K(取交易日序列); last_sell_date: 'YYYY-MM-DD'; 无日期/冷却<=0 -> 不冷却"""
    if not last_sell_date or not cooldown or cooldown <= 0:
        return False
    days = [b["dt"][:10] for b in bars if b["dt"][:10] > last_sell_date]
    return len(days) < cooldown


def select(held=None, cool_dates=None, lookback=None, topk=None, deadline=None,
           rep_date=None):
    """智能选股入口(唯一生产管线, 2026-11-24 固定):
    全市场行业板成分股 -> 硬过滤 + 趋势内回调门槛 -> 多因子z-score打分 -> TopK
    held: 当前持股(排除); cool_dates: {code: 上次卖出日}(冷却期排除, 特别好机会可豁免)
    lookback: 仅为调用兼容保留, 当前管线固定用120日跳段动量
    rep_date: 报告日(2026-12-22): 给出时只接受末根日K日期==rep_date的标的,
              数据滞后的K线(源故障/缓存未刷新)计入 skip['数据滞后'] 不参与打分"""
    held = set(held or ())
    cool_dates = cool_dates or {}
    topk = topk or config.PICK_TOPK
    if deadline is None:
        deadline = time.time() + config.PICK_V6_TIMEOUT
    return _select_v6(held, cool_dates, topk, deadline, rep_date=rep_date)


def _limit_pct(code):
    """涨停幅度: 创业板/科创板20%, 其余10%(北交所/无权限标的已在前面剔除)"""
    return 0.198 if code[:3] in ("300", "301", "688", "689") else 0.098


def _disp_board(p):
    """展示用板块标签: 风格板候选优先用真实行业(含风格来源括注)"""
    return p.get("board_disp") or f"{p.get('board_kind_cn', '')}·{p.get('board_name', '')}"


def brief_reason(p):
    if p.get("score") is not None:      # v6多因子: 分数+关键因子展示
        return (f"多因子{p['score']:+.2f}"
                f" | 中期动量{p.get('m120', 0) * 100:+.0f}%"
                f" | 20日{p['mom'] * 100:+.1f}%"
                f" | 乖离{p.get('bias', 0) * 100:+.1f}%"
                + (" | ⚠连板极端" if p.get("extreme") else ""))
    return (f"{_disp_board(p)}{p['board_mom'] * 100:+.1f}%"
            f" | 个股动量{p['mom'] * 100:+.1f}%"
            + (" | ⚠连板极端" if p.get("extreme") else ""))


# ---------------- v6 机构多因子模式(2026-11-18图片策略融合定版, PICK_V4_EN=True启用;
#   v6管线+vr量比因子, 三轮回测依据见config_quant.py PICK_V6_W注释) ----------------
# 与旧模式差异(全部与 bt_quant_v3.py 回测逐句同口径):
#   宇宙: 全市场行业板块(~86个)成分股按成交额前15, 替代"热门板块预筛"
#         (多因子打分自带截面择优, 无需板块动量预筛; 回测已含该差异)
#   门槛: "趋势内回调" —— 收盘>MA20/MA60 & MA20上行 & 120日跳段动量>=0
#         & BIAS20<=15% & 5日涨幅<=6% & 20日涨幅<=45% (回踩入场, 不追过热)
#   打分: 截面z-score四因子加权(中期动量/短期反转/低波动/回踩乖离), extreme沉底
#   连板行情优先逻辑停用(回测未含); 入选即买(engine挂次日开盘BUY单)

def _v6_factors(bars):
    """v6因子快照(与bt_quant_v3.snap同口径, 无未来函数)
    返回 (ok, why, f): ok=过门槛; why=未过原因(计入skip); f=因子dict"""
    if len(bars) < 131:                     # m120需closes[j-130]
        return False, "日K不足", None
    ind = build_ind(bars)
    j = len(bars) - 1
    closes = ind["close"]
    ma20, ma60 = ind["ma20"][j], ind["ma60"][j]
    if not ma20 or ma60 is None:
        return False, "门槛未达", None
    cl = closes[j]
    ma20up = ind["ma20"][j - 5] is not None and ma20 > ind["ma20"][j - 5]
    skip_n = config.PICK_V6_MOM_SKIP
    m120 = closes[j - skip_n] / closes[j - skip_n - config.PICK_V6_MOM_SPAN] - 1
    mom20 = cl / closes[j - 20] - 1
    r5 = cl / closes[j - 5] - 1
    bias = cl / ma20 - 1
    rs = [closes[k] / closes[k - 1] - 1 for k in range(j - 19, j + 1)]
    m = sum(rs) / 20
    vol20 = (sum((x - m) ** 2 for x in rs) / 20) ** 0.5
    # vr量比(2026-11-18采纳, 与bt_quant_v3.snap同口径): 近5日均量/20日均量
    v20 = sum(b["vol"] for b in bars[j - 19:j + 1])
    vr = ((sum(b["vol"] for b in bars[j - 4:j + 1]) / 5.0) / (v20 / 20.0)
          if v20 > 0 else 1.0)
    if not (cl > ma20 and cl > ma60 and ma20up
            and m120 >= config.PICK_V6_MOM_MIN
            and bias <= config.PICK_V6_BIAS_MAX
            and r5 <= config.PICK_V6_R5_MAX
            and mom20 <= config.PICK_V6_R20_MAX):
        return False, "门槛未达", None
    return True, "", {"m120": m120, "mom20": mom20, "r5": r5,
                      "bias": bias, "vol20": vol20, "vr": vr}


def _zscore_v6_core(cands, extra=()):
    """截面z-score(总体标准差, 与bt_quant_v3._zscore同口径) + 加权合成多因子分
    extra: 同门槛但被冷却剔除的候选(2026-11-10好机会豁免冷却期需要可比分数):
    z参数(mu/sd)只由cands(可投候选)决定, 保持与回测口径完全一致;
    extra仅套用同一组参数补算分数, 不影响cands的打分与排序"""
    w = config.PICK_V6_W

    def _z(key, sign):
        xs = [sign * c[key] for c in cands]
        mu = sum(xs) / len(xs)
        sd = (sum((x - mu) ** 2 for x in xs) / len(xs)) ** 0.5
        for c in list(cands) + list(extra):        # extra共用同一截面参数
            c["z_" + key] = (sign * c[key] - mu) / sd if sd > 0 else 0.0

    _z("m120", 1.0)          # 中期跳段动量: 高者加分
    _z("mom20", -1.0)        # 短期反转: 近20日涨幅低者加分
    _z("vol20", -1.0)        # 低波动加分
    _z("bias", -1.0)         # 距MA20越近越好(回调入场)
    _z("vr", 1.0)            # 量比: 近5日均量/20日均量, 适度放量加分(2026-11-18采纳)
    for c in list(cands) + list(extra):
        c["score"] = (w["mom"] * c["z_m120"] + w["rev"] * c["z_mom20"]
                      + w["vol"] * c["z_vol20"] + w["pull"] * c["z_bias"]
                      + w.get("vr", 0.0) * c["z_vr"])


def _zscore_v6(cands, extra=()):
    """v6打分(2026-11-19 brank采纳): 继承v6内核(_zscore_v6_core原样调用不动) +
    行业分位brank第六因子; PICK_V6_SCORE_W六因子加权; brank缺失记z=0中性(回测同口径)
    半年窗口回测: 基线+20.7% -> +27.0%(brank0.5), 全档0.25~1.0均稳健跑赢且MDD改善"""
    _zscore_v6_core(cands, extra)               # 归档v6内核: 五因子z+score(随后覆盖)
    w = config.PICK_V6_SCORE_W
    xs = [c["brank"] for c in cands if c.get("brank") is not None]
    mu = sum(xs) / len(xs) if xs else 0.0
    sd = (sum((x - mu) ** 2 for x in xs) / len(xs)) ** 0.5 if xs else 0.0
    for c in list(cands) + list(extra):        # extra共用同一截面参数
        v = c.get("brank")
        c["z_brank"] = (v - mu) / sd if v is not None and sd > 0 else 0.0
        c["score"] = (w["mom"] * c["z_m120"] + w["rev"] * c["z_mom20"]
                      + w["vol"] * c["z_vol20"] + w["pull"] * c["z_bias"]
                      + w["vr"] * c["z_vr"] + w["brank"] * c["z_brank"])


def _v6_extreme(code, bars, mom20, r5):
    """v3极端标记(与bt_quant_v3.snap逐句同口径): 近10日涨停>=3 或
    20日涨幅>=100% 或 5日涨幅>=30% (独立于PICK_EXTREME_EN, v3始终计算)"""
    lp = _limit_pct(code)
    w = bars[-10:]
    lu = sum(1 for i in range(1, len(w))
             if w[i]["close"] / w[i - 1]["close"] - 1 >= lp)
    return (lu >= config.PICK_EXTREME_LU_CNT or mom20 >= config.PICK_EXTREME_MOM
            or r5 >= config.PICK_EXTREME_R5)


def _v6_reason(p, rank, n):
    """v3入选理由(2026-11-05用户需求"看不懂为什么选他"): 不重复因子数值
    (日报因子表已有), 只解释入选逻辑: 门槛事实+两大截面亮点+综合分排名"""
    if p.get("score") is None:
        why = "持仓/冷却中, 未参与本轮截面打分(仅候选观察)"
    else:
        names = {"z_m120": "中期动量强", "z_mom20": "短期回调充分",
                 "z_vol20": "波动低", "z_bias": "贴近MA20回踩位",
                 "z_vr": "量比放大", "z_brank": "行业居前"}
        hl = sorted(((v, names[k]) for k, v in p.items() if k in names),
                    key=lambda kv: -kv[0])
        tops = "/".join(k for _, k in hl[:2])
        why = (f"过趋势内回调门槛, 截面亮点: {tops}"
               f" → 综合分{p['score']:+.2f} 第{rank}/{n}")
    if p.get("extreme"):
        why = "⚠极端(近10日≥3涨停/暴涨)排序沉底·" + why
    return why


def _select_v6(held, cool_dates, topk, deadline, rep_date=None):
    """v3多因子选股主流程: 全市场行业板 -> 硬过滤 + 门槛 -> z-score打分 -> TopK
    返回结构与旧模式兼容(passing/picks/skip), 增v3/board_n字段"""
    skip = {config.PICK_EXCLUDE_NAME: 0, "ST": 0, "日K不足": 0, "低价": 0,
            "流动性不足": 0, "行情失败": 0, "门槛未达": 0, "冷却中": 0,
            "数据滞后": 0}
    res = {"v3": True, "boards": [], "board_n": 0, "cand_n": 0, "passing": [],
           "picks": [], "skip": skip, "lookback": config.PICK_V6_MOM_SPAN}
    boards = None
    cands = []
    # 扫描宇宙(行业板->成分股)已拆为独立插件 quant/strategies/universe.py(逐字迁出, 逻辑未改)
    from quant.strategies import universe
    u = universe.scan_boards(skip, deadline)
    if u["boards"] is None:
        res["note"] = u["note"]
        return res
    boards, cands = u["boards"], u["cands"]
    res["board_n"] = len(boards)
    res["cand_n"] = len(cands)
    # 当日扫描宇宙(2026-12-21): 附带code/name/板块信息, 供潜龙战法复用当日已拉取缓存,
    # 不改变选股逻辑/门槛/打分
    res["universe"] = [{"code": c["code"], "name": c.get("name") or c["code"],
                        "board_bk": c.get("board_bk", ""),
                        "board_name": c.get("board_name", ""),
                        "board_kind": c.get("board_kind", "industry"),
                        "board_kind_cn": c.get("board_kind_cn", "行业"),
                        "board_disp": c.get("board_disp", ""),
                        "board_mom": c.get("board_mom", 0.0)} for c in cands]

    v5s = config.PICK_V6_INFO_EN and config.PICK_V6_SCORE_EN   # v6打分(brank)开关
    bm_acc = {}                             # v5: 板块->mom20列表(硬过滤后全口径, 同bt)
    passing = []
    for c in cands:
        if time.time() > deadline:
            print("[选股] 个股扫描超时, 提前结束")
            break
        try:
            bars = quotes.fetch_kline_bars_cached(
                c["code"], klt=101, lmt=config.PICK_V6_MOM_SPAN
                + config.PICK_V6_MOM_SKIP + 20)
        except Exception:
            skip["行情失败"] += 1
            continue
        # 2026-12-22: 数据日期守卫 —— K线末根日期非报告日(源故障返回旧数据)则不参与选股/入池
        if rep_date and (not bars or str(bars[-1].get("dt") or "")[:10] != rep_date):
            skip["数据滞后"] += 1
            continue
        why = _pass_hard(bars, c["name"])
        if why:
            skip[why] += 1
            continue
        if v5s and len(bars) >= 21 and bars[-21]["close"] > 0:
            bm_acc.setdefault(c["board_bk"], []).append(
                bars[-1]["close"] / bars[-21]["close"] - 1)
        ok, why2, f = _v6_factors(bars)
        if not ok:
            skip[why2] += 1
            continue
        p = {**c, **f, "mom": f["mom20"], "close": bars[-1]["close"], "bars": bars}
        p["extreme"] = _v6_extreme(p["code"], bars, p["mom"], f["r5"])
        if config.PICK_V6_INFO_EN:                 # v6估算层价位快照(信息层, 不参与打分)
            p.update(estim.snapshot(bars))
        passing.append(p)
    if v5s and bm_acc:
        # brank行业分位(与bt_quant_v3同口径): 板块mom20均值(成员>=3)在全市场
        # 有效板块中的分位; 板块无效/成员不足记None -> z=0中性
        bmean = {b: sum(v) / len(v) for b, v in bm_acc.items()
                 if len(v) >= config.PICK_V6_BRANK_MIN_MEMBERS}
        bmv = sorted(bmean.values())
        for p in passing:
            bm = bmean.get(p["board_bk"])
            p["brank"] = (sum(1 for v in bmv if v < bm) / (len(bmv) - 1)
                          if bm is not None and len(bmv) > 1 else None)
    # 打分口径与回测一致: 先剔除持仓/冷却, 再对剩余候选做截面z-score
    # (2026-11-10好机会豁免: 冷却候选收集为extra, 套用elig同一截面参数补算分数,
    #  供engine判定"特别好机会"能否豁免冷却期; picks仍只出自elig, 回测口径不变)
    elig, cooled = [], []
    for p in passing:
        if p["code"] in held:
            continue
        if _cooling(p["bars"], cool_dates.get(p["code"]), config.PICK_COOLDOWN):
            skip["冷却中"] += 1
            cooled.append(p)
            continue
        elig.append(p)
    if elig:
        if v5s:
            _zscore_v6(elig, cooled)     # v6六因子(继承v6内核+brank)
        else:
            _zscore_v6_core(elig, cooled)     # 归档v6五因子(零改动)
        elig.sort(key=lambda x: (x["extreme"], -x["score"]))
    passing.sort(key=lambda x: (x.get("extreme", False),
                                -(x["score"] if x.get("score") is not None else -1e9)))
    for i, p in enumerate(passing, 1):
        p["reason"] = _v6_reason(p, i, len(passing))
    # 极端标的不优先(回测同款): 非极端优先取TopK, 全为极端时才轮到极端
    picks = ([p for p in elig if not p["extreme"]][:topk] or elig[:topk])
    res["passing"] = passing
    res["picks"] = picks
    return res
