# -*- coding: utf-8 -*-
"""量化复盘日报文案(逐字迁自quant/engine.py): 账户概况/持仓明细/成交/操作计划/选股/观察池/市场环境
+ build_report 组装; 看板页面见 quant/dashboard.py
"""
import config_quant as config
from common import notify
from common import quotes
from common import market
from common import succession
from core import adaptive
from quant import dashboard
from quant import estim
from quant.strategies.pool import _pool_cool
from quant.strategies.base import _is_hot

# 动作标签与颜色: act -> (日报用中文标签, 颜色)
_ACT_LABEL = {"SELL": ("🔴卖出", config.C_GREEN),
              "BUY_TREND": ("🟢趋势买入", config.C_RED),
              "BUY_SCALP": ("🟢超跌买入", config.C_RED),
              "BUY_ADD": ("🟢分批加仓", config.C_RED)}


def _sig_cell(acct):
    p = acct.get("pending")
    if not p:
        return notify.colored("持有" if acct["sh"] > 0 else "观望", config.C_GRAY)
    label, color = _ACT_LABEL.get(p["act"], (p["act"], config.C_GRAY))
    if p["act"] == "BUY_SCALP" and p.get("reason") == "冰点左侧":
        label = "🟢冰点买入"                    # v2.2规则A(同为scalp腿, 标签区分)
    txt = label
    if p["act"] == "BUY_SCALP" and p.get("need") is not None and not p.get("o_checked"):
        txt += f"(开盘≥{p['need']:.2f}确认)"
    return notify.colored(txt, color) + f" {p.get('reason', '')}"


def _rebal_info(state, cal, rep_date):
    """智能选股调仓节奏信息(日报/看板非调仓日说明 + 持仓计划末尾复用)
    返回: pick_enabled / 调仓间隔 / 上次调仓日 / 距下次交易日数 / 选股池现金 / 冷却天数
          / 在管持股数与上下限(2026-10-30弹性调仓: 低于下限提前补仓, 达上限封顶)"""
    lr = state.get("last_rebal")
    left_rb = None
    if cal and lr in cal and rep_date in cal:
        left_rb = config.PICK_REBAL - (cal.index(rep_date) - cal.index(lr))
        if left_rb < 0:
            left_rb = 0
    n_hold = sum(1 for a in state["accounts"].values()
                 if a["sh"] > 0 or a.get("pending") or a["cash"] > 0)
    return {"pick_enabled": config.PICK_ENABLED,
            "rebal_interval": config.PICK_REBAL,
            "last_rebal": lr or "",
            "days_left": left_rb,
            "pool_cash": state.get("pool_cash", 0.0),
            "cooldown": config.PICK_COOLDOWN,
            "n_hold": n_hold,
            "min_hold": config.PICK_MIN_HOLD,
            "max_hold": config.PICK_MAX_HOLD}


def _money(x):
    return f"{x / 10000:.2f}万" if abs(x) >= 10000 else f"{x:,.0f}元"


def _br(*parts):
    """多段文本换行拼接(2026-11-21格式改造: 弃用';'堆叠, 每段独立成行)"""
    return "<br>".join(p for p in parts if p)


def _kind_badge(kind):
    """出场线图标徽章: 💰止盈(红) / 🛑止损·破位(绿), 邮件与dashboard通用"""
    if "止盈" in kind:
        return "💰 " + notify.colored(notify.bold(kind), config.C_RED)
    if "止损" in kind or "破位" in kind:
        return "🛑 " + notify.colored(notify.bold(kind), config.C_GREEN)
    return kind


def _tier_table_html(ep):
    """阶梯止盈分档明细(嵌套表, 日报邮件与dashboard共用同一份plans行, 2026-11-21)
    含距现价列: 触发线相对最新收盘还差多少(非当前档按升档进入价估算, 标≈)"""
    sh, close = ep["sh"], ep.get("close") or 0
    heads = ["浮盈档", "回撤带宽", "升档条件(收盘)", "触发线", "距现价", "卖出",
             "约回笼(费前)"]
    h = ("<table style='border-collapse:collapse;margin:2px 0;'><tr>"
         + "".join(f"<th style='border:1px solid #8a94a6;background:#3f4a5a;color:#fff;"
                   f"padding:2px 6px;font-size:11px;white-space:nowrap;'>{t}</th>"
                   for t in heads) + "</tr>")
    for t in ep["tiers"]:
        dp = (f"{'≈' if t['est'] else ''}{(t['line'] / close - 1) * 100:+.1f}%"
              if close > 0 else "-")
        cells = ["💰 " + t["band"].replace("<", "&lt;") + ("·当前" if t["cur"] else ""),
                 f"{t['bw'] * 100:.0f}%",
                 (f"≥{t['enter']:.2f}" if t["enter"] else "默认档"),
                 f"{'≈' if t['est'] else ''}{t['line']:.2f}",
                 dp,
                 f"{sh}股(全清)", _money(sh * t["line"])]
        if t["cur"]:
            cells = [notify.colored(notify.bold(c), config.C_RED) for c in cells]
        h += ("<tr>" + "".join(
            f"<td style='border:1px solid #8a94a6;padding:2px 6px;font-size:11px;"
            f"white-space:nowrap;'>{c}</td>" for c in cells) + "</tr>")
    h += "</table>"
    h += notify.colored(_br("· 触发线随持仓最高收盘上移",
                            "· 非当前档按升档进入价估算(标≈)",
                            "· 升档带宽放宽 = 让利润奔跑",
                            "· 任一价触发均为一次性全清"), config.C_GRAY)
    return h


def _exit_card_html(nm, ep):
    """持仓股出场计划卡(2026-11-21排版重构: 弃用7列大表多行, 一股一卡)
    卡=标题行(持股/成本/现价/浮盈) + 出场线小表(含距现价) + 公式脚注 + 阶梯止盈分档表;
    全内联样式, 日报邮件与dashboard渲染完全一致"""
    sh, close = ep["sh"], ep["close"]
    accent = config.C_RED if ep["pf"] >= 0 else config.C_GREEN
    head = (notify.bold(nm)
            + notify.colored(f" ⚪持有 {sh:,}股 · 成本{ep['entry']:.2f}"
                             f" · 现价{close:.2f} · 浮盈{ep['pf'] * 100:+.1f}%",
                             config.C_GRAY))
    heads = ["出场线", "触发价", "距现价", "触发卖出", "约回笼"]
    h = (f"<div style='border:1px solid #8a94a6;border-left:4px solid {accent};"
         f"border-radius:6px;padding:8px 10px;margin:8px 0;font-size:12px;'>"
         f"<div style='margin-bottom:6px;'>{head}</div>"
         f"<table style='border-collapse:collapse;'><tr>"
         + "".join(f"<th style='border:1px solid #8a94a6;background:#3f4a5a;color:#fff;"
                   f"padding:3px 8px;font-size:11px;white-space:nowrap;'>{t}</th>"
                   for t in heads) + "</tr>")
    for l in ep["lines"]:
        pr = l.get("price")
        dp = f"{(pr / close - 1) * 100:+.1f}%" if pr and close > 0 else "-"
        h += ("<tr>" + "".join(
            f"<td style='border:1px solid #8a94a6;padding:3px 8px;font-size:11px;"
            f"white-space:nowrap;'>{c}</td>" for c in [
                _kind_badge(l["kind"]),
                notify.colored(notify.bold(f"{pr:.2f}"), config.C_GREEN) if pr else "-",
                dp,
                f"{sh:,}股(全清)" if pr else "-",
                _money(sh * pr) if pr else "-"]) + "</tr>")
    h += "</table>"
    h += notify.colored(_br(
        "⚠ 收盘跌破任一触发价 → 次日开盘全清（三线同时在场, 先到先卖）",
        "· 未破线继续持有, 触发线随最高收盘上移",
        *[f"· {l['kind']}: {l['note']}" for l in ep["lines"]]), config.C_GRAY)
    if ep["tiers"]:
        h += "<div style='margin:4px 0;'>" + _tier_table_html(ep) + "</div>"
    h += "</div>"
    return h


