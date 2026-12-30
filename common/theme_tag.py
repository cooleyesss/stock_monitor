# -*- coding: utf-8 -*-
"""涨停题材标签(公共层, 2026-12-24)
=====================================================================
补齐主线脉络的"题材口径": 行业口径(东财 hybk)按主营业务**唯一**归类, 会把同一条产业链切成多个行业
(2026-12-24 实例: 机器人产业链被拆成 通用设备11家 + 汽车零部11家, 行业口径只报"通用设备",
用户看盘看到的是"人形机器人整体大涨"), 故这里按**涨停原因标签**再统计一次, 与行业口径并列展示。

  题材口径 = 当日涨停池每只股的"涨停原因"(同花顺)按标签家数聚合, 取前 THEME_TAG_TOPN 个
  产业链族 = 标签命中 THEME_TAG_FAMILY 关键词的涨停股合集(可跨行业), 用于标注"跨行业聚集"
  噪声过滤 = THEME_TAG_DROP 里的公司事件/财务/统计类标签(三季报增长/股份回购/撤销风险警示等)剔除

数据源: 同花顺涨停池 dataapi(带 reason_type 涨停原因 + high_days 首板/连板), 单次请求覆盖全部涨停股;
  接口失败/为空则不产出(调用方按缺失降级), 绝不抛错影响行业口径。
缓存: 本地数据仓 data/cache/store/theme_tag/<YYYY-MM-DD>.json
  - 盘中: 距上次落盘超过 THEME_TAG_TTL 秒才回源
  - 历史日: 本地命中即用; 未命中的近 BACKFILL_DAYS 天允许回源一次(补历史), 更早回源无意义(接口不保留)
口径约束: 只做展示命名, 不参与选股/自动决策, 不写 quant/ttrade 状态。
自检: python -m common.theme_tag [--days 5]
"""
import argparse
import collections
import datetime
import time

import requests

import config_common as config
from common import market_store

DATASET = "theme_tag"
BACKFILL_DAYS = 30              # 历史日允许回源补数据的最大回溯(自然日)
_URL = "http://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
_REFERER = "http://data.10jqka.com.cn/datacenterph/limitup/limtupInfo.html"
_FIELDS = ("199112,10,9001,330323,330324,330325,9002,330329,133971,133970,"
           "1968584,3475914,9003,9004")
_SESS = []


def _session():
    """同花顺接口需带 referer 预热拿 cookie, 进程内复用"""
    if not _SESS:
        s = requests.Session()
        s.headers.update({
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
            "Referer": _REFERER,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        })
        try:
            s.get(_REFERER, timeout=10)
        except Exception:
            pass
        _SESS.append(s)
    return _SESS[0]


def _fetch(day):
    """回源拉当日涨停池题材明细; 失败返回 None"""
    d = str(day).replace("-", "")[:8]
    try:
        r = _session().get(_URL, params={
            "page": 1, "limit": 200, "field": _FIELDS, "filter": "HS,GEM2STAR",
            "order_field": "330324", "order_type": "0", "date": d}, timeout=15)
        j = r.json()
    except Exception as e:
        print(f"[题材标签] {d} 拉取失败: {str(e)[:80]}")
        return None
    info = ((j.get("data") or {}).get("info")) or []
    if not info:
        msg = j.get("status_msg") or "空数据"
        print(f"[题材标签] {d} 无数据({msg})")
        return None
    rows = []
    for x in info:
        code = x.get("code")
        if not code:
            continue
        rows.append({
            "code": str(code), "name": x.get("name"),
            "tags": [t.strip() for t in (x.get("reason_type") or "").split("+") if t.strip()],
            "lb": x.get("high_days") or "",
            "first": str(x.get("high_days") or "").startswith("首板"),
        })
    return rows or None


