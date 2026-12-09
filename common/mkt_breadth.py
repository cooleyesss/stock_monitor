# -*- coding: utf-8 -*-
"""市场宽度真值接入(iFinD, 公共基础层, 2026-12-09)
=====================================================================
为大盘研判(common.mkt_view)与主线演变脉络(common.mainline_flow)提供**全市场真值**,
替代/校准本地日K缓存的抽样口径(本地样本 850~2900 只, 会随缓存刷新衰减)。

两类数据:
① 全市场涨跌家数(日频历史)  iFinD 报表「内地专题统计_二级市场_市场表现_A股涨跌家数统计」
   单次约50个交易日, 本模块按月分段回溯补齐; 字段: 沪深两市/沪市/深市/创业板 上涨·平盘·下跌 + 指数点位涨跌幅
② 沪深涨跌停家数(当日实时)  iFinD index_highfreq_quotes(real_time)
   上证指数含沪市涨停/跌停家数, 深证成指含深市; 收盘后调用并落盘 -> 逐日积累为历史
   (东财跌停池接口已失效 total=None, 故以本来源为准)

缓存 data/common/mkt_breadth.json:
  hist  {dt: {up, flat, down, sh_up, sh_down, sz_up, sz_down, cyb_up, cyb_down, sh_close, sz_close}}
  limit {dt: {zt, dt_cnt, sh_zt, sh_dt, sz_zt, sz_dt, up, down}}
  updated
自检: python -m common.mkt_breadth [--days 20] [--refresh]
约束: iFinD 免费版限流严格(串行, 相邻请求间隔), 失败不抛错 -> 用缓存并标注
"""
import argparse
import datetime
import json
import os

import config_common as config
from common import ifind

FILE = os.path.join(config.DATA_DIR, "common", "mkt_breadth.json")
HIST_MAX_DAYS = 180          # 历史回溯上限(自然日)
_BJ = "899050.BJ"            # 北证50(仅作补充, 无涨跌停字段时忽略)


# ================= 缓存读写 =================
def _load():
    try:
        with open(FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d):
    try:
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        tmp = FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, FILE)
    except Exception as e:
        print(f"[市场宽度] 缓存写入失败: {e}")


# ================= iFinD 返回解析 =================
def _answer_text(res):
    """取出 answer 全部可读文本(answer 可能是 str 或 dict 的 sub_answer_*)"""
    txt = res["data"]["result"]["content"][0]["text"]
    j = json.loads(txt)
    ans = (j.get("data") or {}).get("answer")
    if isinstance(ans, str):
        return ans
    if isinstance(ans, dict):
        return "\n\n".join(str(v) for k, v in ans.items() if isinstance(v, str))
    return ""


def _md_rows(text):
    """markdown表 -> [(表头list, 行list[list])]; 遇新表头(含'日期')自动分表"""
    tables, head, rows = [], None, []
    for ln in text.splitlines():
        s = ln.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if set("".join(cells)) <= set("-: "):
            continue
        if head is None:
            head, rows = cells, []
        elif "日期" in cells[0]:
            if rows:
                tables.append((head, rows))
            head, rows = cells, []
        else:
            rows.append(cells)
    if head and rows:
        tables.append((head, rows))
    return tables