def _build_plans(state, bars_map, cal, rep_date):
    """每只股票日后操作计划(日报"本次成交"节之后展示)
    2026-11-21排版重构(用户反馈7列大表排版乱): 返回{"cards","rows"}
      cards: 持仓股各一张出场计划卡(_exit_card_html, 卡内出场线小表+公式脚注+分档表)
      rows : 简单行(挂单/超跌腿/行情缺失/买入/候选/冷却/选股池资金), 仍走7列表格
    空仓: 冷却中的已清仓标的合并一行; 末尾附选股池现金与调仓倒计时"""
    rows, cards, cool_names = [], [], []
    last_sell = state.get("last_sell", {})
    for code in sorted(state["accounts"]):
        a = state["accounts"][code]
        nm = f"{a['name']}({code})"
        if a.get("src") == "手动":
            nm += " [手动]"
        elif a.get("pool"):
            nm += " [选股]"
        p = a.get("pending")
        if a["sh"] > 0:
            if p and p["act"] == "SELL":
                rows.append([nm, notify.colored("🔴卖出", config.C_GREEN),
                             "已挂卖出单", "明日开盘价", f"{a['sh']}股(全部)", "按开盘价成交",
                             _br(p.get('reason', ''),
                                 "回款留存本子账户",
                                 "调仓日归集入选股池")])
                continue
            if p and p["act"] == "BUY_ADD":
                rows.append([nm, notify.colored("🟢加仓", config.C_RED),
                             "补足仓位", "明日开盘价", "按待加仓额度",
                             f"约{a.get('add', 0):,.0f}元",
                             _br("首笔后收盘站上MA5确认",
                                 "跌破MA10仍按趋势腿离场")])
                continue
            bars = bars_map.get(code)
            ep = adaptive.build_exit_plan(a, bars)
            if ep:
                cards.append(_exit_card_html(nm, ep))
                continue
            if not a.get("sh_tr", True):
                cond = _br("💰 反弹至布林中轨 → 止盈全清",
                           f"🛑 收盘跌破信号低点{a.get('sig_low', 0):.2f} → 止损全清",
                           "⏰ 持仓满8日 → 超时离场")
                rows.append([nm, notify.colored("⚪持有", config.C_GRAY),
                             "超跌腿出场", "-", f"{a['sh']}股(全清)", "-", cond])
                continue
            miss = ("吊灯线(22日最高收盘-2×ATR)"
                    if config.PICK_V6_EN and config.PICK_V6_EXIT == "chand" else "MA10")
            rows.append([nm, notify.colored("⚪持有", config.C_GRAY), "🛑 趋势破位离场",
                         "-", f"{a['sh']}股(全清)", "-",
                         _br(f"收盘跌破{miss} → 次日开盘离场",
                             "· 行情缺失, 未能计算临界价")])
        elif p and p["act"].startswith("BUY"):
            if p["act"] == "BUY_SCALP" and p.get("need") and not p.get("o_checked"):
                txt = f"明日开盘≥{p['need']:.2f}确认才买入，否则信号取消"
            else:
                txt = "明日开盘按子账户资金买入"
            rows.append([nm, notify.colored("🟢买入", config.C_RED), "开仓",
                         "明日开盘价", "-", f"可用{a['cash']:,.0f}元",
                         f"{txt}（{p.get('reason', '')}）"])
        elif a.get("pool") and a["cash"] > 0:
            # 共振模式候选: 已分配资金等v2.2信号择机入场
            rows.append([nm, notify.colored("⏳候选", config.C_GRAY), "等待入场信号",
                         "-", "-", f"已分配{a['cash']:,.2f}元",
                         _br("等待v2.2信号（趋势站上/超跌/冰点左侧）择机入场",
                             "下个调仓日仍无信号则资金回收重选")])
        elif code in last_sell:
            sd = last_sell[code]
            left = (config.PICK_COOLDOWN - (cal.index(rep_date) - cal.index(sd))
                    if cal and sd in cal and rep_date in cal else None)
            cool_names.append(a["name"] + (f"(剩{left}日)" if left and left > 0 else ""))
    if cool_names and config.PICK_COOLDOWN > 0:    # 冷却已取消(2026-12-02)则不显示
        rows.append([notify.colored("已清仓标的", config.C_GRAY),
                     notify.colored("⏸冷却", config.C_GRAY), "禁止买回", "-", "-", "-",
                     _br("、".join(cool_names),
                         f"卖出后{config.PICK_COOLDOWN}个交易日内禁止买回(特别好机会可豁免)",
                         "回款已在调仓日归集或待归集")])
    lr = state.get("last_rebal")
    n_hold = sum(1 for a in state["accounts"].values()
                 if a["sh"] > 0 or a.get("pending") or a["cash"] > 0)
    if cal and lr in cal and rep_date in cal:
        left_rb = config.PICK_REBAL - (cal.index(rep_date) - cal.index(lr))
        if n_hold < config.PICK_MIN_HOLD:
            rb_txt = (f"持股{n_hold}只低于下限{config.PICK_MIN_HOLD}, "
                      f"下个交易日收盘后提前调仓补足(不等满{config.PICK_REBAL}日)")
        elif config.PICK_REBAL <= 1:
            rb_txt = "调仓日冷却已取消(2026-12-02), 每日收盘均可调仓"
        else:
            rb_txt = f"距下次调仓约{max(left_rb, 0)}个交易日"
    else:
        rb_txt = "调仓日期待定"
    pool_notes = [rb_txt,
                  f"常规每{config.PICK_REBAL}个交易日一次 · 持股目标"
                  f"{config.PICK_MIN_HOLD}~{config.PICK_MAX_HOLD}只 · 达上限封顶"]
    if config.PICK_HOT_EN:
        th = (f"多因子分≥{config.PICK_HOT_V6_SCORE:.1f}" if config.PICK_V6_EN
              else f"20日动量≥{config.PICK_HOT_MOM * 100:.0f}%")
        pool_notes.append(f"🔥 候选池特别好机会({th})可忽略调仓日与冷却期临时建仓")
    if config.PICK_V6_EN:
        pool_notes.append("🚦 大盘门控: 上证收盘<MA20时暂停新开仓")
    rows.append([notify.colored("选股池", config.C_GRAY),
                 notify.colored("💰资金", config.C_GRAY), "调仓与建仓", "-", "-",
                 f"现金{state.get('pool_cash', 0.0):,.2f}元",
                 _br(*pool_notes)])
    return {"cards": cards, "rows": rows}


def _sel_section_v6(sel, state):
    """日报"智能选股·v6多因子"节(2026-11-04回测重构): 门控状态+候选因子表+剔除统计"""
    body = notify.sec(f"智能选股·v6多因子({sel['rep_date']} 调仓"
                      + (f"·{sel['trig_txt']}" if sel.get("trig_txt") else "") + ")")
    if sel.get("gate_txt"):
        ok = sel.get("gate_ok", True)
        body += notify.colored(
            f"大盘门控: {sel['gate_txt']} → "
            + ("✅放行新开仓" if ok else "⛔暂停新开仓(持仓退出不受影响)"),
            config.C_RED if ok else config.C_GREEN)
    if sel.get("note"):
        body += " " + notify.colored(sel["note"], config.C_GRAY)
    rows = []
    for p in sel["passing"][:6]:
        inv = next((x for x in sel["invested"] if x["code"] == p["code"]), None)
        sc = (f"{p['score']:+.2f}" if p.get("score") is not None else "-")
        rows.append([f"{p['name']}({p['code']})",
                     notify.colored(sc, config.C_RED),
                     f"{p.get('m120', 0) * 100:+.0f}%",
                     f"{p['mom'] * 100:+.1f}%",
                     f"{p.get('bias', 0) * 100:+.1f}%",
                     f"{p.get('vol20', 0) * 100:.1f}%",
                     f"{p['close']:.3f}",
                     notify.colored(f"入池 {inv['alloc']:,.0f}元", config.C_RED)
                     if inv else notify.colored("候选", config.C_GRAY)])
    if rows:
        body += notify.table(["候选股票", "多因子分", "中期动量120日", "20日涨幅",
                              "乖离MA20", "波动率", "现价", "处理"], rows)
    else:
        body += notify.colored("无通过v6门槛的候选", config.C_GRAY)
    for p in sel["passing"][:6]:
        if p.get("reason"):
            body += notify.colored(f"{p['name']}: {p['reason']}", config.C_GRAY)
    sk = sel["skip"]
    _univ_cn = ("概念板成分股" if getattr(config, "UNIV_MODE", "industry") == "concept"
                else "行业板成分股")
    body += notify.colored(
        f"候选{sel['cand_n']}只({sel.get('board_n', 0)}个{_univ_cn}) | "
        f"无权限{sk.get(config.PICK_EXCLUDE_NAME, 0)} ST{sk.get('ST', 0)} "
        f"日K不足{sk.get('日K不足', 0)} 低价{sk.get('低价', 0)} "
        f"流动性不足{sk.get('流动性不足', 0)} 行情失败{sk.get('行情失败', 0)} "
        f"门槛未达{sk.get('门槛未达', 0)} 冷却中{sk.get('冷却中', 0)} | "
        f"门槛=趋势内回调(收盘>MA20/60且MA20上行, 120日跳段动量≥0, 乖离≤15%, "
        f"5日≤6%, 20日≤45%) | 打分=0.5×中期动量+1×短期反转+1×低波+0.5×回踩乖离 | "
        + (f"冷却{config.PICK_COOLDOWN}日禁再买(特别好机会"
           f"(分≥{config.PICK_HOT_V6_SCORE:.1f})可豁免) | "
           if config.PICK_COOLDOWN > 0 else
           "卖出后可立即再买(冷却已取消2026-12-02) | ")
        + f"选股池现金{state.get('pool_cash', 0.0):,.2f}元", config.C_GRAY)
    return body


