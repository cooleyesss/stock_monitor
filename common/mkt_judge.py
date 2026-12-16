# -*- coding: utf-8 -*-
"""大盘大方向判定(公共基础层, 2026-12-09 / 2026-12-10 修正取数层)
=====================================================================
定位: 在 common/mkt_data(取数) 之上给出**可计算的大方向结论**(偏多/偏空/震荡),
      供 ttrade(SVM/盘前计划/盘中/午盘) 与 quant 共用。
架构铁律: 判定口径沉在公共层单一来源, 业务子系统只读结论, 不各自造阈值。

数据源: common.mkt_data.load() 落盘序列(六指数日K/资金流/市场宽度)。
  2026-12-10 修正: 原先读 mkt_view.view(), 但该展示层输出结构随版本变动
  (index -> index_metrics), 导致判定在盘前返回 None; 现只依赖稳定的数据层。

口径说明(冻结, 不逐期调参防过拟合; 全部只用已收盘数据, 无未来函数):
  以「上证指数」为主轴, 叠加多指数一致性/资金流/市场宽度, 九项各计 ±1, 总分 [-9, +9]
  ① 上证收盘 vs MA20        +1 站上 / -1 跌破
  ② 上证 5日动量            >=+2% +1 / <=-2% -1
  ③ 上证 20日动量           >=+5% +1 / <=-5% -1
  ④ 六指数 5日动量一致性    >=4只为正 +1 / <=2只为正 -1
  ⑤ 指数主力净额            >0 +1 / <0 -1
  ⑥ 市场宽度 up_ratio       >=55% +1 / <=45% -1
  ⑦ 宽度 MA20上方占比       >=50% +1 / <=40% -1
  ⑧ 涨停/跌停比             >=2 +1 / <=0.5 -1
  ⑨ 20日新高/新低比         >=2 +1 / <=0.5 -1
  总分 >= +4 -> bull 偏多; <= -4 -> bear 偏空; 其余 -> range 震荡偏平衡
  宽度样本 n < mkt_data.BREADTH_MIN_N 时该组标注"样本偏窄"且不计分

失败处理: 数据缺失 -> 返回 None(调用方按"无大方向指导"降级), 绝不编造方向。
  不做盘中 build(会现拉全市场, 卡主循环); 仅用已落盘缓存。

用法:
  j = judge()                  # 用缓存最新日(盘前=截至昨收)
  j = judge(asof="2026-12-09") # 指定历史日(回放/重出日报)
返回 {"asof","direction","score","max_score","confidence","reasons",
      "guidance","caveats","breadth_n"}
自检: python -m common.mkt_judge [--date YYYY-MM-DD]
"""
import argparse

from common import mkt_data

DIR_CN = {"bull": "偏多", "bear": "偏空", "range": "震荡偏平衡"}

# 操作含义(供做T策略直接读取): 正T=先买后卖, 反T=先卖后买
GUIDANCE = {
    "bull": "今日偏正T(先买后卖), 反T仅在急拉兑现, 慎卖飞",
    "bear": "今日偏反T(先卖后买), 正T需等深跌企稳, 不接飞刀",
    "range": "今日震荡, 双向皆可, 以个股区间与急拉回落为主",
}

TH_BULL = 4        # 偏多总分阈值
TH_BEAR = -4       # 偏空总分阈值


def _f(x):
    """安全取数: 非数值返回None"""
    return float(x) if isinstance(x, (int, float)) else None


def _bars_norm(bars):
    """统一成按dt排序的 list, 便于取最后一根与回溯"""
    return sorted(bars, key=lambda b: str(b.get("dt"))[:10])


def _mom(bars, n):
    """n根前到最新一根的涨跌幅"""
    if len(bars) <= n:
        return None
    a = _f(bars[-1 - n].get("close"))
    z = _f(bars[-1].get("close"))
    if not a or a <= 0 or z is None:
        return None
    return z / a - 1


def _row_at(rows, asof):
    """在 [{dt,...}] 里取 dt==asof 的行"""
    for r in rows or []:
        if str(r.get("dt"))[:10] == asof:
            return r
    return {}


