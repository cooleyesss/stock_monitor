# -*- coding: utf-8 -*-
"""iFinD持仓盘前预取(2026-12-01 因子F数据源, 用户需求: t_plan生成时的重要参考)
=========================================================================
盘前(start.ps1 9:25链路)跑一次: 持仓股技术指标(MACD/KDJ/RSI/WR) + 主力资金流向
-> 解读为参考结论 -> data/ttrade/ifind_ref.json; tplan_gen 9:26 只读本地json(不外呼)。
失败/缺文件: tplan_gen 静默跳过因子F(不阻塞生成)。
口径: 技术指标截至昨日收盘(iFinD"最新"), 资金为最新交易日主力净流入。
取数走公共入口 common/ifind.py(技能目录由 config_common.IFIND_SKILL_DIR 配置), 本文件只做T侧解读。"""
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from common import ifind  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "data", "ttrade", "ifind_ref.json")


def _concl(t, fund):
    """单股参考结论(展示口径): 技术状态 + 资金状态 + T倾向建议"""
    tech, advice = [], []
    r, k, w = t["rsi"], t["kdj"], t["wr"]
    if r >= 85 or k >= 80 or w <= 20:
        tech.append("技术超买")
        advice.append("高抛优先防回调, 禁追涨, 回补等深回踩")
    elif r >= 70 or k >= 70:
        tech.append("技术偏强")
        advice.append("高抛积极/低吸谨慎")
    elif r <= 30 or k <= 20 or w >= 80:
        tech.append("技术超卖")
        advice.append("防反弹, 低吸高抛均衡")
    elif r <= 45 or k <= 35:
        tech.append("技术偏弱蓄势")
        advice.append("反T为主(反弹卖)")
    else:
        tech.append("技术中性")
        advice.append("低吸高抛均衡")
    if t["diff"] > t["dea"]:
        tech.append("MACD多头")
    else:
        tech.append("MACD空头")
    ftxt = ""
    if fund is not None:
        if fund >= 5000 * 10000:
            ftxt = f"主力大流入{fund / 1e8:.2f}亿"
            advice.append("资金流入正T可积极")
        elif fund >= 1000 * 10000:
            ftxt = f"主力流入{fund / 1e8:.2f}亿"
        elif fund <= -1000 * 10000:
            ftxt = f"主力流出{fund / 1e8:.2f}亿"
            advice.append("资金流出反弹兑现优先")
        else:
            ftxt = "资金中性"
    return {"tech": tech, "fund": ftxt, "advice": advice,
            "raw": {k2: round(v, 3) if isinstance(v, float) else v
                    for k2, v in t.items()} | {"fund_wan": round(fund or 0)}}


def main():
    from ttrade import state as tstate
    st = tstate.load_state()
    pos = {c: p["name"] for c, p in st.get("positions", {}).items()
           if p.get("shares", 0) > 0}
    if not pos:
        print("[ifind预取] 无持仓, 跳过")
        return
    if not ifind.available():
        print("[ifind预取] ifind未启用(config_common.IFIND_SKILL_DIR未配置), 跳过")
        return
    tech, fund = ifind.tech_indicators(pos.values()), ifind.fund_flow(pos.values())
    if not tech:
        print("[ifind预取] 技术指标全部获取失败")
    ref = {"date": datetime.date.today().strftime("%Y-%m-%d"), "stocks": {}}
    for c, nm in pos.items():
        t = tech.get(c)
        if t:
            ref["stocks"][c] = {"name": nm} | _concl(t, fund.get(c))
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(ref, f, ensure_ascii=False, indent=1)
    print(f"[ifind预取] {len(ref['stocks'])}/{len(pos)}只 -> {OUT}")


if __name__ == "__main__":
    main()