def _mainline_section(res):
    """日报"市场主线"节(2026-12-03): 判定结果来自 common/theme.py(收盘后计算)"""
    body = notify.sec("市场主线")
    if not res:
        return body + notify.colored("主线判定不可用(本次未能计算)", config.C_GRAY)
    if not res.get("confirmed"):
        tops = "、".join(f"{r['name']}(20日{r['r20'] * 100:+.0f}%)" for r in res["top"][:3])
        return (body + notify.colored(f"主线未确认(居前方向持续性不足): {tops or '无'}", config.C_GRAY)
                + notify.colored(_mainline_note(res), config.C_GRAY))
    names = "、".join(r["name"] for r in res["main"])
    body += notify.colored(notify.bold(
        f"主线已确认[{res['theme']}]: {names}"), config.C_RED)
    body += notify.colored(f"该方向自{res['since']}起持续居前", config.C_GRAY)
    body += notify.table(
        ["主线板块", "类型", "5日", "20日", "60日", "成交额占池"],
        [[r["name"], r["kind"], f"{r['r5'] * 100:+.1f}%", f"{r['r20'] * 100:+.1f}%",
          f"{r['r60'] * 100:+.1f}%", f"{r['share'] * 100:.1f}%"] for r in res["main"]])
    if config.THEME_PICK_EN:
        body += notify.colored(
            f"选股规则: 过门槛候选中主线内标的优先(主线成分股{len(res.get('members') or [])}只), "
            "门槛/打分/大盘门控不变", config.C_GRAY)
    return body + notify.colored(_mainline_note(res), config.C_GRAY)


def _succ_section(st):
    """日报"主线承接"节: 结果来自 common/succession.py(14:45判定, 与ttrade共用)"""
    body = notify.sec("主线承接")
    if not st:
        return body + notify.colored("承接判定不可用(今日14:45未计算)", config.C_GRAY)
    r = st.get("result") or {}
    o = st.get("old") or {}
    state = ("旧龙衰竭(龙头%s/板块%s), 承接板块%s" % (
        "是" if r.get("dragon_weak") else "否", "是" if r.get("sec_weak") else "否",
        (r.get("leader") or {}).get("sec") or "待定")) if r.get("exhaust") else "无切换"
    body += notify.colored(f"{st['date']} 14:45判定: 龙头切换{'是' if r.get('switch') else '否'}; {state}",
                           config.C_RED if r.get("switch") else config.C_GRAY)
    body += notify.colored(f"当前旧龙: {o.get('name', '无')}({o.get('sec', '')} {o.get('lb', 0)}板)"
                           + (f" {r['note']}" if r.get("note") else ""), config.C_GRAY)
    rows = []
    for role, label in (("leader", "新龙头"), ("mid", "中军")):
        x = r.get(role)
        if x:
            rows.append([label, x["name"], f"{x['lb']}板", x["sec"],
                         "%.1f亿" % ((x["amount"] or 0) / 1e8)])
    if r.get("lead"):
        rows += [["领涨板块", x["sec"], f"涨停{x['zt']}", "", "板块%+.2f%%" % (x["pct"] * 100)
                  if x.get("pct") is not None else ""] for x in r["lead"]]
    if rows:
        body += notify.table(["角色", "名称", "连板", "行业", "成交额/板块涨幅"], rows)
    p = [e for e in (st.get("pool") or {}).values() if e["enter_date"] != st["date"]]
    if p:
        p.sort(key=lambda e: e["enter_date"])
        body += notify.colored("承接池跟踪(入池日收盘起逐日涨跌, 共%d只, 前12只):" % len(p), config.C_GRAY)
        body += notify.table(
            ["标的", "角色", "入池日", "逐日"],
            [[e["name"], e["role"], e["enter_date"][5:],
              " ".join("%+.1f" % (v * 100) if v is not None else "n/a" for v in e["days"])] for e in p[:12]])
    return body


def _mainline_note(res):
    return (f"判定日{res['date']}; 板块序列由成交额榜个股日K自建(等权涨幅+成交额合计), "
            "当日居前=综合分(5/20/60日涨幅+成交额占比变化)前3; 阈值为经验值, 未经回测")


def _sel_section(sel, state):
    """日报"智能选股"节(兼容旧动量模式/短线共振模式/v6多因子模式)"""
    if not sel:
        return notify.sec("智能选股") + notify.colored(
            "本轮非调仓日或选股未启用(PICK_ENABLED)", config.C_GRAY)
    return _sel_section_v6(sel, state)


def _zbar_html(z, half=30, vmax=2.5, h=9):
    """z-score双侧图形条(邮件HTML安全, 仿图片'候选评分总览'):
    中心线左负(绿)右正(红), |z|超vmax截断; z缺失画空条"""
    z = 0.0 if z is None else max(-vmax, min(vmax, z))
    pct = z / vmax
    neg = int(round(half * -pct)) if pct < 0 else 0
    pos = int(round(half * pct)) if pct > 0 else 0

    def _td(bg, w):
        return (f"<td bgcolor='{bg}' width='{w}' height='{h}' "
                f"style='font-size:0;line-height:{h}px'></td>")

    return ("<table cellspacing='0' cellpadding='0' "
            "style='border-collapse:collapse;display:inline-block;"
            "vertical-align:middle'><tr>"
            + _td("#eaf3ea", half - neg) + _td("#00a800", neg)
            + _td("#666666", 1) + _td("#e60000", pos)
            + _td("#f7e8e8", half - pos) + "</tr></table>")


def _zcell(z):
    """主表z分单元格: 红=正贡献 绿=负贡献 灰=中性/缺失"""
    if z is None:
        return notify.colored("-", config.C_GRAY)
    c = (config.C_RED if z > 0.05 else
         config.C_GREEN if z < -0.05 else config.C_GRAY)
    return notify.colored(f"{z:+.2f}", c)


def _v6_pos_tag(e):
    """位置档位标签(仿图片): 按收盘距MA20乖离分档"""
    b = e.get("bias")
    if b is None:
        return ""
    if b <= 0.05:
        return "[回踩确认]"
    return "[中位]" if b <= 0.10 else "[近新高]"


# 打分明细行: (候选原始值键, 因子名, 权重键, 原始值格式); 键与picker._zscore_v6_core/_zscore_v6一致
_V4_FACTS = (("m120", "中期动量", "mom", "{:.2%}"),
             ("mom20", "短期反转", "rev", "{:.2%}"),
             ("vol20", "低波动", "vol", "{:.2%}"),
             ("bias", "回踩位置", "pull", "{:.2%}"),
             ("vr", "量比", "vr", "{:.2f}"))
_V5_FACTS = _V4_FACTS + (("brank", "行业分位", "brank", "{:.0%}"),)   # 分位取整(lab/v5_smoke口径)


def _scorecard(e):
    """单候选逐因子打分明细表(仿图片'候选评分总览'):
    原始值 + z分图形条 + 截面z分 + 权重 + 贡献分, 合计=综合分
    v6打分开启时六因子(+行业分位brank), 否则v6五因子(归档口径)"""
    v5s = config.PICK_V6_INFO_EN and config.PICK_V6_SCORE_EN
    w = config.PICK_V6_SCORE_W if v5s else config.PICK_V6_W
    rows = []
    for fk, fn, wk, fmt in (_V5_FACTS if v5s else _V4_FACTS):
        raw, z = e.get(fk), e.get("z_" + fk)
        raw_txt = fmt.format(raw) if raw is not None else "-"
        wt = w.get(wk, 0.0)
        if z is None:
            zc, cc = notify.colored("-", config.C_GRAY), "-"
        else:
            zc = _zcell(z)
            cc = notify.colored(f"{wt * z:+.2f}",
                                config.C_RED if wt * z > 0 else config.C_GREEN)
        rows.append([fn, raw_txt, _zbar_html(z), zc, f"{wt:g}", cc])
    total = e.get("score")
    rows.append([notify.bold("综合分"), "", "", "", "",
                 notify.bold(f"{total:+.2f}") if total is not None else "-"])
    return notify.table(["因子", "原始值", "评分图形", "截面z分", "权重", "贡献分"],
                        rows)


def _tag_str(e):
    """入选策略标签(最多3个): 有分数的按分数降序, 无分数的(主线承接)排最后; 超出追加+N"""
    tags = list(e.get("tags") or [])
    if not tags:
        return "-"
    sc = sorted([t for t in tags if t.get("s") is not None], key=lambda t: -t["s"])
    ns = [t for t in tags if t.get("s") is None]
    ordered = sc + ns
    out = [f"{t['n']}({t['s']:+.2f})" if t.get("s") is not None else t["n"]
           for t in ordered[:3]]
    if len(ordered) > 3:
        out.append("+%d" % (len(ordered) - 3))
    return "/".join(out)


