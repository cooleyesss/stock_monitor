# -*- coding: utf-8 -*-
"""东财个股->所属细分概念映射(自建, 绕开被封的 clist 板块接口)

数据源: push2 slist spt=3 (个股所属板块反向接口, 每只0.04~0.13秒, 与clist不同路径)
思路(2026-12-25用户提出): 板块归属变动极少 -> 全量构建一次落盘, 之后只刷新变动的票
存储: data/cache/succ/concept_map.json  {code: [概念名]}, 与旧 concepts.json 同结构
过滤: 剔除行业(本地f100行业名单) / 地域(以"板块"结尾) / 指数与宽泛标签 / 配置宽泛词
"""
import json
import os
import time

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(_ROOT, "data", "cache", "succ", "concept_map.json")
_LEGACY = os.path.join(_ROOT, "data", "cache", "succ", "concepts.json")
_IND_CACHE = os.path.join(_ROOT, "data", "cache", "industry_cache.json")

_HDR = {"User-Agent": "Mozilla/5.0", "Referer": "http://quote.eastmoney.com/"}
_URL = ("http://push2.eastmoney.com/api/qt/slist/get?spt=3&fltt=1&invt=2"
        "&fields=f12,f14&secid=%s&pn=1&pz=80&po=1&np=1")

# 指数/宽泛类标签(名称含任一即剔除)
INDEX_KW = ("HS300", "上证50", "上证180", "深证100", "创业板综", "创业成份", "央视50",
            "标准普尔", "富时", "MSCI", "深股通", "沪股通", "融资融券", "机构重仓",
            "证金持股", "中央汇金", "QFII", "社保", "基金重仓", "转债标的", "AB股",
            "AH股", "GDR", "预盈预增", "预亏预减", "破净股", "低价股", "高股息",
            "股权转让", "股权激励", "回购", "增持", "减持", "定增", "并购重组",
            "国企改革", "央国企", "注册制", "转债", "ST", "壳资源", "分拆上市")


def _secid(code):
    return ("1." if code[0] in "56" else "0.") + code


def _industry_names():
    """本地 f100 行业名单(用于剔除行业板块)"""
    try:
        d = json.load(open(_IND_CACHE, encoding="utf-8"))
        return {str(v) for v in d.values() if v}
    except Exception:
        return set()


def fetch_boards(code, timeout=8):
    """单只股票的所属板块 {bk: 名称}"""
    r = requests.get(_URL % _secid(code), timeout=timeout, headers=_HDR).json()
    diff = (r.get("data") or {}).get("diff") or []
    return {str(x.get("f12")): str(x.get("f14") or "") for x in diff if x.get("f12")}


def _known_concepts():
    """东财概念板块清单(取自 concepts.json 的全部概念名, 概念清单变动极少)
    slist 只负责刷新"谁属于哪个概念"(成员会变), 清单本身用东财官方口径"""
    ks = set()
    for tags in load_legacy().values():
        for t in (tags or []):
            ks.add(t)
    return ks


def _pick_concepts(boards, inds, broad_kw, known=None):
    out = []
    for name in boards.values():
        if not name or name in inds:
            continue
        if name.endswith("板块"):                    # 地域板块
            continue
        if any(k in name for k in INDEX_KW):
            continue
        if any(k in name for k in broad_kw):
            continue
        if known and name not in known:              # 只认东财概念清单内的标签
            continue
        out.append(name)
    return sorted(set(out))


def load():
    """读取已构建映射 {code: [概念]}; 不存在返回 {}"""
    try:
        return json.load(open(PATH, encoding="utf-8"))
    except Exception:
        return {}


def load_legacy():
    try:
        return json.load(open(_LEGACY, encoding="utf-8"))
    except Exception:
        return {}


def build(codes, force=False, deadline=None, log=print, save_every=200):
    """批量构建/更新: 只对缺失(或 force)的股票调接口, 已有结果直接复用
    返回 (映射, 变动明细)"""
    cur = {} if force else load()
    inds = _industry_names()
    known = _known_concepts()
    try:
        import config_quant as _c
        broad_kw = tuple(getattr(_c, "CONCEPT_BROAD_KW", ()))
    except Exception:
        broad_kw = ()
    todo = [c for c in codes if force or c not in cur]
    changed = {}
    done = 0
    for code in todo:
        if deadline and time.time() > deadline:
            log("[概念映射] 到达时间上限, 已处理%d/%d" % (done, len(todo)))
            break
        try:
            b = fetch_boards(code)
        except Exception:
            continue
        new = _pick_concepts(b, inds, broad_kw, known)
        if not new:
            continue
        old = cur.get(code)
        if old != new:
            changed[code] = {"old": old, "new": new}
        cur[code] = new
        done += 1
        if done % 50 == 0:
            log("[概念映射] 进度 %d/%d" % (done, len(todo)))
        if save_every and done % save_every == 0:
            _save(cur)
        time.sleep(0.05)                 # 温和限速
    _save(cur)
    log("[概念映射] 完成: 覆盖%d只, 变动%d只" % (len(cur), len(changed)))
    return cur, changed


def _save(m):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(m, fh, ensure_ascii=False)
    os.replace(tmp, PATH)


def refresh(codes, log=print):
    """增量刷新指定股票(持仓/候选/新进榜), 返回变动明细"""
    return build(codes, force=True, log=log)[1]


if __name__ == "__main__":
    # 用法: python -m common.concept_map            补缺构建(只拉缺失的股票)
    #       python -m common.concept_map --rebuild  全量刷新(概念归属变动周检)
    import sys
    _codes = list(load_legacy())
    _m, _ch = build(_codes, force="--rebuild" in sys.argv)
    print("覆盖%d只, 变动%d只" % (len(_m), len(_ch)))
    for _c, _d in list(_ch.items())[:10]:
        print("  ", _c, (set(_d["new"]) - set(_d["old"] or [])),
              (set(_d["old"] or []) - set(_d["new"])))
