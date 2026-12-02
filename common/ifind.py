# -*- coding: utf-8 -*-
"""同花顺iFinD公共数据入口(公共基础层, 2026-12-02重构)
=========================================================
经本机 iFinD 技能脚本(scripts/call-node.js)外呼, quant / ttrade 共用, 任何子系统不得各自硬编码技能路径。
技能目录走配置: config_common.IFIND_SKILL_DIR(中性默认None=停用), 实际路径在 config_local.py 覆盖。
本模块只做「取数 + 解析 + 缓存」, 不含任何交易逻辑; 解读/结论由调用方自行完成。

能力:
  call(server, tool, params)        原始请求(失败抛RuntimeError, 调用方自行兜底)
  top_turnover(n)                   A股成交额排名前N
  universe(...)                     扫描宇宙兜底: 成交额前N -> 同花顺一级行业 -> 每行业成交额前M只
  tech_indicators(names)            批量技术指标 MACD/KDJ/RSI/威廉(当日缓存)
  fund_flow(names)                  批量主力资金净流入(当日缓存)
缓存: data/common/ifind_cache/ (扫描宇宙7天 / 技术指标与资金流当日), 可随时删除重建。
约束: 免费版并发上限2 req/s, 本模块全部串行调用; 查询主体数≤10。
"""
import datetime
import json
import os
import subprocess
import time

import config_common as config

CACHE_DIR = os.path.join(config.DATA_DIR, "common", "ifind_cache")


# ================= 原始请求 =================
def available():
    """ifind是否可用(技能目录已配置且脚本存在)"""
    d = getattr(config, "IFIND_SKILL_DIR", None)
    return bool(d) and os.path.isfile(os.path.join(d, "scripts", "call-node.js"))


_LAST = [0.0]              # 上次请求时间戳(请求间隔节流)


def _is_throttled(res):
    """限流响应: isError + 文本含429/过于频繁"""
    try:
        r = res["data"]["result"]
        return bool(r.get("isError")) and any(
            k in r["content"][0]["text"] for k in ("429", "过于频繁"))
    except (KeyError, IndexError, TypeError):
        return False