def _pool_section(obs, state, cal, rep_date, menv=None):
    """日报"候选观察池"节(用户规则②③: 每日扫描累积入池, 每日给出池内择优,
    调仓日按池内择优实际建仓; 排序方向看连板行情)
    v6估算层(2026-11-19): 主表新增当日情况/支撑压力/入池涨跌列, 择优Top3附入仓时机;
    PICK_V6_INFO_EN=False时回纯v6基础展示口径(位置标签挂名称, 无价位/时机)"""
    snap, obs_best, zt_on = obs[0], obs[1], obs[2]
    v5 = config.PICK_V6_INFO_EN
    v5s = v5 and config.PICK_V6_SCORE_EN   # v6打分(brank第六因子)开启
    gate_open = True                       # v6门控状态(从menv大盘快照推, 缺失fail-open)
    if v5 and config.PICK_V6_EN and config.PICK_V6_GATE_MA and menv:
        ix = menv.get("idx") or {}
        if ix.get("ma20") and ix.get("close"):
            gate_open = ix["close"] > ix["ma20"]
    body = notify.sec("候选观察池(每日累积 · 调仓日择优建仓)")
    if not snap:
        return body + notify.colored(
            "今日扫描无过门槛候选(池子为空); 保鲜期%d个交易日, 超龄自动出池"
            % config.PICK_POOL_KEEP, config.C_GRAY)
    held = {c for c, a in state["accounts"].items() if a["sh"] > 0}
    v3 = config.PICK_V6_EN
    rows = []
    for e in snap[:12]:
        nm = f"{e['name']}({e['code']})"
        if v3 and e.get("score") is not None and not v5:
            nm += notify.colored(_v6_pos_tag(e), config.C_GRAY)   # v6归档口径
        if e["code"] in held:
            nm += notify.colored(" [已持仓]", config.C_GRAY)
        if _pool_cool(state, e["code"], cal, rep_date):
            hot_tag = "⭐豁免" if _is_hot(e) else "冷却"
            nm += notify.colored(f" [{hot_tag}]", config.C_GRAY)
        if e.get("extreme"):
            nm += notify.colored(" ⚠连板极端", config.C_ORANGE)
        if e.get("in_main"):
            nm += notify.colored(" ★主线", config.C_RED)
        days = (cal.index(rep_date) - cal.index(e["first_date"])
                if cal and e["first_date"] in cal and rep_date in cal else None)
        sc = (notify.colored(f"{e['score']:+.2f}", config.C_RED)
              if v3 and e.get("score") is not None
              else notify.colored(f"{e['mom'] * 100:+.1f}%", config.C_RED))
        r = [nm, e.get("board_disp")
             or f"{e['board_kind_cn']}·{e['board_name']}", sc, _tag_str(e)]
        if v3:
            r += [_zcell(e.get("z_" + k)) for k in
                  (("m120", "mom20", "vol20", "bias", "vr", "brank") if v5s
                   else ("m120", "mom20", "vol20", "bias", "vr"))]
        r += [f"{e['close']:.3f}"]
        if v5:
            # 当日情况列(仿图片位置列): 位置档位+当日涨跌+量能状态
            bits = []
            st = estim.pos_state(e)
            if st:
                bits.append(f"[{st}]")
            pc = e.get("pct_chg")
            if pc is not None:
                bits.append(notify.colored(
                    f"{pc:+.1%}", config.C_RED if pc > 0 else config.C_GREEN))
            vs = estim.vol_state(e)
            if vs:
                bits.append(vs)
            r.append(" ".join(bits) or "-")
            # 支撑/压力列: 绿支撑(MA20) 红压力(20日高)
            sup1, res1 = e.get("sup1"), e.get("res1")
            r.append((notify.colored(f"{sup1:.2f}", config.C_GREEN) if sup1
                      else notify.colored("-", config.C_GRAY))
                     + "/"
                     + (notify.colored(f"{res1:.2f}", config.C_RED) if res1
                        else notify.colored("-", config.C_GRAY)))
            # 入池涨跌列: 入池首日收盘 -> 最近刷新日收盘(旧条目无first_close显示-)
            fc = e.get("first_close")
            cum = (e["close"] / fc - 1) if fc else None
            cum_txt = (notify.colored(f"{cum:+.1%}",
                                      config.C_RED if cum > 0 else config.C_GREEN)
                       if cum is not None else "-")
            r.append(f"{days}日 {cum_txt}" if days is not None else cum_txt)
        else:
            r += [f"{days}日" if days is not None else "-"]
        r += [str(e["hits"])]
        rows.append(r)
    heads = (["候选(按多因子分)", "所属板块", "综合分", "入选策略", "动量z", "反转z", "低波z",
              "回踩z", "量比z", "行业z", "现价", "当日情况", "支撑/压力", "入池涨跌",
              "上榜"] if v3 and v5 and v5s else
             ["候选(按多因子分)", "所属板块", "综合分", "入选策略", "动量z", "反转z", "低波z",
              "回踩z", "量比z", "现价", "当日情况", "支撑/压力", "入池涨跌", "上榜"]
             if v3 and v5 else
             ["候选(按多因子分)", "所属板块", "综合分", "入选策略", "动量z", "反转z", "低波z",
              "回踩z", "量比z", "现价", "入池", "上榜"] if v3 else
             ["候选(按动量)", "所属板块", "动量", "入选策略", "现价", "入池", "上榜"])
    body += notify.table(heads, rows)
    if len(snap) > 12:
        body += notify.colored(f"(仅展示池内Top12, 另有{len(snap) - 12}只候选)",
                               config.C_GRAY)
    if obs_best:
        txt = "、".join(f"{e['name']}({e['score']:+.2f})" if v3 and e.get("score") is not None
                        else f"{e['name']}({e['mom'] * 100:+.1f}%)" for e in obs_best)
    else:
        txt = "无(池内候选均在持仓/冷却中)"
    body += notify.colored(f"当前池内择优(调仓日按此实际建仓): {txt}", config.C_RED)
    if v3:
        for i, e in enumerate(obs_best[:3], 1):
            if e.get("score") is None or e.get("z_vr") is None:
                if e.get("reason"):
                    body += notify.colored(f"{e['name']}: {e['reason']}",
                                           config.C_GRAY)
                continue
            body += (notify.colored(f"#{i} {e['name']}({e['code']}) ",
                                    config.C_RED)
                     + notify.colored(f"综合分{e['score']:+.2f}", config.C_GRAY)
                     + notify.colored(_v6_pos_tag(e) or "-", config.C_GRAY)
                     + notify.colored(f" · {e.get('reason', '')}",
                                      config.C_GRAY))
            body += _scorecard(e)
            if v5:
                plan = estim.entry_plan(e, gate_open=gate_open)
                if plan:
                    body += notify.colored(f"入仓时机(v6·信息层): {plan}",
                                           config.C_ORANGE)
        if v5s:
            _w = config.PICK_V6_SCORE_W
            body += notify.colored(
                "评分口径: v6六因子分=Σ(权重×截面z分)=v6内核五因子+行业分位, "
                f"权重 中期动量{_w['mom']:g}/短期反转{_w['rev']:g}/"
                f"低波动{_w['vol']:g}/回踩位置{_w['pull']:g}/量比{_w['vr']:g}/"
                f"行业分位{_w['brank']:g}"
                "(brank=板块20日动量均值在全市场板块中的分位, 2026-11-19采纳)"
                "; 评分图形=截面z分(中心线左负右红正, ±2.5截断); "
                "极端标的沉底, 只认当日扫描快照; "
                f"保鲜期{config.PICK_POOL_KEEP}个交易日, 超龄自动出池"
                + ("; v6估算层: 当日情况=位置档位+涨跌+量能(vr≥1.1放量/<0.85缩量), "
                   "支撑=MA20/压力=20日高, 入池涨跌=入池首日收盘→最近刷新日收盘, "
                   "入仓时机为信息层建议·不参与自动决策"
                   if v5 else ""), config.C_GRAY)
        else:
            _w = config.PICK_V6_W
            body += notify.colored(
                "评分口径: v6多因子分=Σ(权重×截面z分), 权重 中期动量"
                f"{_w['mom']:g}/短期反转{_w['rev']:g}/低波动{_w['vol']:g}/"
                f"回踩位置{_w['pull']:g}/量比{_w.get('vr', 0):g}"
                "(2026-11-18图片策略融合定版); 评分图形=截面z分"
                "(中心线左负右红正, ±2.5截断); 极端标的沉底, 只认当日扫描快照; "
                f"保鲜期{config.PICK_POOL_KEEP}个交易日, 超龄自动出池"
                + ("; v6估算层: 当日情况=位置档位+涨跌+量能(vr≥1.1放量/<0.85缩量), "
                   "支撑=MA20/压力=20日高, 入池涨跌=入池首日收盘→最近刷新日收盘, "
                   "入仓时机为信息层建议·不参与自动决策"
                   if v5 else ""), config.C_GRAY)
    else:
        body += notify.colored(
            f"排序口径: {'连板行情(妖股/连板股优先)' if zt_on else '非连板行情(极端标的沉底)'}, "
            f"趋势股规则不受影响; 保鲜期{config.PICK_POOL_KEEP}个交易日, 超龄自动出池",
            config.C_GRAY)
    # 潜龙战法当日买点明细(2026-12-21)
    ql_rows = [e for e in snap if e.get("ql_signal")]
    if ql_rows:
        qr = []
        for e in ql_rows[:6]:
            life = e.get("ql_life")
            plat = e.get("ql_platform")
            qsc = e.get("ql_score")
            qr.append([f"{e['name']}({e['code']})", e.get("ql_signal") or "-",
                       e.get("ql_stage") or "-",
                       f"{life:.2f}" if isinstance(life, (int, float)) else "-",
                       f"{plat:.2f}" if isinstance(plat, (int, float)) else "-",
                       str(e.get("ql_osc_days") if e.get("ql_osc_days") is not None else "-"),
                       f"{qsc:+.2f}" if isinstance(qsc, (int, float)) else "-",
                       e.get("reason") or "-"])
        body += notify.sec("潜龙战法买点(低位首板试盘→放量断板→缩量守线→A/B信号)")
        body += notify.table(["候选", "买点", "阶段", "生命线", "平台高点",
                              "震荡日", "成色分", "说明"], qr)
    return body


