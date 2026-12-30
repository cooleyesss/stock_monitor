# -*- coding: utf-8 -*-
"""扫描宇宙(逐字迁自quant/picker._select_v6前半, 2026-12-02): 全市场行业板 -> 成分股候选
取数降级链在 common/quotes.fetch_board_list / fetch_board_members 内:
东财行业板(按涨幅榜取95个, 每板成交额前15只) -> 失败/为空时ifind兜底(成交额前300按同花顺行业分组)
本插件只负责"扫哪些票", 不做任何过滤打分(那是pick插件的事)"""
import json
import os
import time

import config_quant as config
from common import quotes
from core.strategy import Action, Strategy
from quant import picker
from quant.strategies import REGISTRY

_no_permission = picker._no_permission

N_BOARDS, PER_BOARD = 95, 15        # 行业板个数 / 每板成分股数(与原_select_v6写死值一致)


def scan_boards(skip, deadline):
    """选股宇宙入口: 按 config.UNIV_MODE 分派 concept(细分概念)/industry(行业板)
    skip=剔除计数dict(原地累加)
    返回 {"boards": 板块list或None, "cands": 候选list, "note": 失败说明或None}"""
    if getattr(config, "UNIV_MODE", "industry") == "concept":
        return scan_concepts(skip, deadline)
    boards = None
    for _retry in range(3):                     # 板块列表间歇性失败/空返回, 重试3次
        try:
            bs = quotes.fetch_board_list("industry", n=N_BOARDS)
            if bs:
                boards = bs
                break
            err = "行业板块列表为空"
        except Exception as e:
            err = str(e)
        if _retry == 2:
            return {"boards": None, "cands": [], "note": f"行业板块列表获取失败: {err}"}
        time.sleep(2)
    cands, seen = [], set()
    for b in boards:
        if time.time() > deadline:
            print("[选股] 行业板成分扫描超时, 提前结束")
            break
        try:
            members = quotes.fetch_board_members(b["bk"], n=PER_BOARD)
        except Exception as e:
            print(f"[选股] 成分股获取失败 {b['bk']} {b['name']}: {e}")
            continue
        for mb in members:
            if mb["code"] in seen:
                continue
            seen.add(mb["code"])
            if _no_permission(mb["code"]):
                skip[config.PICK_EXCLUDE_NAME] += 1
                continue
            cands.append({**mb, "board_bk": b["bk"], "board_name": b["name"],
                          "board_kind": "industry", "board_kind_cn": "行业",
                          "board_mom": 0.0})   # v6无板块动量概念(兼容展示字段)
    return {"boards": boards, "cands": cands, "note": None}