def judge(res=None, asof=None):
    """大盘大方向判定; 数据全缺返回 None(调用方降级为无指导)"""
    res = res if res is not None else mkt_data.load()
    if not res:
        return None
    asof = asof or res.get("asof")
    if not asof:
        return None
    idx_all = res.get("index") or {}

    def _until(name):
        return _bars_norm([b for b in (idx_all.get(name) or [])
                           if str(b.get("dt"))[:10] <= asof])

    shb = _until("上证指数")
    if len(shb) < 21:
        return None
    closes = [_f(b.get("close")) for b in shb[-20:]]
    if any(x is None for x in closes):
        return None
    sh = {"close": _f(shb[-1].get("close")), "ma20": sum(closes) / 20.0,
          "mom5": _mom(shb, 5), "mom20": _mom(shb, 20)}
    flow = _row_at(res.get("flow"), asof)
    b = _row_at(res.get("breadth"), asof)

    score, reasons, caveats = 0, [], []

    # ① 收盘 vs MA20
    ma20, c = sh["ma20"], sh["close"]
    if ma20 and c:
        if c > ma20:
            score += 1
            reasons.append(f"上证收{c:.2f}站上MA20({ma20:.2f})")
        else:
            score -= 1
            reasons.append(f"上证收{c:.2f}跌破MA20({ma20:.2f})")

    # ② 5日动量
    m5 = sh["mom5"]
    if m5 is not None:
        if m5 >= 0.02:
            score += 1
            reasons.append(f"上证5日{m5 * 100:+.1f}%走强")
        elif m5 <= -0.02:
            score -= 1
            reasons.append(f"上证5日{m5 * 100:+.1f}%走弱")

    # ③ 20日动量
    m20 = sh["mom20"]
    if m20 is not None:
        if m20 >= 0.05:
            score += 1
            reasons.append(f"上证20日{m20 * 100:+.1f}%中期向上")
        elif m20 <= -0.05:
            score -= 1
            reasons.append(f"上证20日{m20 * 100:+.1f}%中期向下")

    # ④ 六指数一致性
    m5s = [_mom(_until(name), 5) for name, _ in mkt_data.INDEXES]
    m5s = [x for x in m5s if x is not None]
    if len(m5s) >= 3:
        pos = sum(1 for x in m5s if x > 0)
        if pos >= max(4, len(m5s) - 1):
            score += 1
            reasons.append(f"{pos}/{len(m5s)}只宽基5日为正")
        elif pos <= 2:
            score -= 1
            reasons.append(f"{len(m5s) - pos}/{len(m5s)}只宽基5日为负")

    # ⑤ 主力资金
    main = _f(flow.get("main"))
    if main is not None:
        if main > 0:
            score += 1
            reasons.append(f"主力净流入{main / 1e8:+.1f}亿")
        elif main < 0:
            score -= 1
            reasons.append(f"主力净流出{main / 1e8:+.1f}亿")

    # ⑥⑦⑧⑨ 市场宽度与情绪
    narrow = bool(b.get("narrow"))
    n = b.get("n")
    if narrow:
        caveats.append(f"宽度样本偏窄({n}只), 广度/情绪项不计分")
    else:
        up = _f(b.get("up_ratio"))
        if up is not None:
            if up >= 0.55:
                score += 1
                reasons.append(f"上涨占比{up * 100:.0f}%")
            elif up <= 0.45:
                score -= 1
                reasons.append(f"上涨占比仅{up * 100:.0f}%")
        ma20r = _f(b.get("ma20_ratio"))
        if ma20r is not None:
            if ma20r >= 0.50:
                score += 1
                reasons.append(f"MA20上方{ma20r * 100:.0f}%")
            elif ma20r <= 0.40:
                score -= 1
                reasons.append(f"MA20上方仅{ma20r * 100:.0f}%")
        zt, dtc = _f(b.get("zt")), _f(b.get("dt_cnt"))
        if zt is not None and dtc is not None:
            ratio = zt / max(dtc, 1)
            if ratio >= 2:
                score += 1
                reasons.append(f"涨停{int(zt)}/跌停{int(dtc)} 情绪偏热")
            elif ratio <= 0.5:
                score -= 1
                reasons.append(f"涨停{int(zt)}/跌停{int(dtc)} 情绪偏冷")
        nh, nl = _f(b.get("nh20")), _f(b.get("nl20"))
        if nh is not None and nl is not None:
            ratio = nh / max(nl, 1)
            if ratio >= 2:
                score += 1
                reasons.append(f"20日新高{int(nh)}/新低{int(nl)} 结构偏强")
            elif ratio <= 0.5:
                score -= 1
                reasons.append(f"20日新高{int(nh)}/新低{int(nl)} 结构偏弱")

    direction = "bull" if score >= TH_BULL else ("bear" if score <= TH_BEAR else "range")
    max_score = 9
    return {
        "asof": asof,
        "direction": direction,
        "score": score,
        "max_score": max_score,
        "confidence": round(abs(score) / max_score, 2),
        "reasons": reasons,
        "guidance": GUIDANCE[direction],
        "caveats": caveats,
        "breadth_n": n,
    }


def brief(j=None):
    """一行摘要(推送/日志用): '大盘偏多(+5/9, 截至12-08): 理由…' """
    j = j if j is not None else judge()
    if not j:
        return "大盘大方向: 数据不足(无研判数据), 不做方向约束"
    s = (f"大盘{DIR_CN[j['direction']]}({j['score']:+d}/{j['max_score']}, "
         f"截至{j['asof']}): " + "; ".join(j["reasons"][:6]))
    if j["caveats"]:
        s += " [" + "; ".join(j["caveats"]) + "]"
    return s


def main():
    ap = argparse.ArgumentParser(description="大盘大方向判定自检")
    ap.add_argument("--date", help="asof 日期 YYYY-MM-DD, 默认缓存最新日")
    a = ap.parse_args()
    j = judge(asof=a.date)
    if not j:
        print("无数据: data/common/mkt_series.json 缺失或上证指数不可用")
        return
    print(f"asof={j['asof']} 方向={DIR_CN[j['direction']]} "
          f"得分={j['score']:+d}/{j['max_score']} 置信={j['confidence']}")
    print(f"指导: {j['guidance']}")
    print("依据:")
    for r in j["reasons"]:
        print(f"  · {r}")
    if j["caveats"]:
        print("口径提示: " + "; ".join(j["caveats"]))
    print(f"宽度样本n={j['breadth_n']}")


if __name__ == "__main__":
    main()