def _norm_ind(n):
    """行业/板块名归一化: 去罗马层级后缀(Ⅰ/Ⅱ/Ⅲ), 用于f100行业名与板块榜名称对齐"""
    return "".join(ch for ch in (n or "") if ch not in "ⅠⅡⅢ").strip()


def _bk_lookup(industry, bkmap):
    """行业名 -> BK代码: 归一化精确匹配优先, 前缀容错取最长命中(减少歧义)"""
    if not industry or not bkmap:
        return None
    ni = _norm_ind(industry)
    for name, bk in bkmap.items():
        if _norm_ind(name) == ni:
            return bk
    cands = sorted(((len(_norm_ind(nm)), bk) for nm, bk in bkmap.items()
                    if _norm_ind(nm) and (_norm_ind(nm).startswith(ni)
                                          or ni.startswith(_norm_ind(nm)))), reverse=True)
    return cands[0][1] if cands else None


def _sma_last(vals, n):
    """最近n根的简单均线(不足n根返回None)"""
    return sum(vals[-n:]) / n if len(vals) >= n else None


def _mkt_env(state, idx_bars, rep_date):
    """市场环境快照: 大盘均线状态 + 持仓/挂单标的所属板块状态
    板块链路: f100行业名(永久缓存) -> 行业板块全量映射(7天缓存) -> 板块指数日K(MA20+5日动量)
    全程try/except静默降级, 任何一环失败只影响展示不影响主流程"""
    env = {"idx": None, "rows": [], "miss": []}
    bars = [b for b in (idx_bars or []) if b["dt"][:10] <= (rep_date or "9999-99-99")]
    if len(bars) >= 10:
        cl = [b["close"] for b in bars]
        env["idx"] = {"date": bars[-1]["dt"][:10], "close": cl[-1],
                      "ma10": _sma_last(cl, 10), "ma20": _sma_last(cl, 20),
                      "ma60": _sma_last(cl, 60),
                      "phase": market.index_phase(bars)}   # 多日形态(2026-12-02, 信息层)
    codes = [c for c, a in sorted(state["accounts"].items())
             if a["sh"] > 0 or a.get("pending")]
    if not codes:
        return env
    try:
        bkmap = quotes.fetch_industry_bk_map() or {}
    except Exception as e:
        print("[市场环境] 行业映射获取失败:", repr(e)[:80])
        bkmap = {}
    for code in codes:
        a = state["accounts"][code]
        row = {"code": code, "name": a["name"], "industry": "", "bk": "",
               "close": None, "ma20": None, "mom5": None, "above": None}
        try:
            ind = quotes.fetch_stock_industry(code)
            if ind:
                row["industry"] = ind
                bk = _bk_lookup(ind, bkmap) or quotes.fetch_board_bk_by_name(ind)
                if bk:
                    row["bk"] = bk
                    bb = [b for b in quotes.fetch_board_bars(bk, lmt=25)
                          if b["dt"][:10] <= (rep_date or "9999-99-99")]
                    if len(bb) >= 6:
                        cl = [b["close"] for b in bb]
                        row["close"] = cl[-1]
                        row["ma20"] = _sma_last(cl, 20)
                        row["mom5"] = cl[-1] / cl[-6] - 1
                        if row["ma20"] is not None:
                            row["above"] = cl[-1] >= row["ma20"]
        except Exception as e:
            print(f"[市场环境] {a['name']}({code}) 板块链路失败:", repr(e)[:80])
        if row["above"] is None:
            env["miss"].append(a["name"] + ("(行业缺失)" if not row["industry"]
                                            else "(板块未匹配)" if not row["bk"] else "(板块日K缺失)"))
        env["rows"].append(row)
    return env


def _mkt_env_section(env):
    """市场环境节(微信日报): 大盘均线位置 + 持仓板块状态; ▲红=上方/强势 ▼绿=下方/风险"""
    s = notify.sec("市场环境 (信息层 · 不参与自动决策)")
    idx = env.get("idx")
    if idx:
        def _cmp(ma):
            if ma is None:
                return "-"
            d = idx["close"] - ma
            return notify.colored(f"{'▲' if d >= 0 else '▼'}{d:+.1f}",
                                  config.C_RED if d >= 0 else config.C_GREEN)
        ph = idx.get("phase") or "range"
        ph_col = {"uptrend": config.C_RED, "rebound": config.C_RED,
                  "downtrend": config.C_GREEN, "range": config.C_GRAY}.get(ph, config.C_GRAY)
        s += notify.table(
            ["指数", "收盘", "MA10", "MA20", "MA60", "多日形态"],
            [[f"上证指数({idx['date']})", f"{idx['close']:.2f}",
              _cmp(idx["ma10"]), _cmp(idx["ma20"]), _cmp(idx["ma60"]),
              notify.colored(market.PHASE_CN.get(ph, ph), ph_col)]])
    else:
        s += notify.colored("大盘日K获取失败, 本节降级", config.C_GRAY)
    rows = env.get("rows") or []
    if rows:
        tbl = []
        for r in rows:
            if r["above"] is None:
                st = notify.colored("-", config.C_GRAY)
            else:
                st = notify.colored("▲板块强势" if r["above"] else "▼板块走弱",
                                    config.C_RED if r["above"] else config.C_GREEN)
            tbl.append([f"{r['name']}({r['code']})", r["industry"] or "-",
                        f"{r['close']:.1f}" if r["close"] is not None else "-",
                        f"{r['ma20']:.1f}" if r["ma20"] is not None else "-",
                        notify.colored(f"{r['mom5'] * 100:+.1f}%",
                                       notify.pnl_color(r["mom5"] * 100))
                        if r["mom5"] is not None else "-", st])
        s += notify.table(["股票", "所属行业", "板块收盘", "板块MA20", "板块5日动量", "板块状态"], tbl)
    if env.get("miss"):
        s += notify.colored("⚠ 板块数据缺失: " + ", ".join(env["miss"]), config.C_GRAY)
    s += notify.colored(
        "信息层(2026-10-21决策): 大盘/板块走势仅辅助人工决策, 引擎不接入该维度",
        config.C_GRAY)
    return s