def call(server, tool, params, timeout=None):
    """经ifind技能脚本发起一次请求(技能根目录为工作目录); 返回MCP原始result
    数据位置: res["data"]["result"]["content"][0]["text"](JSON文本, 见answer_tables)
    免费版限流严格(实测连续请求即429): 相邻请求间隔≥IFIND_MIN_INTERVAL秒,
    命中429按3/6/9秒退避重试; 仍失败 -> RuntimeError, 由调用方决定兜底"""
    if not available():
        raise RuntimeError("ifind未启用(config_common.IFIND_SKILL_DIR未配置)")
    code = (f"const {{call}} = require('./scripts/call-node.js');"
            f"call({server!r}, {tool!r}, {json.dumps(params, ensure_ascii=False)}"
            f").then(r => {{ process.stdout.write(JSON.stringify(r)); }})"
            f".catch(e => {{ console.error('ERR ' + e.message); process.exit(1); }});")
    err = None
    for attempt in range(4):
        wait = config.IFIND_MIN_INTERVAL - (time.time() - _LAST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST[0] = time.time()
        try:
            p = subprocess.run(["node", "-e", code], cwd=config.IFIND_SKILL_DIR,
                               capture_output=True, text=True, encoding="utf-8",
                               timeout=timeout or config.IFIND_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"ifind调用异常: {e}")
        if p.returncode != 0:
            err = RuntimeError(p.stderr.strip() or "ifind call failed")
        else:
            res = json.loads(p.stdout)
            if not _is_throttled(res):
                return res
            err = RuntimeError("ifind限流(429)")
        if attempt < 3:
            time.sleep(3 * (attempt + 1))
    raise err


def answer_tables(res):
    """MCP result -> answer表格文本列表"""
    try:
        txt = res["data"]["result"]["content"][0]["text"]
        return json.loads(txt)["data"]["answer"].split("\n\n")
    except (KeyError, IndexError, TypeError, ValueError) as e:
        raise RuntimeError(f"ifind返回结构异常: {e}")


def _md_table(table):
    """markdown表 -> (表头list, 数据行list[list]); 无表头返回([], [])"""
    head, rows = [], []
    for ln in table.strip().splitlines():
        ln = ln.strip()
        if not ln.startswith("|"):
            continue
        cells = [x.strip() for x in ln.strip("|").split("|")]
        if not head:
            head = cells
        elif cells and set(cells[0]) <= set("-: "):
            continue                       # 分隔行 |---|---|
        else:
            rows.append(cells)
    return head, rows


def _col(head, prefix):
    """表头按前缀找列号(列顺序随返回变化); 找不到返回None"""
    return next((i for i, h in enumerate(head) if h.startswith(prefix)), None)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _code6(v):
    v = str(v or "").split(".")[0].strip()
    return v if len(v) == 6 and v.isdigit() else ""


# ================= 本地缓存 =================
def _cache_get(name, max_age_days, key=None):
    path = os.path.join(CACHE_DIR, name + ".json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        ts = datetime.datetime.fromisoformat(rec["ts"])
        fresh = (datetime.datetime.now() - ts).days < max_age_days \
            if max_age_days >= 1 else ts.date() == datetime.date.today()
        if fresh and (key is None or rec.get("key") == key):
            return rec["data"]
    except Exception:
        return None
    return None


def _cache_set(name, data, key=None):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = os.path.join(CACHE_DIR, name + ".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                   "key": key, "data": data}, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(CACHE_DIR, name + ".json"))


# ================= 选股榜 / 行业 =================
def _batched(items, size=4):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def search_stocks(query):
    """智能选股 -> [行dict](按表头取值); 自然语言query, 例: A股成交额排名前300的股票"""
    head, rows = [], []
    for tb in answer_tables(call("stock", "search_stocks", {"query": query})):
        h, r = _md_table(tb)
        if h and _col(h, "股票代码") is not None:
            head, rows = h, r
            break
    if not head:
        raise RuntimeError(f"ifind选股无结果: {query}")
    ci = _col(head, "股票代码")
    ni = _col(head, "股票简称")
    out = []
    for r in rows:
        c = _code6(r[ci]) if len(r) > ci else ""
        if c:
            out.append({"code": c, "name": r[ni] if ni is not None and len(r) > ni
                        else c, "cells": r, "head": head})
    return out


_PAGE = 100               # ifind单次选股最多返回100行


def top_turnover(n=300):
    """A股成交额排名前N -> [{code,name,amount}] (amount单位元); 按100名一页分页取"""
    if n <= 0:
        return []
    rows, seen = [], set()
    for lo in range(1, n + 1, _PAGE):
        hi = min(lo + _PAGE - 1, n)
        q = (f"A股成交额排名前{hi}的股票" if lo == 1
             else f"A股成交额排名{lo}至{hi}的股票")
        try:
            page = search_stocks(q)
        except RuntimeError as e:
            print(f"[ifind] 成交额榜第{lo}~{hi}名取数失败, 截止于此: {e}")
            break
        if not page:
            break
        ai = _col(page[0]["head"], "成交额")
        for r in page:
            if r["code"] in seen:
                continue
            seen.add(r["code"])
            v = _f(r["cells"][ai]) if ai is not None else None
            rows.append({"code": r["code"], "name": r["name"],
                         "amount": v or 0.0})
    if len(rows) < n * 0.5:
        raise RuntimeError(f"ifind成交额榜返回偏少({len(rows)}/{n})")
    return rows


def industries(items):
    """批量查所属同花顺一级行业 -> {code: 行业名}; items=[(code,name)]
    第一轮每批10个主体, 批内缺失的第二轮逐个补查; 仍缺失的不进结果"""
    res = {}
    todo = sorted({(name, code) for code, name in items})     # 按名称去重

    def _ask(grp):
        try:
            q = "、".join(n for n, _ in grp) + "的所属同花顺行业"
            head, rows = _md_table(answer_tables(
                call("stock", "get_stock_info", {"query": q}))[0])
            ci, ii = _col(head, "证券代码"), _col(head, "所属同花顺行业")
            if ci is None or ii is None:
                return
            for r in rows:
                c, ind = _code6(r[ci]), r[ii]
                if c and ind:
                    res[c] = ind
        except RuntimeError:
            pass                     # 单批失败不影响其他批次

    for grp in _batched(todo, 10):
        _ask(grp)
    for it in [(n, c) for n, c in todo if c not in res]:
        _ask([it])
    return res


def universe(n=None, per_bk=None, use_cache=True):
    """扫描宇宙兜底(东财板块接口故障时由 common/quotes.fetch_board_list 调用):
    A股成交额前N -> 按同花顺一级行业分组 -> 每行业取成交额前per_bk只
    返回 {"boards":[{bk,name,pct,amount,up,down}], "members":{bk:[成分dict]}}
    成分dict结构与 quotes.fetch_board_members 一致(code/name/price/pct/amount/...);
    bk形如"IFIND:电子"。结果缓存7天(缓存只存成功结果)"""
    n = n or config.IFIND_UNIVERSE_TOPN
    per_bk = per_bk or config.IFIND_UNIVERSE_PER_BK
    key = f"{n}:{per_bk}"
    if use_cache:
        hit = _cache_get("universe", 7, key)
        if hit:
            return hit
    top = top_turnover(n)
    ind = industries([(t["code"], t["name"]) for t in top])
    groups = {}
    for t in top:
        if t["code"] in ind:
            groups.setdefault(ind[t["code"]], []).append(t)
    boards, members = [], {}
    for name, lst in groups.items():
        lst = sorted(lst, key=lambda t: -t["amount"])[:per_bk]
        bk = "IFIND:" + name
        boards.append({"bk": bk, "name": name, "pct": 0.0,
                       "amount": sum(t["amount"] for t in lst),
                       "up": None, "down": None})
        members[bk] = [{"code": t["code"], "name": t["name"], "price": 0.0,
                        "pct": 0.0, "amount": t["amount"], "turnover": None,
                        "pe": None, "pb": None, "list_date": None}
                       for t in lst]
    boards.sort(key=lambda b: -b["amount"])
    res = {"boards": boards, "members": members}
    if boards:
        _cache_set("universe", res, key)
    return res


# ================= 技术指标 / 资金流 =================
_COL_KEYS = {"rsi": ("RSI",), "kdj": ("KDJ",), "wr": ("WR", "威廉"),
             "diff": ("DIFF",), "dea": ("DEA",), "hist": ("MACD）",)}


def _hdr_cols(header):
    """表头行 -> {key: 列号}(按列名包含匹配, 顺序无关;
    MACD三列名均为'MACD指数平滑异同平均(MACD指标选项: DIFF/DEA/MACD)'后缀区分)"""
    cols = [x.strip() for x in header.strip().strip("|").split("|")]
    out = {}
    for key, names in _COL_KEYS.items():
        for i, c in enumerate(cols):
            if any(n in c for n in names):
                out[key] = i
                break
    return out


def _parse_tech(table):
    """技术指标表 -> {code: dict}; 列按表头名匹配(顺序无关)"""
    lines = table.strip().splitlines()
    if len(lines) < 3:
        return {}
    cols = _hdr_cols(lines[0])
    out = {}
    for ln in lines[2:]:
        c = [x.strip() for x in ln.strip("|").split("|")]
        if len(c) < 8 or not _code6(c[0]):
            continue
        try:
            out[_code6(c[0])] = {"rsi": float(c[cols["rsi"]]),
                                 "kdj": float(c[cols["kdj"]]),
                                 "wr": float(c[cols["wr"]]),
                                 "diff": float(c[cols["diff"]]),
                                 "dea": float(c[cols["dea"]]),
                                 "hist": float(c[cols["hist"]])}
        except (KeyError, ValueError, IndexError):
            continue
    return out


def _parse_fund(table):
    """资金表 -> {code: 净流入万元}; 列按表头含'净流入'定位, 表头含'亿元'则折算
    (注: 旧解析要求每行≥4列, 而实际返回仅3列[代码|简称|净流入], 导致资金恒为空, 2026-12-02修复)"""
    lines = table.strip().splitlines()
    if len(lines) < 3:
        return {}
    yi = "亿元" in lines[0]
    cols = [x.strip() for x in lines[0].strip().strip("|").split("|")]
    vi = next((i for i, c in enumerate(cols) if "净流入" in c), 2)
    out = {}
    for ln in lines[2:]:
        c = [x.strip() for x in ln.strip("|").split("|")]
        if len(c) <= vi or not _code6(c[0]):
            continue
        try:
            v = float(c[vi])
        except ValueError:
            continue
        out[_code6(c[0])] = v * 10000 if yi else v
    return out


def tech_indicators(names):
    """批量技术指标(MACD/KDJ/RSI/威廉, 截至最新收盘) -> {code: {rsi,kdj,wr,diff,dea,hist}}
    每批4只; 全部批次失败返回{}; 当日缓存(键=名称集合)"""
    names = sorted(set(names))
    if not names:
        return {}
    key = "|".join(names)
    hit = _cache_get("tech", 0, key)
    if hit:
        return hit
    out = {}
    for grp in _batched(names):
        try:
            out.update(_parse_tech(answer_tables(call(
                "stock", "get_stock_performance",
                {"query": f"{'、'.join(grp)}的MACD、KDJ、RSI、威廉指标"}))[0]))
        except RuntimeError:
            continue
    if out:
        _cache_set("tech", out, key)
    return out


def fund_flow(names):
    """批量主力资金净流入(最新交易日, 万元) -> {code: 净流入}; 当日缓存"""
    names = sorted(set(names))
    if not names:
        return {}
    key = "|".join(names)
    hit = _cache_get("fund", 0, key)
    if hit:
        return hit
    out = {}
    for grp in _batched(names):
        try:
            for tb in answer_tables(call(
                    "stock", "get_stock_performance",
                    {"query": f"{'、'.join(grp)}的今日主力资金净流入"})):
                out.update(_parse_fund(tb))
        except RuntimeError:
            continue
    if out:
        _cache_set("fund", out, key)
    return out


if __name__ == "__main__":
    # 自检: python common/ifind.py  -> 成交额前10 + 各能力可用性
    print("ifind可用:", available())
    for t in top_turnover(10):
        print(t)
