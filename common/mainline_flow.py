# -*- coding: utf-8 -*-
"""主线演变脉络(公共决策核, 2026-12-09)
=====================================================================
按用户提供的图片口径, 把「主线」彻底做成**事实统计**, 不做主观判断:
  主线   = 当日涨停家数最多的行业板块(东财 hybk 分组取最大)
  强度   = 板块内涨停家数 N · 其中首板家数 M (lbc==1)
  退潮   = 全市场涨停家数环比缩水 ≥35%  或  跌停家数 ≥ 涨停家数
  逆势   = 大盘缩量(上证成交额环比下降) 且 涨停家数环比扩张 ≥ EXPAND_TH
  断板   = 前一交易日空间龙(全市场连板最高)今日跌出涨停池
  空间龙头 = 当日**主线板块内**连板最高的个股(与 common.succession 的"板块内连板最高=新龙头"一致)
  题材口径 = 当日涨停原因标签聚合 + 产业链族跨行业覆盖(common.theme_tag, 2026-12-24):
            行业口径按主营业务唯一归类, 会把同一条产业链切成多个行业(机器人被拆成通用设备/汽车零部),
            故额外并列出"市场实际在炒什么", 两套口径并列展示、互不覆盖、都不进入交易决策

口径与数据来源:
  涨停池    东财 push2ex(fetch_zt_pool_rows), 官方仅保留约15个交易日 -> 本模块每日落盘积累历史
  跌停家数  东财跌停池接口已失效(total=None), 故用 iFinD 实时(common.mkt_breadth), 逐日积累
  宽度真值  iFinD 报表(common.mkt_breadth), 全市场涨跌家数
缓存 data/common/mainline_flow.json: {"days": {dt: record}, "updated": ...}
自检: python -m common.mainline_flow [--days 10] [--refresh]
注意: 只做统计与展示, 不参与任何交易决策, 不写 quant/ttrade 状态。
"""
import argparse
import collections
import datetime
import json
import os

import config_common as config
from common import mkt_breadth, mkt_data, quotes, theme_tag

FILE = os.path.join(config.DATA_DIR, "common", "mainline_flow.json")
DEFAULT_DAYS = 15
FADE_RATIO = -0.35          # 退潮: 涨停家数环比缩水≥35%
EXPAND_TH = 0.20            # 逆势: 涨停家数环比扩张≥20%(批次C回测后可能调整)
EXPAND_TAG_TH = 0.20        # 扩张标签阈值


# ================= 缓存 =================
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
        print(f"[主线脉络] 缓存写入失败: {e}")


# ================= 单日统计 =================
def _pick_leader(rows, sector=None):
    """板块内(或全市场)连板最高; 并列按 成交额(人气)大 -> 首封早 -> 代码小 定序
    (2026-12-09 用图片案例校准: 12-07 华映科技/格尔软件同4板, 图取成交额更大的华映科技)"""
    pool = [r for r in rows if sector is None or (r.get("hybk") or "") == sector]
    if not pool:
        return None
    pool.sort(key=lambda r: (-(r.get("lbc") or 1), -(r.get("amount") or 0),
                             (r.get("fbt") or 0), str(r.get("c"))))
    r = pool[0]
    return {"name": r.get("n"), "code": str(r.get("c")),
            "lbc": r.get("lbc") or 1, "sector": r.get("hybk")}


def _day_record(dt, rows, prev_record, sh_bar, prev_sh_bar):
    """单日脉络记录; rows=东财涨停池原始行"""
    if not rows:
        return None
    cnt = collections.Counter((r.get("hybk") or "-") for r in rows)
    first = collections.Counter((r.get("hybk") or "-")
                                for r in rows if (r.get("lbc") or 1) == 1)
    sector, n = cnt.most_common(1)[0]
    # 板块并列时取板块内首板多者(再并列取代码序), 保证确定性
    top_n = [s for s, c in cnt.items() if c == n]
    if len(top_n) > 1:
        top_n.sort(key=lambda s: (-first.get(s, 0), s))
        sector = top_n[0]
    total_zt = len(rows)
    prev_zt = (prev_record or {}).get("total_zt")
    chg = (total_zt / prev_zt - 1) if prev_zt else None
    truth = mkt_breadth.get(dt) or {}
    total_dt = truth.get("dt_cnt")
    if total_dt is None:
        total_dt = (prev_record or {}).get("total_dt") if prev_record else None
    tags = []
    if chg is not None and chg <= FADE_RATIO:
        tags.append("退潮")
    if total_dt is not None and total_dt >= total_zt:
        if "退潮" not in tags:
            tags.append("退潮")
    amt = float(sh_bar.get("amount") or 0) if sh_bar else None
    prev_amt = float(prev_sh_bar.get("amount") or 0) if prev_sh_bar else None
    shrink = bool(amt and prev_amt and amt < prev_amt)
    if shrink and chg is not None and chg >= EXPAND_TH:
        tags.append("逆势")
    elif chg is not None and chg >= EXPAND_TAG_TH:
        tags.append("扩张")
    if not tags:
        tags.append("常态")
    # 断板: 前一日**最高连板梯队**中, 今日跌出涨停池的那只(并列时取封单最大)
    # 说明: 图片口径为"断板=前日空间龙跃出涨停池", 并列梯队时按今日是否断板反查,
    #       故这里保存整梯队 leader_pool 而不是单只
    market_leader = _pick_leader(rows)
    mx = max((r.get("lbc") or 1) for r in rows)
    pool = [{"name": r.get("n"), "code": str(r.get("c")), "lbc": r.get("lbc") or 1,
             "fund": r.get("fund") or 0, "amount": r.get("amount") or 0,
             "sector": r.get("hybk")}
            for r in rows if (r.get("lbc") or 1) == mx]
    pool.sort(key=lambda x: (-(x.get("amount") or 0), -(x.get("fund") or 0), x["code"]))
    brk = None
    prev_pool = (prev_record or {}).get("leader_pool")
    if not prev_pool:
        pl = (prev_record or {}).get("market_leader") or (prev_record or {}).get("leader")
        prev_pool = [pl] if pl else []
    if prev_pool:
        codes = {str(r.get("c")) for r in rows}
        for cand in prev_pool:
            if str(cand.get("code")) not in codes:
                brk = {"name": cand.get("name"), "code": str(cand.get("code")),
                       "prev_lbc": cand.get("lbc")}
                break
    leader = _pick_leader(rows, sector)
    if leader and (leader.get("lbc") or 1) < 2:
        leader = None                      # 板块内全为首板时不标"空间龙头"
    # 题材口径(2026-12-24): 行业口径会把同一条产业链切成多个行业, 这里用涨停原因标签并列展示;
    # 取不到(接口失败/无数据)则留空, 不影响行业口径任何字段
    try:
        sec_by = {str(r.get("c")): r.get("hybk") for r in rows}
        tag_theme = theme_tag.day_tags(dt, sec_by)
    except Exception:
        tag_theme = None
    return {
        "dt": dt,
        "sector": sector, "sector_zt": n, "sector_first": first.get(sector, 0),
        "total_zt": total_zt, "total_dt": total_dt, "prev_zt": prev_zt,
        "zt_chg": round(chg, 4) if chg is not None else None,
        "state": tags[0], "tags": tags,
        "shrink": shrink, "amt": amt, "prev_amt": prev_amt,
        "break": brk, "leader": leader, "market_leader": market_leader,
        "leader_pool": pool, "tag_theme": tag_theme,
        "breadth_up": truth.get("up"), "breadth_down": truth.get("down"),
        "sh_close": float(sh_bar.get("close")) if sh_bar else None,
        "sh_pct": None,
    }