def _mkt_view_section(view):
    """大盘研判(信息层 · 不参与自动决策): 九策略会诊 + 1/3/5日综合方向 + 三情景
    数据来自 common.mkt_view.view(asof); 概率模型(批3)未上线前只给方向与强度, 不给概率"""
    s = notify.sec("大盘研判 (信息层 · 不参与自动决策)")
    cons = view.get("consensus") or {}
    if cons:
        cn = {"bull": "看多", "neutral": "中性", "bear": "看空"}
        rows = []
        for h in ("1", "3", "5"):
            c = cons.get(h) or {}
            d = c.get("direction", "neutral")
            col = {"bull": config.C_RED, "bear": config.C_GREEN}.get(d, config.C_GRAY)
            rows.append([f"未来{h}日",
                         notify.colored(cn.get(d, d), col),
                         f"{c.get('score', 0):+.2f}",
                         f"{(c.get('agreement') or 0) * 100:.0f}%",
                         {"high": "高", "mid": "中", "low": "低"}.get(
                             c.get("confidence"), "-")])
        s += notify.table(["周期", "方向", "强度", "策略一致度", "置信度"], rows)
    votes = view.get("strategies") or []
    if votes:
        cn = {"bull": "看多", "neutral": "中性", "bear": "看空"}
        rows = []
        for v in votes:
            ds = v.get("directions") or {}
            cells = []
            for h in ("1", "3", "5"):
                d = ds.get(h, "neutral")
                cells.append(notify.colored(
                    cn.get(d, d),
                    {"bull": config.C_RED, "bear": config.C_GREEN}.get(d, config.C_GRAY)))
            reason = str(v.get("reason") or "")
            rows.append([v.get("name", "-")] + cells + [reason[:46]])
        s += notify.table(["策略", "1日", "3日", "5日", "主要依据"], rows)
    lv = view.get("levels") or {}
    if lv.get("support_20d") and lv.get("resistance_20d"):
        rng = lv.get("expected_range") or [None, None]
        s += notify.colored(
            f"关键价位: 收盘{lv.get('close', 0):.0f} · 20日支撑{lv['support_20d']:.0f} · "
            f"20日压力{lv['resistance_20d']:.0f} · ATR14={(lv.get('atr14') or 0):.1f} · "
            f"预期波动{rng[0]:.0f}~{rng[1]:.0f}" if rng[0] else
            f"关键价位: 收盘{lv.get('close', 0):.0f} · 支撑{lv['support_20d']:.0f} · "
            f"压力{lv['resistance_20d']:.0f}", config.C_GRAY)
    scen = (view.get("scenario") or {}).get("scenarios") or []
    for sc in scen:
        col = {"bull": config.C_RED, "bear": config.C_GREEN}.get(
            sc.get("direction"), config.C_GRAY)
        s += (f"<div style='border-left:3px solid {col};padding:4px 8px;margin:4px 0;"
              f"background:#fafbfc;'>"
              f"<b style='color:{col}'>{sc.get('label')}</b> "
              f"<span style='color:#2a2f3a;'>{sc.get('view', '')}</span>"
              f"<div style='color:#8a909a;font-size:12px;'>触发: {sc.get('trigger', '')}</div>"
              f"</div>")
    if view.get("invalidation"):
        s += notify.colored("失效条件: " + " / ".join(view["invalidation"]), config.C_GRAY)
    if view.get("notes"):
        s += notify.colored("备注: " + "; ".join(str(x) for x in view["notes"]), config.C_GRAY)
    s += notify.colored(
        f"数据截至 {view.get('asof', '-')} (来源: common.mkt_view 九策略会诊, 仅展示不参与决策)",
        config.C_GRAY)
    return s


def _mlflow_section(res):
    """主线演变脉络(信息层): 版A双主角 —— 上排题材(涨幅·涨停家数)并附行业切片、
    第二排情绪状态(退潮/逆势/扩张 + 涨停环比)、第三排相关题材板块涨幅、下排断板与空间龙头
    口径: 行业=当日涨停家数最多的行业(东财hybk); 题材=涨停原因标签(同花顺); 只做事实统计"""
    days = (res or {}).get("days") or []
    if not days:
        return ""
    ds = days[-5:]
    cn_state = {"退潮": config.C_GREEN, "逆势": config.C_RED,
                "扩张": config.C_RED, "常态": config.C_GRAY}
    cells_top, cells_mid, cells_plate, cells_bot = "", "", "", ""
    w = 100.0 / len(ds)
    for r in ds:
        col = cn_state.get(r.get("state"), config.C_GRAY)
        chg = r.get("zt_chg")
        chg_txt = f"{chg * 100:+.0f}%" if isinstance(chg, (int, float)) else "-"
        brk = r.get("break") or {}
        ld = r.get("leader") or {}
        tt = r.get("tag_theme") or {}
        tags = tt.get("tags") or []
        t0 = tags[0] if tags else None
        if t0:                                  # 题材为主标题, 行业退为切片
            pct = t0.get("pct")
            head = t0["tag"] + (f" {pct:+.2f}%" if isinstance(pct, (int, float)) else "")
            line1 = f"题材涨停{t0['n']}·首板{t0['first']}"
            line2 = f"行业 {r.get('sector') or '-'} {r.get('sector_zt', 0)}家"
        else:
            head = r.get("sector") or "-"
            line1 = f"{r.get('sector_zt', 0)}家·首板{r.get('sector_first', 0)}"
            line2 = ""
        sub = []
        if brk.get("name"):
            sub.append(f"断板 {brk['name']}")
        if ld.get("name"):
            sub.append(f"龙头 {ld['name']}{ld.get('lbc')}板")
        cells_top += (
            f"<td style='width:{w:.1f}%;padding:3px;vertical-align:top;'>"
            f"<div style='background:{col};color:#fff;border-radius:8px;padding:6px 4px;"
            f"text-align:center;font-size:12px;line-height:1.35;'>"
            f"<div style='opacity:.85;font-size:11px;'>{r['dt'][5:]}</div>"
            f"<b style='font-size:13px;'>{head}</b>"
            f"<div style='font-size:11px;'>{line1}</div>"
            + (f"<div style='font-size:10px;opacity:.85;'>{line2}</div>" if line2 else "")
            + "</div></td>")
        cells_mid += (
            f"<td style='padding:3px;vertical-align:top;'>"
            f"<div style='background:#ffffff;border:1px solid {col};border-radius:8px;"
            f"padding:5px 4px;text-align:center;font-size:12px;color:{col};'>"
            f"<b>{r.get('state')}</b><div style='color:#5b6270;font-size:11px;'>"
            f"涨停{r.get('total_zt', '-')} 环比{chg_txt}</div></div></td>")
        blocks = [b for b in (tt.get("boards") or [])[:2]
                  if isinstance(b.get("pct"), (int, float))]
        cells_plate += (
            f"<td style='padding:3px;vertical-align:top;'>"
            f"<div style='background:#f2f6fd;border:1px dashed #3f7fd0;border-radius:8px;"
            f"padding:5px 4px;text-align:center;font-size:11px;line-height:1.45;"
            f"color:#3f7fd0;'>"
            + ("<br>".join(f"{b['name']} {b['pct']:+.2f}%" for b in blocks) or "—")
            + "</div></td>")
        cells_bot += (
            f"<td style='padding:3px;vertical-align:top;'>"
            f"<div style='background:#2a2f3a;color:#e8eaee;border-radius:8px;"
            f"padding:5px 4px;text-align:center;font-size:11px;line-height:1.4;'>"
            f"{'<br>'.join(sub) if sub else '—'}</div></td>")
    s = notify.sec("主线演变脉络 (信息层 · 当日涨停分布事实统计)")
    s += (f"<table style='width:100%;border-collapse:separate;border-spacing:0;"
          f"table-layout:fixed;'><tr>{cells_top}</tr><tr>{cells_mid}</tr>"
          f"<tr>{cells_plate}</tr><tr>{cells_bot}</tr></table>")
    last = ds[-1]
    tt = last.get("tag_theme") or {}
    tags = tt.get("tags") or []
    if tags:                                   # 题材口径(2026-12-24): 与行业口径并列, 仅展示
        def _t(x):
            p = x.get("pct")
            return f"{x['tag']}{x['n']}家" + (f"({p:+.2f}%)" if isinstance(p, (int, float)) else "")
        txt = "题材口径(涨停原因): " + " · ".join(_t(t) for t in tags)
        fams = tt.get("families") or []
        if fams:
            f = fams[0]
            secs = [(k, v) for k, v in (f.get("sectors") or {}).items()
                    if v >= 2 and k and k != "-"]
            secs.sort(key=lambda kv: -kv[1])
            txt += f" | {f['name']}产业链{f['n']}/{last.get('total_zt', '-')}家"
            if len(secs) > 1:
                txt += f" 跨{len(secs)}行业(" + "/".join(f"{k}{v}家" for k, v in secs[:3]) + ")"
        s += notify.colored(txt, config.C_GRAY)
    s += notify.colored(
        f"口径: 行业=当日涨停家数最多的行业(东财hybk) · 题材=涨停原因标签(同花顺) · "
        f"退潮=涨停环比≤-35%或跌停≥涨停 · "
        f"逆势=缩量且涨停扩张 · 断板=前日空间龙跃出涨停池 · 空间龙头=主线板块内连板最高 | "
        f"今日全市场涨停{last.get('total_zt', '-')} 跌停{last.get('total_dt', '-')}",
        config.C_GRAY)
    return s


def _prev_equity(state, rep_date):
    """上一交易日权益(总资产, 供日报昨日环比): 权益曲线自新向旧取第一条非当日
    记录; 当日已记录(日内二次运行)则跳过当日取前一条; 无记录返回None"""
    for e in reversed(state.get("equity") or []):
        if e.get("date") != rep_date:
            return e
    return None


def _equity_spark(state, cur_total, w=100, h=34):
    """权益曲线迷你SVG(近60交易日, 日报视觉V2的KPI卡组件); 数据不足返回''
    末点=当前总资产(当日权益尚未落盘时曲线实时补点), 红涨绿跌"""
    eq = [x["total"] for x in (state.get("equity") or []) if x.get("total")]
    if eq and eq[-1] == cur_total:
        pts_v = eq[-59:]
    else:
        pts_v = eq[-58:] + [cur_total]
    if len(pts_v) < 3:
        return ""
    lo, hi = min(pts_v), max(pts_v)
    if hi <= lo:
        return ""
    pts = []
    for i, v in enumerate(pts_v):
        x = 2 + (w - 6) * i / (len(pts_v) - 1)
        y = 3 + (h - 8) * (1 - (v - lo) / (hi - lo))
        pts.append(f"{x:.1f},{y:.1f}")
    color = config.C_RED if pts_v[-1] >= pts_v[0] else config.C_GREEN
    lx, ly = pts[-1].split(",")
    return (f"<svg width='{w}' height='{h}' viewBox='0 0 {w} {h}' "
            f"style='display:block;margin-top:6px;'>"
            f"<polyline points='{' '.join(pts)}' fill='none' stroke='{color}' "
            f"stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/>"
            f"<circle cx='{lx}' cy='{ly}' r='2.5' fill='{color}'/></svg>")


