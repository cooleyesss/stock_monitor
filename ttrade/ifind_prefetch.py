# -*- coding: utf-8 -*-
"""iFinD持仓盘前预取(2026-12-01 因子F数据源, 用户需求: t_plan生成时的重要参考)
=========================================================================
盘前(start.ps1 9:25链路)跑一次: 持仓股技术指标(MACD/KDJ/RSI/WR) + 主力资金流向
-> 解读为参考结论 -> data/ttrade/ifind_ref.json; tplan_gen 9:26 只读本地json(不外呼)。
失败/缺文件: tplan_gen 静默跳过因子F(不阻塞生成)。
口径: 技术指标截至昨日收盘(iFinD"最新"), 资金为最新交易日主力净流入。
"""
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "data", "ttrade", "ifind_ref.json")
SKILL = r"c:\Users\Administrator\.trae-cn\skills\ifind-finance-data-1.6.0"


def _call(server, tool, params):
    """经ifind技能脚本发起请求(技能根目录为工作目录)"""
    import subprocess
    code = (f"const {{call}} = require('./scripts/call-node.js');"
            f"call({server!r}, {tool!r}, {json.dumps(params)})"
            f".then(r => {{ process.stdout.write(JSON.stringify(r)); }})"
            f".catch(e => {{ console.error('ERR ' + e.message); process.exit(1); }});")
    p = subprocess.run(["node", "-e", code], cwd=SKILL, capture_output=True,
                       text=True, timeout=90)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "ifind call failed")
    return json.loads(p.stdout)


def _answer_tables(res):
    """MCP result -> answer表格文本列表"""
    txt = res["data"]["result"]["content"][0]["text"]
    return json.loads(txt)["data"]["answer"].split("\n\n")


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
        if len(c) < 8 or len(c[0].split(".")[0]) != 6:
            continue
        try:
            out[c[0][:6]] = {"rsi": float(c[cols["rsi"]]),
                             "kdj": float(c[cols["kdj"]]),
                             "wr": float(c[cols["wr"]]),
                             "diff": float(c[cols["diff"]]),
                             "dea": float(c[cols["dea"]]),
                             "hist": float(c[cols["hist"]])}
        except (KeyError, ValueError, IndexError):
            continue
    return out


def _parse_fund(table):
    """资金表 -> {code: 净流入万元}(表头含'亿元'则折算)"""
    lines = table.strip().splitlines()
    if len(lines) < 3:
        return {}
    header = lines[0]
    yi = "亿元" in header
    out = {}
    for ln in lines[2:]:
        c = [x.strip() for x in ln.strip("|").split("|")]
        if len(c) < 4 or len(c[0].split(".")[0]) != 6:
            continue
        try:
            v = float(c[3])
        except ValueError:
            continue
        out[c[0][:6]] = v * 10000 if yi else v
    return out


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
    names = list(pos.values())
    tech, fund = {}, {}
    for i in range(0, len(names), 4):          # 每批4只(并发上限友好)
        grp = names[i:i + 4]
        try:
            r1 = _call("stock", "get_stock_performance",
                       {"query": f"{'、'.join(grp)}的MACD、KDJ、RSI、威廉指标"})
            tech.update(_parse_tech(_answer_tables(r1)[0]))
        except Exception as e:
            print("[ifind预取] 技术指标批失败:", e)
        try:
            r2 = _call("stock", "get_stock_performance",
                       {"query": f"{'、'.join(grp)}的今日主力资金净流入"})
            for tb in _answer_tables(r2):
                fund.update(_parse_fund(tb))
        except Exception as e:
            print("[ifind预取] 资金批失败:", e)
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