# ================= 构建 =================
def build(days=DEFAULT_DAYS, refresh=False, save=True):
    """重建最近days个交易日的脉络并合并进缓存; 返回 {"days": [...], "asof":...}"""
    res = mkt_data.load() or mkt_data.build(verbose=False)
    bars = (res.get("index") or {}).get("上证指数") or []
    if not bars:
        print("[主线脉络] 上证指数日K不可用, 无法判定缩量")
    bar_by = {str(b["dt"])[:10]: b for b in bars}
    dts = [d for d in sorted(bar_by) if d][-days:]
    cache = _load()
    recs = cache.get("days") or {}
    for i, dt in enumerate(dts):
        rows = quotes.fetch_zt_pool_rows(dt)
        if not rows:
            continue
        prev = recs.get(dts[i - 1]) if i > 0 else None
        sh_bar = bar_by.get(dt)
        prev_bar = bar_by.get(dts[i - 1]) if i > 0 else None
        rec = _day_record(dt, rows, prev, sh_bar, prev_bar)
        if not rec:
            continue
        # 题材口径取数失败(接口异常/旧进程旧配置)时保留已算好的旧值, 不用 None 覆盖历史
        old = recs.get(dt) or {}
        if rec.get("tag_theme") is None and old.get("tag_theme"):
            rec["tag_theme"] = old["tag_theme"]
        if sh_bar and prev_bar and float(prev_bar.get("close") or 0) > 0:
            rec["sh_pct"] = round(float(sh_bar["close"]) / float(prev_bar["close"]) - 1, 4)
        recs[dt] = rec
    if save and recs:
        cache["days"] = recs
        cache["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _save(cache)
    out = [recs[d] for d in sorted(recs)]
    return {"asof": out[-1]["dt"] if out else "", "days": out,
            "updated": cache.get("updated", "")}


def load():
    """读取缓存(升序列表)"""
    c = _load()
    recs = c.get("days") or {}
    out = [recs[d] for d in sorted(recs)]
    return {"asof": out[-1]["dt"] if out else "",
            "days": out, "updated": c.get("updated", "")}


# ================= 自检 =================
_STATE_ICON = {"退潮": "▼", "逆势": "▲", "扩张": "▲", "常态": "·"}


def print_table(res, days=10):
    ds = res["days"][-days:]
    print(f"\n主线演变脉络 (asof={res.get('asof')}) "
          f"口径: 主线=当日涨停家数最多的行业(东财hybk)")
    for r in ds:
        brk = r.get("break") or {}
        ld = r.get("leader") or {}
        chg = r.get("zt_chg")
        head = f"{r['dt']}  {_STATE_ICON.get(r['state'], '·')}{r['state']}"
        if r.get("sh_pct") is not None:
            head += f"  上证{r['sh_pct'] * 100:+.2f}%"
        print("\n" + head)
        line = (f"   主线: {r['sector']} {r['sector_zt']}家 · 首板{r['sector_first']}"
                f"   | 全市场涨停{r['total_zt']} 跌停{r['total_dt']}")
        if chg is not None:
            line += f" 环比{chg * 100:+.0f}%"
        print(line)
        if r.get("tag_theme"):
            print("   题材: " + theme_tag.summary(r["tag_theme"], r.get("total_zt")))
        if brk:
            print(f"   断板: {brk.get('name')}({brk.get('code')}) 前日{brk.get('prev_lbc')}板")
        if ld:
            print(f"   空间龙头: {ld.get('name')}({ld.get('code')}) {ld.get('lbc')}板")


def main():
    ap = argparse.ArgumentParser(description="主线演变脉络自检")
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    res = build(days=max(a.days, DEFAULT_DAYS))
    print_table(res, a.days)
    print(f"\n缓存: {FILE}")


if __name__ == "__main__":
    main()