def scan_concepts(skip, deadline):
    """细分概念宇宙(UNIV_MODE=concept): 东财概念板块(剔除宽泛概念) ->
    每概念按成交额取候选 -> 交叉概念股按"近5日跟随强度"
    (个股收益与概念成分均值收益相关性最高)唯一归属 -> 每概念保留归属自己的前N只
    返回结构同 scan_boards(board_kind='concept')"""
    boards = None
    nb = int(getattr(config, "CONCEPT_N_MAX", 400))
    for _retry in range(3):
        try:
            bs = quotes.fetch_board_list("concept", n=nb)
            if bs:
                boards = bs
                break
            err = "概念板块列表为空"
        except Exception as e:
            err = str(e)
        if _retry == 2:
            print(f"[选股] 东财概念板块获取失败({err}), 改用本地概念映射兜底")
            return _scan_concepts_local(skip, deadline)
        time.sleep(2)
    kw = tuple(getattr(config, "CONCEPT_BROAD_KW", ()))
    boards = [b for b in boards if not any(k in (b.get("name") or "") for k in kw)]
    per = int(getattr(config, "CONCEPT_PER_BOARD", 15))
    cm = {}                                    # ① 每概念成分(多取3倍, 归属后再截前per)
    for b in boards:
        if time.time() > deadline:
            print("[选股] 概念成分扫描超时, 提前结束")
            break
        try:
            ms = quotes.fetch_board_members(b["bk"], n=max(per * 3, 30))
        except Exception as e:
            print(f"[选股] 概念成分获取失败 {b['bk']} {b['name']}: {e}")
            continue
        if ms:
            cm[b["name"]] = ms
    if not cm:
        return {"boards": boards, "cands": [], "note": "概念成分全为空"}
    rn = 5                                     # ② 近5日收益 -> 概念成分均值序列
    rets = {}
    for ms in cm.values():
        for m in ms:
            code = m["code"]
            if code in rets:
                continue
            try:
                bars = quotes.fetch_kline_bars_cached(code, klt=101, lmt=rn + 3)
                cl = [float(x["close"]) for x in bars if x.get("close")]
            except Exception:
                cl = []
            if len(cl) < rn + 1:
                rets[code] = None
                continue
            rets[code] = [cl[i] / cl[i - 1] - 1 for i in range(len(cl) - rn, len(cl))]
    cmean = {}
    for cname, ms in cm.items():
        seqs = [rets.get(m["code"]) for m in ms]
        seqs = [s for s in seqs if s]
        if len(seqs) < 3:
            continue
        cmean[cname] = [sum(s[i] for s in seqs) / len(seqs) for i in range(rn)]
    code2c = {}                                # ③ 交叉股归属(相关性最高)
    for cname, ms in cm.items():
        for m in ms:
            code2c.setdefault(m["code"], [])
            if cname not in code2c[m["code"]]:
                code2c[m["code"]].append(cname)
    own = {}
    for code, cl in code2c.items():
        r = rets.get(code)
        if not r:
            own[code] = cl[0]
            continue
        mu = sum(r) / rn
        sd = (sum((x - mu) ** 2 for x in r)) ** 0.5 or 1e-9
        best, bc = -9.0, cl[0]
        for cname in cl:
            m2 = cmean.get(cname)
            if not m2:
                continue
            m2u = sum(m2) / rn
            m2sd = (sum((x - m2u) ** 2 for x in m2)) ** 0.5 or 1e-9
            cov = sum((r[i] - mu) * (m2[i] - m2u) for i in range(rn)) / rn
            cor = cov / (sd * m2sd)
            if cor > best:
                best, bc = cor, cname
        own[code] = bc
    cands, seen = [], set()                    # ④ 每概念保留归属自己的前per只
    for cname, ms in cm.items():
        mine = [m for m in ms if own.get(m["code"]) == cname][:per]
        for mb in mine:
            code = mb["code"]
            if code in seen:
                continue
            seen.add(code)
            if _no_permission(code):
                skip[config.PICK_EXCLUDE_NAME] += 1
                continue
            cands.append({**mb, "board_bk": "CPT:" + cname, "board_name": cname,
                          "board_kind": "concept", "board_kind_cn": "概念",
                          "board_mom": 0.0})
    return {"boards": boards, "cands": cands, "note": None}


