# -*- coding: utf-8 -*-
"""大盘研判数据层(公共基础层, 2026-12-08)
=====================================================================
为大盘研判策略(common/mkt_view.py)与概率引擎(common/mkt_prob.py)提供统一取数,
quant 与 ttrade 共用一份口径(架构铁律: 公共数据沉到公共层单一来源)。
本模块只做「取数 + 序列构建 + 缓存」, 不含任何判定/打分逻辑。

四类序列(全部只含已收盘日, 无未来函数):
①指数日K     INDEXES 六只宽基, 长历史(INDEX_LMT≈3.7年); 落盘 mkt_index_bars.json
             长历史必须绕开 kline180 缓存的280天裁剪, 因此直调 quotes._fetch_kline_raw,
             降级链/熔断/全局硬窗沿用公共行情层(东财 -> 腾讯 -> 新浪 -> baostock)
②指数资金流  东财 push2his fflow/daykline: 主力/超大/大/中/小单净额%与净占比% + 收盘 + 涨跌幅
             实测可取120个交易日; 落盘 mkt_flow.json
③市场宽度     本地日K缓存(kline180)逐日统计: 上涨家数占比/MA20上方占比/20日新高新低/涨跌幅中位数
④市场情绪     同源: 涨停/跌停近似家数(按板别涨跌幅限制)、连板高度、涨幅分布

样本口径披露(重要): 宽度与情绪来自本地日K缓存覆盖的个股, 实测 850~2900 只/日,
越近的日期覆盖越少(缓存只在被扫描/持仓时刷新)。每日记录 n(样本只数),
调用方须按 n 判断可信度, n<BREADTH_MIN_N 时应标注"样本偏窄"。
成交额不用样本合计(随样本缩水失真), 由指数日K的 amount 计算。

缓存: data/common/mkt_index_bars.json / mkt_flow.json / mkt_series.json
自检: python -m common.mkt_data [--days 20] [--refresh]
"""
import argparse
import collections
import datetime
import json
import os
import time

import requests

import config_common as config
from common import quotes

DIR = os.path.join(config.DATA_DIR, "common")
INDEX_BARS_FILE = os.path.join(DIR, "mkt_index_bars.json")
FLOW_FILE = os.path.join(DIR, "mkt_flow.json")
SERIES_FILE = os.path.join(DIR, "mkt_series.json")

# 六只宽基(顺序即报告展示顺序): 代码含'.'的走 secid 直通, 避免裸代码撞个股
INDEXES = [
    ("上证指数", "999999"),
    ("深证成指", "0.399001"),
    ("创业板指", "0.399006"),
    ("科创50", "1.000688"),
    ("中证1000", "1.000852"),
    ("中证500", "1.000905"),
]
INDEX_LMT = 900             # 指数长历史根数(实测腾讯可取900根≈3.7年)
FLOW_LMT = 120              # 资金流历史根数(东财实测上限120)
BREADTH_MIN_BARS = 120      # 参与宽度统计的个股最少日K根数(不足则样本不可比)
BREADTH_MIN_N = 800         # 宽度样本可信下限(低于此值调用方应标注"样本偏窄")
FLOW_FAIL_BREAK = 2         # 资金流接口连续失败N次 -> 本进程熔断
FLOW_DOWN_SEC = 300         # 资金流熔断静默秒数

_FLOW_STATE = [0, 0.0]      # [连续失败次数, 熔断到期时间戳]
_FLOW_FIELDS = ["main", "small", "mid", "large", "xlarge",
                "main_pct", "small_pct", "mid_pct", "large_pct", "xlarge_pct",
                "close", "pct"]