def _f(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _pick(head, *keys):
    """按列名包含关键字取列号; 兼容'沪深两市_上涨'等前缀变化"""
    for i, h in enumerate(head):
        if all(k in h for k in keys):
            return i
    return None


# ================= ① 全市场涨跌家数(历史) =================
def _month_spans(start, end):
    """按自然月切段(单次约50个交易日上限)"""
    cur = datetime.date(start.year, start.month, 1)
    out = []
    while cur <= end:
        nxt = datetime.date(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)
        a, b = max(cur, start), min(nxt - datetime.timedelta(days=1), end)
        if a <= b:
            out.append((a, b))
        cur = nxt
    return out


def _parse_breadth(text):
    """解析涨跌家数报表 -> {dt: {...}}"""
    got = {}
    for head, rows in _md_rows(text):
        if _pick(head, "日期") is None and "日期" not in head[0]:
            continue
        ci = {
            "up": _pick(head, "沪深两市", "上涨"),
            "flat": _pick(head, "沪深两市", "平盘"),
            "down": _pick(head, "沪深两市", "下跌"),
            "sh_up": _pick(head, "沪市", "上涨"),
            "sh_down": _pick(head, "沪市", "下跌"),
            "sz_up": _pick(head, "深市", "上涨"),
            "sz_down": _pick(head, "深市", "下跌"),
            "cyb_up": _pick(head, "创业板", "上涨"),
            "cyb_down": _pick(head, "创业板", "下跌"),
            "sh_close": _pick(head, "沪市", "收盘点位"),
            "sz_close": _pick(head, "深市", "收盘点位"),
        }
        for r in rows:
            if not r or len(r) < 4:
                continue
            dt = r[0].strip()
            if len(dt) != 10 or dt[4] != "-":
                continue
            rec = {}
            for k, i in ci.items():
                rec[k] = _f(r[i]) if (i is not None and i < len(r)) else None
            if rec.get("up") is None and rec.get("down") is None:
                continue
            got[dt] = rec
    return got


def breadth_history(refresh=False, days=HIST_MAX_DAYS):
    """全市场涨跌家数历史(升序 dt); 缺失月份自动向 iFinD 补拉"""
    cache = _load()
    hist = cache.get("hist") or {}
    today = datetime.date.today()
    start = today - datetime.timedelta(days=days)
    need = [s for s in _month_spans(start, today)
            if refresh or not _span_covered(hist, *s)]
    for a, b in need:
        q = (f"查询{a.isoformat()}至{b.isoformat()}每个交易日沪深两市及沪市深市"
             f"创业板上涨、平盘、下跌家数统计报表")
        try:
            res = ifind.call("market", "market_statistics",
                             {"market": "A股", "query": q}, timeout=240)
            got = _parse_breadth(_answer_text(res))
        except Exception as e:
            print(f"[市场宽度] {a}~{b} 拉取失败(用缓存): {str(e)[:80]}")
            continue
        if got:
            hist.update(got)
            print(f"[市场宽度] {a}~{b} 补齐 {len(got)} 个交易日")
    if hist:
        cache["hist"] = hist
        cache["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save(cache)
    return [dict(hist[d], dt=d) for d in sorted(hist)]


def _span_covered(hist, a, b):
    """该区间是否已有≥5个交易日(粗判, 避免重复请求)"""
    n = sum(1 for d in hist if a.isoformat() <= d <= b.isoformat())
    return n >= 5


# ================= ② 涨跌停家数(当日实时->逐日积累) =================
def limit_counts(save=True):
    """沪深两市涨停/跌停/涨跌家数(当日实时); 返回 {dt, sh_zt, sh_dt, sz_zt, sz_dt, zt, dt_cnt, up, down}
    收盘后(15:00以后)调用即为当日收盘值; 每次调用都会覆盖当日快照并落盘积累"""
    cache = _load()
    res = {"dt": "", "sh_zt": None, "sh_dt": None, "sz_zt": None, "sz_dt": None,
           "zt": None, "dt_cnt": None, "up": None, "down": None, "src": "ifind"}
    try:
        r = ifind.call("index", "index_highfreq_quotes",
                       {"symbols": "000001.SH,399001.SZ",
                        "indicators": "涨停家数,跌停家数,上涨家数,下跌家数",
                        "data_mode": "real_time"}, timeout=180)
        j = json.loads(r["data"]["result"]["content"][0]["text"])
        tb = j["data"]["tables"]
        head, rows = tb[0], tb[1:]
        idx = {h: i for i, h in enumerate(head)}
        for row in rows:
            code = row[idx.get("证券代码", 0)]
            ts = row[idx.get("time", 2)] if "time" in idx else ""
            if ts:
                res["dt"] = ts[:10]
            zt = _f(row[idx["涨停家数"]]) if "涨停家数" in idx else None
            dtc = _f(row[idx["跌停家数"]]) if "跌停家数" in idx else None
            up = _f(row[idx["上涨家数"]]) if "上涨家数" in idx else None
            dn = _f(row[idx["下跌家数"]]) if "下跌家数" in idx else None
            if code.startswith("000001"):
                res["sh_zt"], res["sh_dt"] = zt, dtc
            elif code.startswith("399001"):
                res["sz_zt"], res["sz_dt"] = zt, dtc
            if zt is not None:
                res["zt"] = (res["zt"] or 0) + zt
            if dtc is not None:
                res["dt_cnt"] = (res["dt_cnt"] or 0) + dtc
            if up is not None:
                res["up"] = (res["up"] or 0) + up
            if dn is not None:
                res["down"] = (res["down"] or 0) + dn
    except Exception as e:
        print(f"[市场宽度] 涨跌停家数拉取失败: {str(e)[:90]}")
        old = (cache.get("limit") or {}).get(datetime.date.today().isoformat())
        if old:
            return dict(old, src="cache")
        return res
    if save and res.get("dt") and res.get("zt") is not None:
        lim = cache.setdefault("limit", {})
        lim[res["dt"]] = {k: v for k, v in res.items() if k != "src"}
        cache["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save(cache)
    return res


def limit_series():
    """已积累的涨跌停家数序列(升序)"""
    lim = (_load().get("limit") or {})
    return [dict(lim[d], dt=d) for d in sorted(lim)]


def get(dt):
    """指定日期的真值快照: 优先 hist(涨跌家数) + limit(涨跌停), 缺失字段为None"""
    c = _load()
    h = (c.get("hist") or {}).get(dt) or {}
    l = (c.get("limit") or {}).get(dt) or {}
    return {"dt": dt, **h, **{k: v for k, v in l.items() if k != "dt"}}


# ================= 自检 =================
def main():
    ap = argparse.ArgumentParser(description="市场宽度真值自检")
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    live = limit_counts()
    hist = breadth_history(refresh=a.refresh)
    print(f"\n[实时] {live.get('dt')} 沪涨停{live.get('sh_zt')} 深涨停{live.get('sz_zt')} "
          f"合计涨停{live.get('zt')} 跌停{live.get('dt_cnt')} "
          f"上涨{live.get('up')} 下跌{live.get('down')}")
    print(f"\n[历史] 共{len(hist)}个交易日")
    print(f"{'日期':<12}{'沪深上涨':>9}{'沪深下跌':>9}{'沪上涨':>8}{'深上涨':>8}{'沪收盘':>10}")
    for r in hist[-a.days:]:
        print(f"{r['dt']:<12}{(str(int(r['up'])) if r.get('up') is not None else '-'):>9}"
              f"{(str(int(r['down'])) if r.get('down') is not None else '-'):>9}"
              f"{(str(int(r['sh_up'])) if r.get('sh_up') is not None else '-'):>8}"
              f"{(str(int(r['sz_up'])) if r.get('sz_up') is not None else '-'):>8}"
              f"{(f'{r['sh_close']:.2f}' if r.get('sh_close') is not None else '-'):>10}")
    print(f"\n缓存: {FILE}")


if __name__ == "__main__":
    main()