def _scan_concepts_local(skip, deadline):
    """概念宇宙兜底: 本地 concepts.json(东财概念标签快照) -> 每概念20日均额排序 ->
    交叉股近5日跟随强度唯一归属 -> 每概念前N只
    与在线路径同结构, 仅数据源不同(在线=东财概念板块接口)"""
    from common import concept_map as _cmap
    raw = _cmap.load() or _cmap.load_legacy()
    if not raw:
        return {"boards": None, "cands": [],
                "note": "概念映射缺失(concept_map.json / concepts.json 均无)"}
    kw = tuple(getattr(config, "CONCEPT_BROAD_KW", ()))
    per = int(getattr(config, "CONCEPT_PER_BOARD", 15))
    members = {}
    for code, tags in raw.items():
        if _no_permission(code):
            skip[config.PICK_EXCLUDE_NAME] = skip.get(config.PICK_EXCLUDE_NAME, 0) + 1
            continue
        for t in (tags or []):
            if any(k in t for k in kw):
                continue
            members.setdefault(t, []).append(code)
    members = {t: v[:max(per * 2, 20)] for t, v in members.items() if len(v) >= 3}
    lim = int(getattr(config, "CONCEPT_LOCAL_MAX_CONCEPTS", 0) or 0)
    if lim:
        members = dict(list(members.items())[:lim])
    if not members:
        return {"boards": None, "cands": [], "note": "概念兜底: 无有效概念"}
    rn = 5
    amt, rets = {}, {}
    need = sorted({c for v in members.values() for c in v})
    for code in need:
        if time.time() > deadline:
            print("[选股] 概念兜底日K扫描超时, 用已取部分继续")
            break
        try:
            bars = quotes.fetch_kline_bars_cached(code, klt=101, lmt=rn + 21)
        except Exception:
            bars = []
        if not bars:
            amt[code], rets[code] = 0.0, None
            continue
        a = 0.0
        for b in bars[-20:]:
            av = b.get("amount")
            if not av:
                try:
                    vv = float(b.get("volume") or b.get("vol") or 0)
                    av = vv * float(b.get("close") or 0) * 100
                except Exception:
                    av = 0
            a += float(av or 0)
        amt[code] = a / max(1, len(bars[-20:]))
        cl = [float(b["close"]) for b in bars if b.get("close")]
        rets[code] = ([cl[i] / cl[i - 1] - 1 for i in range(len(cl) - rn, len(cl))]
                      if len(cl) >= rn + 1 else None)
    cmean = {}
    for cname, cs in members.items():
        seqs = [rets.get(c) for c in cs]
        seqs = [s for s in seqs if s]
        if len(seqs) < 3:
            continue
        cmean[cname] = [sum(s[i] for s in seqs) / len(seqs) for i in range(rn)]
    code2c = {}
    for cname, cs in members.items():
        for c in cs:
            code2c.setdefault(c, [])
            if cname not in code2c[c]:
                code2c[c].append(cname)
    own = {}
    for code, cl in code2c.items():
        r = rets.get(code)
        if not r:
            own[code] = cl[0]
            continue
        mu = sum(r) / rn
        sd = (sum((x - mu) ** 2 for x in r)) ** 0.5 or 1e-9
        best, bc = -9.0, cl[0]
        for cname in cl:
            m2 = cmean.get(cname)
            if not m2:
                continue
            m2u = sum(m2) / rn
            m2sd = (sum((x - m2u) ** 2 for x in m2)) ** 0.5 or 1e-9
            cov = sum((r[i] - mu) * (m2[i] - m2u) for i in range(rn)) / rn
            cor = cov / (sd * m2sd)
            if cor > best:
                best, bc = cor, cname
        own[code] = bc
    cands, seen, boards = [], set(), []
    for cname, cs in members.items():
        boards.append({"bk": "LOCAL:" + cname, "name": cname, "pct": 0.0,
                       "amount": sum(amt.get(c, 0.0) for c in cs)})
        pool = sorted((c for c in cs if own.get(c) == cname),
                      key=lambda c: -amt.get(c, 0.0))[:per]
        for code in pool:
            if code in seen:
                continue
            seen.add(code)
            cands.append({"code": code, "name": "", "price": 0.0, "pct": 0.0,
                          "amount": amt.get(code, 0.0), "turnover": None, "pe": None,
                          "pb": None, "list_date": None,
                          "board_bk": "LOCAL:" + cname, "board_name": cname,
                          "board_kind": "concept", "board_kind_cn": "概念",
                          "board_mom": 0.0})
    print(f"[选股] 概念兜底: {len(members)}个概念, 候选{len(cands)}只")
    return {"boards": boards, "cands": cands, "note": None}


@REGISTRY.register
class Universe(Strategy):
    name, label, order = "universe", "扫描宇宙(板块->成分股)", 15

    def evaluate(self, ctx):
        """只扫描不落账: 报告当前可得多少行业板/多少只候选"""
        u = scan_boards({config.PICK_EXCLUDE_NAME: 0},
                        time.time() + config.PICK_V6_TIMEOUT)
        if u["boards"] is None:
            return [Action("UNIVERSE", note=u["note"], ok=False)]
        bks = {}
        for c in u["cands"]:
            bks[c["board_bk"]] = bks.get(c["board_bk"], 0) + 1
        kind_cn = "概念" if getattr(config, "UNIV_MODE", "industry") == "concept" else "行业"
        return [Action("UNIVERSE", ok=True,
                       note=f"{len(u['boards'])}个{kind_cn}板, 去重候选{len(u['cands'])}只; "
                            f"来源: {sorted(bks)[0].split(':')[0] if bks else '-'}")]

    def execute(self, ctx, actions):
        pass        # 扫描结果由pick插件在建仓/入池时实时获取