def _idle_cash_reason(state, cal, rep_date, sel=None, menv=None):
    """选股池现金未入场的当前原因(2026-11-10 用户需求: 总览展示空仓资金理由)
    优先级: 选股停用/观察模式 > 大盘门控关闭 > 持仓封顶 > 非调仓日 > 无过门槛候选
    (大盘门控: 调仓日取sel结果; 非调仓日由市场环境快照menv的上证MA20同口径推算)"""
    if not config.PICK_ENABLED:
        return "智能选股已停用(PICK_ENABLED=False), 资金留池待人工安排"
    if not config.PICK_LIVE:
        return "选股处于观察模式(PICK_LIVE=False), 候选仅展示不实际建仓"
    if config.PICK_V6_EN and config.PICK_V6_GATE_MA:
        gate_bad = None
        mi = (menv or {}).get("idx") or {}
        if sel is not None and sel.get("gate_ok") is False:
            gate_bad, gate_txt = True, sel.get("gate_txt") or ""
        elif sel is None and mi and mi.get("ma20") is not None:
            gate_bad = mi["close"] < mi["ma20"]
            gate_txt = (f"上证收{mi['close']:.2f}≤MA{config.PICK_V6_GATE_MA}"
                        f"({mi['ma20']:.2f})")
        if gate_bad:
            return (f"大盘门控关闭({gate_txt}), 暂停新开仓(持仓退出不受影响)")
    n_busy = sum(1 for a in state["accounts"].values()
                 if a["sh"] > 0 or a.get("pending") or a["cash"] > 0)
    if n_busy >= config.PICK_MAX_HOLD:
        return (f"在管持仓{n_busy}只已达上限{config.PICK_MAX_HOLD}, "
                f"资金留池待调仓日/减仓后分配")
    pool_n = len(state.get("cand_pool") or {})
    lr = state.get("last_rebal")
    left = None
    if cal and lr in cal and rep_date in cal:
        left = max(config.PICK_REBAL - (cal.index(rep_date) - cal.index(lr)), 0)
    if left:                                     # 距下次调仓>0个交易日
        if config.PICK_HOT_EN and pool_n:
            return (f"非调仓日(距下次约{left}个交易日), 候选池{pool_n}只中无达标"
                    f"特别好机会(多因子分≥{config.PICK_HOT_V6_SCORE:.1f}"
                    f"/20日动量≥{config.PICK_HOT_MOM * 100:.0f}%), 按纪律等待")
        return (f"非调仓日(距下次约{left}个交易日), "
                f"常规每{config.PICK_REBAL}个交易日调仓一次")
    if not pool_n:
        return "今日无过门槛候选(选股门槛未达标), 资金待下轮扫描择优"
    return "待调仓日从候选池择优分配"


def _fill_when(state, rep_date, r):
    """一笔成交的(时间, 成交方式, 说明)。盘中runner成交: day_plan登记的成交时刻与方式;
    无登记=runner未处理、收盘按当日开盘价补记, 时间记为开盘09:30"""
    dp = ((state.get("day_plan") or {}).get(rep_date) or {}).get(r["code"]) or {}
    rec = dp.get("rec") or {}
    if dp.get("status") == "filled" and rec.get("side") == r["side"] \
            and rec.get("qty") == r["qty"]:
        via, _, rest = (dp.get("note") or "").partition(": ")
        return (dp.get("ts") or "")[:5] or "--:--", via or "盘中成交", rest
    return "09:30", "开盘价补记", r["reason"]


def _day_spark(code, rep_date, marks, w=280, h=34):
    """当日分时迷你曲线(5分钟K收盘), 在成交时刻对应的K线上打点(红=买入 绿=卖出);
    分时数据取不到返回''(不影响成交明细展示)"""
    try:
        bars = [b for b in quotes.fetch_kline_bars(code, klt=5, lmt=60)
                if b["dt"][:10] == rep_date]
    except Exception:
        return ""
    if len(bars) < 3:
        return ""
    cl = [b["close"] for b in bars]
    lo, hi = min(cl), max(cl)
    rng = (hi - lo) or 1.0
    x = [3 + (w - 6) * i / (len(cl) - 1) for i in range(len(cl))]
    y = [3 + (h - 8) * (1 - (v - lo) / rng) for v in cl]
    up = cl[-1] >= cl[0]
    color = config.C_RED if up else config.C_GREEN
    dots = ""
    for tm, side in marks:
        k = next((i for i, b in enumerate(bars) if b["dt"][11:16] >= tm), None)
        if k is not None:
            dots += (f"<circle cx='{x[k]:.1f}' cy='{y[k]:.1f}' r='3' "
                     f"fill='{config.C_RED if side == 'BUY' else config.C_GREEN}'/>")
    pts = " ".join(f"{a:.1f},{b:.1f}" for a, b in zip(x, y))
    return (f"<svg width='{w}' height='{h}' viewBox='0 0 {w} {h}' "
            f"style='display:block;margin:6px 0 4px;'>"
            f"<polyline points='{pts}' fill='none' stroke='{color}' stroke-width='1.6' "
            f"stroke-linejoin='round'/>{dots}</svg>")


def _trade_cards(state, fills, rep_date):
    """"本次成交"节(2026-12-04 用户需求: 参考做T日报的个股时间线格式): 一股一卡,
    卡头=个股当日成交汇总, 其下为当日分时迷你曲线(成交处打点)和按时间排列的成交时间线"""
    days = sorted({r["date"] for r in fills})
    order = []
    for r in fills:
        if r["code"] not in order:
            order.append(r["code"])
    out = notify.sec("本次成交" + (f" · {days[0]}" if len(days) == 1 else ""))
    for c in order:
        rs = []
        for r in fills:
            if r["code"] == c:
                when, via, rest = _fill_when(state, r["date"], r)
                rs.append((when, via, rest, r))
        rs.sort(key=lambda t: (t[3]["date"], t[0]))
        nb = [t[3] for t in rs if t[3]["side"] == "BUY"]
        ns = [t[3] for t in rs if t[3]["side"] != "BUY"]
        parts = []
        if nb:
            parts.append(f"买入{len(nb)}笔 金额{sum(r['amount'] for r in nb):,.2f}")
        if ns:
            parts.append(f"卖出{len(ns)}笔 金额{sum(r['amount'] for r in ns):,.2f}")
        parts.append(f"费用{sum(t[3]['fee'] for t in rs):.2f}")
        head = (f"<div style='font-size:13px;'><b>{rs[0][3]['name']}({c})</b>"
                f"<span style='color:#5b6270;'>　{' · '.join(parts)}</span></div>")
        marks = [(t[0], t[3]["side"]) for t in rs if t[3]["date"] == rep_date]
        rows = ""
        for when, via, rest, r in rs:
            buy = r["side"] == "BUY"
            badge = (f"<span style='display:inline-block;border-radius:99px;padding:1px 9px;"
                     f"font-size:12px;color:#ffffff;background:"
                     f"{config.C_RED if buy else config.C_GREEN};'>{'买入' if buy else '卖出'}</span>")
            day = f"{r['date'][5:]} " if len(days) > 1 else ""
            rows += (f"<div style='display:flex;align-items:center;gap:10px;padding:3px 0;"
                     f"font-size:12px;font-variant-numeric:tabular-nums;'>"
                     f"<span style='color:#5b6270;min-width:52px;'>"
                     f"{notify.colored(notify.bold(when), '#1f2430')}"
                     f"{notify.colored(' ' + day, '#8a909a')}</span>{badge}"
                     f"<span style='font-weight:600;color:#1f2430;'>{via}</span>"
                     f"<span style='color:#2a2f3a;'>{r['qty']}股@{r['price']:.3f} · "
                     f"金额{r['amount']:,.2f} · 费用{r['fee']:.2f}</span>"
                     f"<span style='color:#8a909a;flex:1;'>{rest}</span></div>")
        out += (f"<div style='background:#ffffff;border:1px solid #eef0f3;border-radius:8px;"
                f"padding:8px 12px;margin:6px 0;'>"
                f"{head}{_day_spark(c, rep_date, marks) if marks else ''}{rows}</div>")
    return out