def fetch_pool(day):
    """当日涨停池题材明细(本地数据仓优先); 无数据返回 None"""
    d = str(day)[:10]
    today = datetime.date.today().isoformat()
    local = (market_store.load(DATASET, d).get("rows")) or None
    if local and (d != today or market_store.fresh(DATASET, d, ttl=config.THEME_TAG_TTL)):
        return local
    if not local:                              # 本地缺失: 仅近 BACKFILL_DAYS 天回源补一次
        try:
            age = (datetime.date.today() - datetime.date.fromisoformat(d)).days
        except ValueError:
            return None
        if age < 0 or age > BACKFILL_DAYS:
            return None
    rows = _fetch(d)
    if rows:
        market_store.save(DATASET, {
            "rows": rows,
            "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, d)
        return rows
    return local


def _noise(tag):
    return any(k in tag for k in config.THEME_TAG_DROP)


def aggregate(rows, topn=None):
    """标签计数 -> [{tag,n,first}]; 剔除噪声标签与不足THEME_TAG_MIN_N家的个别事件, 按 家数→首板数→名称 降序"""
    if not rows:
        return None
    cnt, first = collections.Counter(), collections.Counter()
    for r in rows:
        for t in r.get("tags") or []:
            if not t or _noise(t):
                continue
            cnt[t] += 1
            if r.get("first"):
                first[t] += 1
    out = [{"tag": t, "n": n, "first": first.get(t, 0)}
           for t, n in cnt.items() if n >= config.THEME_TAG_MIN_N]
    out.sort(key=lambda x: (-x["n"], -x["first"], x["tag"]))
    return out[:(topn or config.THEME_TAG_TOPN)] or None


def families(rows):
    """产业链族聚合 -> [{name,n,first,sectors:{行业:家数}}]; rows 需含 sector(东财hybk, 可缺)"""
    fam = config.THEME_TAG_FAMILY or {}
    if not rows or not fam:
        return None
    out = []
    for name, kws in fam.items():
        hit = [r for r in rows
               if any(any(k in t for k in kws) for t in (r.get("tags") or []))]
        if not hit:
            continue
        sec = collections.Counter((r.get("sector") or "-") for r in hit if r.get("sector"))
        out.append({"name": name, "n": len(hit),
                    "first": sum(1 for r in hit if r.get("first")),
                    "sectors": dict(sec.most_common())})
    out.sort(key=lambda x: -x["n"])
    return out or None


def day_tags(day, sector_by_code=None):
    """当日题材口径: {"tags":[{tag,n,first,pct,bk}], "families":[...], "boards":[{name,pct,amount}]}
    sector_by_code: {代码: 东财行业}(来自涨停池, 用于统计族内跨行业分布); 不可用返回 None
    pct/boards 为关联概念板块涨幅(东财, 取不到为 None / 空)"""
    if not getattr(config, "THEME_TAG_EN", True):
        return None
    rows = fetch_pool(day)
    if not rows:
        return None
    if sector_by_code:
        for r in rows:
            r["sector"] = sector_by_code.get(str(r.get("code")))
    tags, fams = aggregate(rows), families(rows)
    if not tags and not fams:
        return None
    res = {"tags": tags or [], "families": fams or [], "n": len(rows)}
    if getattr(config, "THEME_TAG_BOARD_EN", True):   # 补题材板块涨幅(取不到则 pct 为 None)
        try:
            blocks = block_top(day)
            if blocks:
                for t in res["tags"]:
                    b = _match_block(blocks, t["tag"])
                    if b:
                        t["pct"] = b.get("change")
                        t["board"] = b.get("name")
                fam = top_family(res)
                # 仅当最强族足够聚集(≥5家且占当日涨停≥25%)才展示其相关板块, 否则会挂出与当日题材无关的板块
                if fam and fam["n"] >= 5 and fam["n"] >= 0.25 * (res["n"] or 1):
                    seen = {t.get("board") for t in res["tags"]}
                    res["boards"] = family_blocks(blocks, fam["name"], skip=seen)
        except Exception as e:
            print(f"[题材标签] 板块涨幅补齐失败: {str(e)[:70]}")
    return res


def top_family(res):
    """最大产业链族(供卡片一句话展示): {"name","n","first","sectors"} 或 None"""
    fams = (res or {}).get("families") or []
    return fams[0] if fams else None


def fam_sectors(fam, min_n=2):
    """族内主力行业: [(行业, 家数)](家数降序, 只保留≥min_n家的行业)"""
    items = [(k, v) for k, v in ((fam or {}).get("sectors") or {}).items()
             if v >= min_n and k and k != "-"]
    return sorted(items, key=lambda kv: -kv[1])


# ================= 关联题材板块涨幅(同花顺涨停板块榜, 2026-12-24) =================
# 与涨停原因同源: 单次请求即给出 板块名 + 板块涨幅 + 板块涨停家数 + 连板数,
# 免去"东财概念目录 + 批量报价"两段式(该链路在本机 IP 侧长期不稳定)
_BLOCK_URL = "http://data.10jqka.com.cn/dataapi/limit_up/block_top"
_BLOCK_DS = "theme_block"


def block_top(day):
    """题材板块榜(同花顺, 按涨停家数降序) [{code,name,change,zt,lb,high}]
    change=板块涨幅(%) zt=板块内涨停家数; 本地仓优先, 失败回退旧值, 都没有返回[]"""
    d = str(day)[:10]
    today = datetime.date.today().isoformat()
    local = (market_store.load(_BLOCK_DS, d).get("rows")) or []
    if local and (d != today or market_store.fresh(_BLOCK_DS, d, ttl=config.THEME_TAG_TTL)):
        return local
    if not local:
        try:
            age = (datetime.date.today() - datetime.date.fromisoformat(d)).days
        except ValueError:
            return []
        if age < 0 or age > BACKFILL_DAYS:
            return []
    rows = _fetch_blocks(d)
    if rows:
        market_store.save(_BLOCK_DS, {
            "rows": rows,
            "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, d)
        return rows
    return local


def _fetch_blocks(d):
    """回源取题材板块榜(单页50条已覆盖全部活跃板块); 失败返回[]"""
    try:
        r = _session().get(_BLOCK_URL, params={
            "filter": "HS,GEM2STAR", "date": d.replace("-", ""),
            "page": 1, "limit": 50}, timeout=15)
        j = r.json()
    except Exception as e:
        print(f"[题材标签] 板块榜拉取失败: {str(e)[:80]}")
        return []
    out = []
    for x in j.get("data") or []:
        if not x.get("name"):
            continue
        out.append({"code": str(x.get("code") or ""), "name": x["name"],
                    "change": x.get("change"), "zt": x.get("limit_up_num"),
                    "lb": x.get("continuous_plate_num"), "high": x.get("high")})
    return out


def _match_block(blocks, tag):
    """涨停原因标签 -> 题材板块(精确同名优先, 其次互相包含取名字最短)"""
    if not tag:
        return None
    for b in blocks:
        if b["name"] == tag:
            return b
    cands = [b for b in blocks if tag in b["name"] or b["name"] in tag]
    return min(cands, key=lambda b: len(b["name"])) if cands else None


def family_blocks(blocks, fam_name, skip=(), limit=3):
    """最强产业链族的相关题材板块(按板块涨停家数取前limit), 供卡片涨幅标签行"""
    kws = (config.THEME_TAG_FAMILY or {}).get(fam_name) or ()
    if not kws or not blocks:
        return []
    cand = [b for b in blocks
            if any(k in b["name"] for k in kws) and b["name"] not in skip]
    cand.sort(key=lambda b: -(b.get("zt") or 0))
    return [{"name": b["name"], "pct": b.get("change"), "zt": b.get("zt")}
            for b in cand[:limit] if b.get("change") is not None]


def family_members(day, fam_name):
    """族内涨停股 [{name,code,lbc,amount,tags}] 按成交额降序; 族名无效返回[]"""
    kws = (config.THEME_TAG_FAMILY or {}).get(fam_name) or ()
    if not kws:
        return []
    try:
        from common import quotes
        rows = quotes.fetch_zt_pool_rows(day) or []
        pool = {str(r.get("code")): r for r in (fetch_pool(day) or [])}
    except Exception as e:
        print(f"[题材标签] 族内成员取数失败: {str(e)[:70]}")
        return []
    out = []
    for r in rows:
        ts = (pool.get(str(r.get("c"))) or {}).get("tags") or []
        if any(any(k in t for k in kws) for t in ts):
            out.append({"name": r.get("n"), "code": str(r.get("c")),
                        "lbc": r.get("lbc") or 1, "amount": r.get("amount") or 0,
                        "tags": ts})
    out.sort(key=lambda x: -(x["amount"] or 0))
    return out


def _sina_quotes(codes):
    """批量取个股行情(新浪, 带成交额, 仅用于弹窗展示): {code: {name,pct,amount}}"""
    if not codes:
        return {}
    syms = [("sh" if c[0] in "56" else "sz") + c for c in codes]
    try:
        r = requests.get("http://hq.sinajs.cn/list=" + ",".join(syms), timeout=10,
                         headers={"Referer": "http://finance.sina.com.cn",
                                  "User-Agent": "Mozilla/5.0"})
        r.encoding = "gbk"
    except Exception as e:
        print(f"[题材标签] 核心股行情失败: {str(e)[:60]}")
        return {}
    out = {}
    for line in (r.text or "").strip().split("\n"):
        if '="' not in line:
            continue
        code = line.split('="')[0].split("_")[-1][-6:]
        f = line.split('="')[1].rstrip('";').split(",")
        if len(f) < 10:
            continue
        try:
            prev, price = float(f[2] or 0), float(f[3] or 0)
        except ValueError:
            continue
        if not prev or not price:
            continue
        out[code] = {"name": f[0], "pct": round((price / prev - 1) * 100, 2),
                     "amount": float(f[9] or 0)}
    return out


def family_offboard(day, fam_name, limit=None):
    """族内核心名单中当日未涨停的个股(带涨幅与细分归属), 按涨幅降序取前 limit 只"""
    core = (config.THEME_TAG_CORE or {}).get(fam_name) or {}
    codes = list(core) if isinstance(core, dict) else list(core)
    if not codes:
        return []
    limit = limit or getattr(config, "THEME_TAG_OFFBOARD_TOP", 6)
    try:
        from common import quotes
        zt = {str(r.get("c")) for r in (quotes.fetch_zt_pool_rows(day) or [])}
    except Exception:
        zt = set()
    q = _sina_quotes([c for c in codes if c not in zt])
    out = [{"name": v.get("name") or c, "code": c, "pct": v.get("pct"),
            "amount": v.get("amount") or 0,
            "tags": [core[c]] if isinstance(core, dict) and core.get(c) else []}
           for c, v in q.items() if c not in zt and (v.get("pct") or 0) > 0]
    out.sort(key=lambda x: -(x["pct"] or 0))
    return out[:limit]


def family_segments(day, fam_name, top=None):
    """族内细分赛道分组 [{seg,n,amount,stocks:[{name,code,lbc,amount,tags}]}]
    一只票命中多组只归第一组, 避免重复计数; amount 单位=亿元。
    词表按族取 THEME_TAG_SEGMENT_BY_FAMILY; 未配置细分口径的族返回 []
    (弹窗不显示该区块, 而不是用别族词表硬凑"其他"组)。"""
    mem = family_members(day, fam_name)
    if not mem:
        return []
    seg_map = getattr(config, "THEME_TAG_SEGMENT_BY_FAMILY", None) or {}
    if fam_name in seg_map:
        segs = seg_map.get(fam_name) or []
    elif fam_name == "机器人":
        segs = getattr(config, "THEME_TAG_SEGMENT", None) or []   # 旧配置兼容
    else:
        return []
    if not segs:
        return []
    top = top or getattr(config, "THEME_TAG_SEG_TOP", 6)
    buckets = {}
    for x in mem:
        hit = "其他"
        for name, kws in segs:
            if any(any(k in t for k in kws) for t in x["tags"]):
                hit = name
                break
        buckets.setdefault(hit, []).append(x)
    out = []
    for g in [n for n, _ in segs] + ["其他"]:
        xs = buckets.get(g)
        if not xs:
            continue
        xs.sort(key=lambda x: -(x["amount"] or 0))
        out.append({"seg": g, "n": len(xs),
                    "amount": round(sum(x["amount"] or 0 for x in xs) / 1e8, 1),
                    "stocks": [{"name": x["name"], "code": x["code"], "lbc": x["lbc"],
                                "amount": round((x["amount"] or 0) / 1e8, 2),
                                "tags": x["tags"][:2]} for x in xs[:top]]})
    return out


def summary(res, total=None):
    """一句话题材口径(日报/日志): "人形机器人19家(+3.81%) · 机器人零部件4家 | 机器人产业链36/63家跨3行业(...)" """
    if not res or not res.get("tags"):
        return "题材口径不可用(涨停原因缺失)"
    def one(t):
        p = t.get("pct")
        return f"{t['tag']}{t['n']}家" + (f"({p:+.2f}%)" if isinstance(p, (int, float)) else "")
    txt = " · ".join(one(t) for t in res["tags"])
    fam = top_family(res)
    if fam:
        txt += f" | {fam['name']}产业链{fam['n']}"
        txt += f"/{total}家" if total else "家"
        secs = fam_sectors(fam)
        if len(secs) > 1:
            txt += (f" 跨{len(secs)}行业("
                    + "/".join(f"{k}{v}家" for k, v in secs[:3]) + ")")
    return txt


def main():
    ap = argparse.ArgumentParser(description="涨停题材标签自检")
    ap.add_argument("--days", type=int, default=5)
    a = ap.parse_args()
    from common import mainline_flow
    res = mainline_flow.load()
    days = [d for d in (res.get("days") or [])][-a.days:]
    for r in days:
        tt = r.get("tag_theme") or day_tags(r["dt"])
        print(f"{r['dt']}  行业:{r.get('sector')}({r.get('sector_zt')}家)  "
              f"题材:{summary(tt, r.get('total_zt'))}")


if __name__ == "__main__":
    main()