# ================= 通用读写 =================
def _load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _dump(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[大盘数据] 缓存写入失败 {os.path.basename(path)}: {e}")


def _today():
    return datetime.date.today()


def _expected_last_date(now=None):
    """最近一个"应已收盘"的交易日(仅按工作日粗判, 不含法定节假日);
    盘中(15:00前)视为当日尚无收盘数据, 取前一工作日"""
    now = now or datetime.datetime.now()
    d = now.date()
    if d.weekday() >= 5:                       # 周末回退到周五
        return d - datetime.timedelta(days=d.weekday() - 4)
    if now.time() < datetime.time(15, 0):
        d -= datetime.timedelta(days=1)
        while d.weekday() >= 5:
            d -= datetime.timedelta(days=1)
    return d


# ================= ① 指数日K(长历史) =================
def index_bars(code="999999", lmt=INDEX_LMT, refresh=False):
    """指数日K长历史(时间升序); 缓存落后于最近应收盘日时自动重拉
    失败不抛错: 返回旧缓存(可能为空), 由调用方降级
    注意: 走 quotes._fetch_kline_raw 而非 fetch_kline_bars, 后者会按
    KLINE_CACHE_DAYS(280自然日)裁剪, 拿不到长历史"""
    rec = _load(INDEX_BARS_FILE, {}) or {}
    cur = rec.get(code) or {}
    bars = cur.get("bars") or []
    want = _expected_last_date().isoformat()
    if bars and not refresh and str(bars[-1]["dt"])[:10] >= want:
        return bars
    try:
        got = quotes._fetch_kline_raw(code, 101, int(lmt)) or []
    except Exception as e:
        print(f"[大盘数据] 指数{code}长历史拉取失败(用缓存): {str(e)[:80]}")
        return bars
    if not got:
        return bars
    got = sorted({str(b["dt"])[:10]: b for b in got}.values(), key=lambda b: b["dt"])
    rec[code] = {"bars": got, "last_dt": str(got[-1]["dt"])[:10],
                 "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    _dump(INDEX_BARS_FILE, rec)
    return got


# ================= ② 指数资金流 =================
def fetch_flow(code="1.000001", lmt=FLOW_LMT):
    """指数资金流日序列(东财 push2his, 时间升序): [{dt, main, small, mid, large,
    xlarge, main_pct..., close, pct}], 单位=元/%
    字段口径: f52主力净额 f53小单 f54中单 f55大单 f56超大单 f57~f61净占比 f62收盘 f63涨跌幅
    接口熔断: 连续失败FLOW_FAIL_BREAK次后静默FLOW_DOWN_SEC秒, 期间直接返回缓存"""
    cache = _load(FLOW_FILE, {}) or {}
    cur = cache.get(code) or {}
    rows = cur.get("rows") or []
    today = _today().isoformat()
    if rows and str(rows[-1]["dt"])[:10] >= _expected_last_date().isoformat() \
            and str(cur.get("updated", ""))[:10] == today:
        return rows
    if time.time() < _FLOW_STATE[1]:
        return rows
    try:
        r = requests.get(
            "http://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
            params={"secid": code, "klt": "101", "lmt": str(lmt),
                    "fields1": "f1,f2,f3,f7",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"},
            timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        ks = ((r.json().get("data") or {}).get("klines")) or []
        out = []
        for ln in ks:
            p = ln.split(",")
            if len(p) < 13:
                continue
            row = {"dt": p[0]}
            for i, k in enumerate(_FLOW_FIELDS):
                try:
                    row[k] = float(p[i + 1])
                except (TypeError, ValueError):
                    row[k] = None
            out.append(row)
        if not out:
            raise RuntimeError("资金流返回空")
        _FLOW_STATE[0] = 0
        cache[code] = {"rows": out,
                       "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        _dump(FLOW_FILE, cache)
        return out
    except Exception as e:
        _FLOW_STATE[0] += 1
        if _FLOW_STATE[0] >= FLOW_FAIL_BREAK:
            _FLOW_STATE[1] = time.time() + FLOW_DOWN_SEC
        print(f"[大盘数据] 指数资金流拉取失败(用缓存): {str(e)[:80]}")
        return rows


# ================= ③④ 市场宽度与情绪(本地日K缓存) =================
def _limit_th(code):
    """涨跌停近似阈值: 创业板/科创板20cm, 北交所30cm, 其余主板10cm(留0.2%容差)"""
    if code[:3] in ("300", "301", "688", "689"):
        return 0.195
    if code[0] in "48":
        return 0.295
    return 0.098


def _roll_max(vals, w):
    """滚动窗口最大值(单调队列, O(n)); 前w-1个位置为None"""
    dq, out = collections.deque(), [None] * len(vals)
    for i, v in enumerate(vals):
        while dq and vals[dq[-1]] <= v:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        if i >= w - 1:
            out[i] = vals[dq[0]]
    return out


def _roll_min(vals, w):
    """滚动窗口最小值(单调队列, O(n)); 前w-1个位置为None"""
    dq, out = collections.deque(), [None] * len(vals)
    for i, v in enumerate(vals):
        while dq and vals[dq[-1]] >= v:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - w:
            dq.popleft()
        if i >= w - 1:
            out[i] = vals[dq[0]]
    return out


def build_breadth(min_bars=BREADTH_MIN_BARS):
    """本地日K缓存 -> 逐日宽度/情绪序列(升序)
    每日字段: n样本只数 / up上涨家数 / down下跌 / flat平盘 / up_ratio上涨占比
              ma20_ratio 收盘站上MA20占比 / nh20 创20日新高家数 / nl20 创20日新低家数
              med_pct 涨跌幅中位数 / avg_pct 涨跌幅均值
              zt 涨停近似家数 / dt_cnt 跌停近似家数 / zt_ratio 涨停占比 / lb_max 连板高度
              amount 样本成交额合计(亿元, 仅供相对比较, 全市场成交额请用指数amount)
    注: 涨停按板别涨跌幅限制近似(主板9.8%/创业科创19.5%/北交29.5%), 与官方题材池存在差异;
        样本覆盖少的日期需结合 n 判断可信度"""
    acc = collections.defaultdict(lambda: {
        "n": 0, "up": 0, "down": 0, "flat": 0, "ma20": 0, "nh20": 0, "nl20": 0,
        "zt": 0, "dt_cnt": 0, "lb_max": 0, "amount": 0.0, "pcts": []})
    d = config.KLINE_CACHE_DIR
    if not os.path.isdir(d):
        return []
    used = 0
    for fn in os.listdir(d):
        if not (fn.startswith("101_") and fn.endswith(".json")):
            continue
        code = fn[4:-5].replace("_", ".")
        if len(code) != 6:                      # 只统计个股(剔除指数/板块别名)
            continue
        rec = _load(os.path.join(d, fn), {}) or {}
        bars = rec.get("bars") or []
        if len(bars) < min_bars:
            continue
        try:
            closes = [float(b["close"]) for b in bars]
            highs = [float(b["high"]) for b in bars]
            lows = [float(b["low"]) for b in bars]
            amts = [float(b.get("amount") or 0) for b in bars]
            dts = [str(b["dt"])[:10] for b in bars]
        except (KeyError, TypeError, ValueError):
            continue
        th = _limit_th(code)
        rmax, rmin = _roll_max(highs, 20), _roll_min(lows, 20)
        cs, s = [], 0.0                          # 收盘前缀和(MA20 O(1))
        for c in closes:
            s += c
            cs.append(s)
        streak = 0
        used += 1
        for i in range(1, len(bars)):
            if closes[i - 1] <= 0:
                continue
            pct = closes[i] / closes[i - 1] - 1
            r = acc[dts[i]]
            r["n"] += 1
            if pct > 0:
                r["up"] += 1
            elif pct < 0:
                r["down"] += 1
            else:
                r["flat"] += 1
            if i >= 19 and closes[i] > (cs[i] - cs[i - 20]) / 20.0:
                r["ma20"] += 1
            if rmax[i] is not None and highs[i] >= rmax[i]:
                r["nh20"] += 1
            if rmin[i] is not None and lows[i] <= rmin[i]:
                r["nl20"] += 1
            if pct >= th:
                r["zt"] += 1
                streak += 1
                if streak > r["lb_max"]:
                    r["lb_max"] = streak
            else:
                if pct <= -th:
                    r["dt_cnt"] += 1
                streak = 0
            r["amount"] += amts[i]
            r["pcts"].append(pct)
    rows = []
    for dt in sorted(acc):
        r = acc[dt]
        n = r["n"]
        if not n:
            continue
        ps = sorted(r["pcts"])
        med = ps[n // 2] if n % 2 else (ps[n // 2 - 1] + ps[n // 2]) / 2
        rows.append({
            "dt": dt, "n": n,
            "up": r["up"], "down": r["down"], "flat": r["flat"],
            "up_ratio": r["up"] / n,
            "ma20_ratio": r["ma20"] / n,
            "nh20": r["nh20"], "nl20": r["nl20"],
            "med_pct": med, "avg_pct": sum(ps) / n,
            "zt": r["zt"], "dt_cnt": r["dt_cnt"], "zt_ratio": r["zt"] / n,
            "lb_max": r["lb_max"],
            "amount": round(r["amount"] / 1e8, 2),
            "narrow": n < BREADTH_MIN_N,
        })
    return rows


# ================= 统一入口 =================
def build(refresh=False, verbose=True):
    """构建全量研判序列并落盘; 返回 dict(index/flow/breadth/asof/notes)
    index: {指数名: [bars]}  flow: [rows]  breadth: [rows]"""
    idx = {}
    for name, code in INDEXES:
        bars = index_bars(code, refresh=refresh)
        if bars:
            idx[name] = bars
        else:
            print(f"[大盘数据] {name}日K不可用")
    flow = fetch_flow()
    breadth = build_breadth()
    asof = ""
    if idx.get("上证指数"):
        asof = str(idx["上证指数"][-1]["dt"])[:10]
    elif breadth:
        asof = breadth[-1]["dt"]
    res = {"asof": asof,
           "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "index": idx, "flow": flow, "breadth": breadth,
           "index_lmt": INDEX_LMT, "flow_lmt": FLOW_LMT,
           "breadth_min_n": BREADTH_MIN_N}
    res["notes"] = _notes(res)
    _dump(SERIES_FILE, res)
    if verbose:
        print(f"[大盘数据] asof={asof} 指数{len(idx)}只 资金流{len(flow)}日 "
              f"宽度{len(breadth)}日 | " + "; ".join(res["notes"]))
    return res


def _notes(res):
    """数据完整性提示(有缺失才出条目)"""
    notes = []
    miss = [n for n, _ in INDEXES if n not in (res.get("index") or {})]
    if miss:
        notes.append("指数日K缺失: " + "、".join(miss))
    if not res.get("flow"):
        notes.append("指数资金流不可用")
    br = res.get("breadth") or []
    if not br:
        notes.append("宽度序列不可用(本地日K缓存不足)")
    elif br[-1]["narrow"]:
        notes.append(f"最新宽度样本偏窄({br[-1]['n']}只)")
    return notes


def load():
    """读取最近一次构建结果(文件); 缺失或asof落后于最近应收盘日 -> None"""
    res = _load(SERIES_FILE)
    if not res or not res.get("asof"):
        return None
    return res if res["asof"] >= _expected_last_date().isoformat() else None


def _fmt_pct(v, nd=2):
    return f"{v * 100:+.{nd}f}%" if isinstance(v, (int, float)) else "-"


def main():
    ap = argparse.ArgumentParser(description="大盘研判数据层自检")
    ap.add_argument("--days", type=int, default=20, help="打印最近N个交易日")
    ap.add_argument("--refresh", action="store_true", help="强制重拉指数与资金流")
    a = ap.parse_args()
    res = build(refresh=a.refresh)
    ib = res["index"].get("上证指数") or []
    ix = {b["dt"][:10]: b for b in ib}
    prev = {str(ib[i]["dt"])[:10]: ib[i - 1]["close"] for i in range(1, len(ib))}
    fl = {r["dt"][:10]: r for r in (res.get("flow") or [])}
    br = {r["dt"]: r for r in (res.get("breadth") or [])}
    days = sorted(set(list(ix) + list(br)))[-a.days:]
    print(f"\n{'日期':<12}{'上证收盘':>10}{'涨跌':>8}{'成交额亿':>10}{'主力净额亿':>11}"
          f"{'上涨占比':>9}{'MA20上方':>9}{'涨停':>6}{'跌停':>6}{'连板':>6}{'样本n':>7}")
    for dt in days:
        b, f, r = ix.get(dt), fl.get(dt), br.get(dt)
        chg = (b["close"] / prev[dt] - 1) if (b and dt in prev and prev[dt]) else None
        print(f"{dt:<12}"
              f"{(f'{b['close']:.2f}' if b else '-'):>10}"
              f"{(_fmt_pct(chg) if chg is not None else '-'):>8}"
              f"{(f'{b['amount'] / 1e8:,.0f}' if b else '-'):>10}"
              f"{(f'{f['main'] / 1e8:+.1f}' if f else '-'):>11}"
              f"{(_fmt_pct(r['up_ratio'], 1) if r else '-'):>9}"
              f"{(f'{r['ma20_ratio'] * 100:.1f}%' if r else '-'):>9}"
              f"{(str(r['zt']) if r else '-'):>6}"
              f"{(str(r['dt_cnt']) if r else '-'):>6}"
              f"{(str(r['lb_max']) if r else '-'):>6}"
              f"{(str(r['n']) if r else '-'):>7}")
    print("\n指数历史根数: " + "、".join(
        f"{n}{len(b)}根({str(b[0]['dt'])[:10]}起)" for n, b in res["index"].items()))
    if res["notes"]:
        print("提示: " + "; ".join(res["notes"]))
    print(f"\n缓存: {SERIES_FILE}")


if __name__ == "__main__":
    main()