def build_report(state, fills, last_closes, rep_date, sel=None, stale=None, plans=None,
                obs=None, cal=None, menv=None, theme=None, mview=None, mflow=None,
                labels=None):
    """复盘日报HTML: 账户概况(含昨日环比与空仓资金理由) + 持仓明细(含明日信号)
    + 本次成交 + 日后操作计划 + 智能选股
    stale: 本次未取到日K的持仓代码(估值回退到最近一次收盘价, 需显式标注)
    plans: _build_plans生成的日后操作计划行
    obs: _daily_pool_scan返回的(快照, 择优模拟, 连板行情, 原始扫描), 候选观察池展示节
    menv: _mkt_env返回的市场环境快照(信息层展示节)
    mview: common.mkt_view.view返回的大盘研判快照(信息层, 与市场环境并列展示)
    theme: common/theme.refresh返回的主线判定(THEME_EN时传入, 展示"市场主线"节)"""
    px = lambda a, c: (last_closes.get(c) if last_closes.get(c) is not None
                       else (a.get("px") or 0))
    quant_total = sum(a["cash"] + a["sh"] * px(a, c)
                      for c, a in state["accounts"].items())
    pool = state.get("pool_cash", 0.0)
    total = quant_total + pool
    base = state.get("baseline_total")
    chg = (total - base) if base else None
    # 昨日环比(2026-11-10 用户需求): 总资产 vs 上一交易日权益曲线收盘值
    prev = _prev_equity(state, rep_date)
    day_chg = day_pct = None
    if prev is not None and prev.get("total"):
        day_chg = total - prev["total"]
        day_pct = day_chg / prev["total"] * 100
    # 2026-11-23 日报视觉V2: 账户概况升级为KPI资产卡(大数字+今日涨跌胶囊+权益迷你曲线)
    day_chip = (notify.chip(f"今日 {day_chg:+,.0f} ({day_pct:+.2f}%)",
                            notify.pnl_color(day_chg))
                if day_chg is not None else notify.chip("首日无对比"))
    sub = f"策略市值 {quant_total:,.2f} · 选股池 {pool:,.2f}"
    if prev is not None and prev.get("total"):
        sub += f" · 昨日 {prev['total']:,.2f}"
    sub += f" · 累计费用 {state.get('cum_fee', 0):,.2f}"
    body = notify.sec("账户概况") + notify.kpi_card(
        f"总资产 · {rep_date}", notify.bold(f"{total:,.2f}"),
        day_chip, sub, _equity_spark(state, total))
    # 空仓资金理由(2026-11-10 用户需求): 现金留池超过一手门槛才解释(零头不占篇幅)
    if pool >= config.PICK_MIN_PRICE * config.LOT_MIN:
        body += notify.colored(
            f"💰 选股池现金{pool:,.2f}元未入场原因: "
            + _idle_cash_reason(state, cal, rep_date, sel=sel, menv=menv),
            config.C_GRAY)
    pos_rows = []
    for code in sorted(state["accounts"]):
        a = state["accounts"][code]
        if a["sh"] <= 0 and not a.get("pending"):
            continue                            # 已清仓且无挂单: 不占篇幅(流水可查)
        cl = px(a, code)
        if a["sh"] > 0 and a["cost"] > 0 and cl:
            pnl_pct = (cl / a["cost"] - 1) * 100
            pnl_txt = notify.colored(f"{pnl_pct:+.2f}%", notify.pnl_color(pnl_pct))
        else:
            pnl_txt = notify.colored("-", config.C_GRAY)
        leg = f"{'趋势' if a['sh_tr'] else '超跌'}腿" if a["sh"] > 0 else "-"
        if a["sh"] > 0 and a.get("hold_d"):
            leg += f"({a['hold_d']}日)"
        nm = f"{a['name']}({code})"
        if a.get("src") == "手动":
            nm += " [手动]"
        elif a.get("pool"):
            nm += " [选股]"
        if code in (stale or []):
            nm += notify.colored("(行情缺失)", config.C_GRAY)
        lab = (labels or {}).get(code)
        lab_items = (lab.get("all") or []) if isinstance(lab, dict) else ([lab] if lab else [])
        lab_txt = notify.colored(
            " / ".join(lab_items),
            config.C_GREEN if any(x in ("放量下跌", "放量跌破", "均量线死叉") for x in lab_items)
            else (config.C_RED if any(x in ("缩量新高", "放量突破", "均量线金叉") for x in lab_items)
                  else config.C_GRAY)) \
            if lab_items else notify.colored("-", config.C_GRAY)
        pos_rows.append([nm, str(a["sh"]) if a["sh"] > 0 else "0",
                         f"{a['cost']:.3f}" if a["cost"] > 0 else "-",
                         f"{cl:.3f}" if cl else "-", pnl_txt,
                         f"{a['cash']:,.2f}", leg, lab_txt, _sig_cell(a)])
    if pos_rows:
        body += notify.sec("持仓明细与明日信号") + notify.table(
            ["股票", "持股", "成本", "现价", "浮动盈亏", "子账户现金", "腿",
             "日级标签", "明日信号"],
            pos_rows)
    if stale:
        body += notify.colored(
            f"⚠ 本次未取到日K: {len(stale)}只({', '.join(state['accounts'][c]['name'] for c in stale)}), "
            f"未做决策且总资产按最近一次收盘价估值", config.C_GRAY)
    if fills:
        body += _trade_cards(state, fills, rep_date)
    if plans and (plans.get("cards") or plans.get("rows")):
        body += notify.sec("日后操作计划")
        for c in plans["cards"]:                    # 持仓出场计划卡(一股一卡)
            body += c
        if plans["rows"]:                           # 简单行(挂单/买入/候选/冷却/资金)
            body += notify.table(dashboard.PLAN_HEADERS, plans["rows"])
    if config.THEME_EN:
        body += _mainline_section(theme)
    if config.SUCC_EN:
        body += _succ_section(succession.current())
    body += _sel_section(sel, state)
    if obs is not None:
        body += _pool_section(obs, state, cal, rep_date, menv=menv)
    if menv is not None:
        body += _mkt_env_section(menv)
    if mflow is not None:
        body += _mlflow_section(mflow)
    if mview is not None:
        body += _mkt_view_section(mview)
    body += (notify.sec("口径")
             + notify.colored(
                 ((config.PICK_V6_INFO_EN and config.PICK_V6_SCORE_EN)
                  and "v6六因子机构路线(2026-11-19 brank采纳: v6内核五因子+0.5行业分位, "
                      "半年窗口brank全档稳健+27~32%/MDD改善; 归档v4管线零改动) | "
                  or "v6机构路线(2026-11-18图片策略融合定版, bt_quant_v3.py三轮回测: "
                      "全窗口286日+169%/MDD-11.6%/胜率46.7%, 半年熊市窗口+20.7%不败) | ")
                 + (("选股=全市场细分概念成分股, " if getattr(config, "UNIV_MODE", "industry") == "concept"
                     else "选股=全市场行业板成分股, ")
                    + "门槛'趋势内回调'(收盘>MA20/60且MA20上行, 120日跳段动量≥0, "
                     "乖离≤15%, 5日≤6%, 20日≤45%), "
                    + (config.PICK_V6_INFO_EN and config.PICK_V6_SCORE_EN
                       and "六因子z-score打分(0.5中期动量+1短期反转+1低波+0.5回踩"
                           "乖离+0.5量比+0.5行业分位brank)取TopK | "
                       or "五因子z-score打分(0.5中期动量+1短期反转+1低波+0.5回踩"
                           "乖离+0.5量比)取TopK | ")
                    + "退出=阶梯止盈+阶梯止损+吊灯止损(22日最高收盘-2×ATR14)先到先卖, "
                    "空仓不自动重入(入场只走调仓日选股挂单; 特别好机会可忽略调仓日与冷却期临时建仓) | "
                    "大盘门控: 上证收盘<MA20暂停新开仓 | "
                    + ("v6估算层(2026-11-19): 压力/支撑位+回踩确认档+入仓时机为信息层, "
                       "不参与自动决策, 时机=支撑MA20上方企稳低吸/放量突破压力跟随 | "
                       if config.PICK_V6_INFO_EN else ""))
                 if config.PICK_V6_EN else
                 ("v6策略 | 每股独立子账户, 趋势腿满仓买入, 阶梯止盈(浮盈<15%带宽6%/"
                  "15~30%带10%/≥30%带15%)+阶梯止损(浮盈<25%线-12%/25~50%线+3%/≥50%线+10%)+MA10破位"
                  "三退出先到先卖/超跌·冰点腿半仓, 买入资金来自本账户卖出回款; 已清仓子账户现金在每个调仓日"
                  "归集入选股池, 由智能选股补入新标的 | "), config.C_GRAY)
             + notify.colored(
                 "收盘判定信号, 次日双窗口择机执行(早盘9:30~10:00/尾盘14:30~14:55, 14:55兜底; "
                 "SELL反抽分时VWAP或深跳空即卖, BUY回踩分时VWAP且守确认位, scalp需价≥信号低点"
                 "+0.3ATR), 盘中runner未跑时按开盘价兜底 | "
                 "每天收盘复盘, 策略调整请直接提出", config.C_GRAY))
    return body, total, chg
