# -*- coding: utf-8 -*-
"""ttrade策略公共件: v3各插件共用的小工具/落账/环境判定/未成交原因/推送文案
(2026-12-02重构: 原ttrade_v3.py内的函数原样迁入, 逻辑未改; 插件在ttrade/strategies/*.py)
依赖方向: ttrade专属, 只被ttrade/strategies与编排器ttrade/ttrade_v3.py引用, quant不得引用"""
import datetime

from ttrade import config_ttrade as config
from common import notify
from common import quotes
from core import indicators
from ttrade import account
from ttrade import chip


# ---------------- 小工具 ----------------
def hm(s):
    """'HH:MM' -> datetime.time(解析失败回退14:40)"""
    try:
        hh, mm = str(s).split(":")
        return datetime.time(int(hh), int(mm))
    except (ValueError, TypeError):
        return datetime.time(14, 40)


def std_lot(qty):
    return max(int((qty or 0) // 100) * 100, 0)


def cool(state, code, side, now):
    """同方向开腿冷却(分钟); state["v3_last_open"]由rollover每日清理"""
    if config.V3_COOLDOWN_MIN <= 0:
        return True
    last = state.get("v3_last_open", {}).get(f"{code}|{side}")
    if not last:
        return True
    try:
        t0 = datetime.datetime.strptime(f"{now:%Y-%m-%d} {last}", "%Y-%m-%d %H:%M:%S")
        return (now - t0).total_seconds() >= config.V3_COOLDOWN_MIN * 60
    except ValueError:
        return True


def head(name, code, p, pct):
    chg = "🔴" if (pct or 0) > 0 else ("🟢" if (pct or 0) < 0 else "⚪")
    return (f"<b>{name}({code})</b> {account.fmt_price(p)} "
            f"{chg}{(pct or 0):+.2f}%")


def do_buy(state, code, name, qty, price, note, tags, dry):
    """v3买入(自动按可用现金缩减); dry只打印; 返回rec或None"""
    qty = account.affordable_qty(state, code, price, qty)
    if qty < config.LOT_MIN:
        print(f"[v3] {name} 现金不足, 放弃买入"
              f"(需约{account.fmt_amt(qty * price)}, 有{account.fmt_amt(state['cash'])})")
        return None
    if dry:
        print(f"[DRY-v3] 买入 {name} {qty}股@{account.fmt_price(price)} ({note})")
        return None
    return account.execute_buy(state, code, name, qty, price, note=note,
                               strategy_tags=tags)


def do_sell(state, code, name, qty, price, note, tags, dry):
    """v3卖出(T+1由execute_sell内部拦截昨仓口径); dry只打印"""
    if dry:
        print(f"[DRY-v3] 卖出 {name} {qty}股@{account.fmt_price(price)} ({note})")
        return None
    return account.execute_sell(state, code, name, qty, price, note=note,
                                strategy_tags=tags)


# ---------------- 当日环境判定(每日一次缓存) ----------------
def env_of(state, code, plan, q, now):
    """竞价gap/平开弃做/单边下跌/网格间距(与bt_ttrade.daily_base+run_new同源)"""
    td = now.strftime("%Y-%m-%d")
    envs = state.setdefault("v3_env", {})
    env = envs.get(code)
    if env and env.get("date") == td:
        return env
    p = q["price"]
    prev_close = ma20 = atr = None
    past = []
    chip_z = None
    try:
        bars = quotes.fetch_kline_bars(code, 101, 80) or []   # 日K(日级缓存)
        past = [b for b in bars if b["dt"][:10] < td]
        if len(past) >= 21:
            closes = [b["close"] for b in past[-20:]]
            ma20 = sum(closes) / 20
            prev_close = past[-1]["close"]
            trs = [max(past[i]["high"] - past[i]["low"],
                       abs(past[i]["high"] - past[i - 1]["close"]),
                       abs(past[i]["low"] - past[i - 1]["close"]))
                   for i in range(-14, 0)]
            atr = sum(trs) / 14
        if getattr(config, "V3_CHIP_STALL_EN", False):
            chip_z = chip.chip_zone(past)   # 筹码密集区(换手衰减, 日级随env缓存)
    except Exception as e:
        print(f"[v3环境] {code} 日K获取失败(间距/弱势判定降级):", e)
    op = None
    try:
        d1 = bars_of_day(quotes.get_bars_1m(code) or [], td)
        if d1 and d1[0].get("open"):
            op = d1[0]["open"]
    except Exception:
        pass
    gap = (op / prev_close - 1) if (op and prev_close) else (q.get("pct") or 0) / 100.0
    weak = bool(prev_close and ma20 and prev_close < ma20)
    plan_sprd = plan.get("min_spread") or max(0.15, (atr or 0) * config.TP_SPRD_A)
    env = {
        "date": td, "gap": gap, "weak": weak,
        "flat": abs(gap) < config.V3_GAP_FLAT and getattr(config, "V3_FLAT_SKIP_EN", True),
        "one_way_dn": gap <= config.V3_ONE_WAY_GAP or (weak and gap <= 0),
        "sprd": max(plan_sprd * config.V3_GRID_SPRD_A,
                    p * config.V3_GRID_MIN_PCT) if plan_sprd else 0.0,
        "prev_close": prev_close, "ma20": ma20, "atr": atr,
        "chip_lo": (chip_z or {}).get("lo"), "chip_hi": (chip_z or {}).get("hi"),
        # 当日开盘持仓(底仓保护基数, 2026-12-13; 首次轮询时未做T, 即昨收持仓)
        "base_qty": int((state.get("positions", {}).get(code) or {}).get("shares") or 0),
    }
    envs[code] = env
    tags = []
    if env["flat"]:
        tags.append("平开弃做")
    if env["one_way_dn"]:
        tags.append("单边下跌禁正T")
    chip_txt = ""
    if env["chip_lo"]:
        chip_txt = (f" 筹码密集区[{account.fmt_price(env['chip_lo'])}~"
                    f"{account.fmt_price(env['chip_hi'])}]")
    print(f"[v3环境] {plan.get('name', code)} 竞价gap={gap * 100:+.2f}% "
          f"{' '.join(tags)} 网格间距{env['sprd']:.3f}{chip_txt}")
    return env


bars_of_day = indicators.bars_of_day   # 取某交易日的分钟bar切片


# ---------------- 未成交原因记录(2026-11-11用户需求: 零成交日日报写明原因) ----------------
def note_idle(state, code, name, why, now):
    """记录当日未开腿原因(每轮覆盖last, first保留首次); 今日动过账的股票自动清除"""
    led = (state.get("today_ledger") or {}).get(code) or {}
    if led.get("bq") or led.get("sq"):
        state.setdefault("v3_idle", {}).pop(code, None)   # 今日已做T, 无需原因
        return
    rec = state.setdefault("v3_idle", {}).setdefault(
        code, {"name": name, "first": None, "last": None})
    ts = now.strftime("%H:%M")
    if not rec["first"]:
        rec["first"] = [why, ts]
    rec["last"] = [why, ts]


def idle_why(state, code, plan, env, p, vwap, dev, late, leg, n_legs,
             avail, lot, now, pt_today, hot, stable, bull,
             chip_ctx=None, ml=None):
    """诊断本轮未开腿原因(优先级: 日级闸门 -> ML日频方向 -> 筹码密集区 -> 反T侧 -> 正T侧)"""
    if env["flat"]:
        return (f"竞价平开弃做(gap{env['gap'] * 100:+.2f}%在"
                f"±{config.V3_GAP_FLAT * 100:.0f}%内), 全日不开新腿")
    if late:
        return f"尾盘{config.V3_LATE_GATE}闸门后不开新腿(只兜底闭合)"
    parts = []
    if ml == 1 and "sell_low" in plan and hot:
        parts.append("ML预测涨(日频): 禁反T卖出腿(保上行)")
    if ml == 0 and "buy_low" in plan:
        parts.append("ML预测跌(日频): 禁正T买入/网格回补(反T照常, 腿由尾盘兜底)")
    cx = chip_ctx or {}
    if cx.get("inside") and cx.get("inside_block"):
        return "筹码密集区内部(多空胶着无方向), 不开新腿"
    if "sell_low" in plan:
        if leg and leg.get("qty", 0) > 0:
            parts.append("反T腿未闭合不开新腿")
        elif n_legs >= config.V3_MAX_SELL:
            parts.append(f"反T已达日上限{config.V3_MAX_SELL}腿")
        elif avail < config.LOT_MIN:
            parts.append(f"T+1可卖不足{config.LOT_MIN}股")
        elif lot < config.LOT_MIN:
            parts.append(f"单次T量不足{config.LOT_MIN}股")
        elif not cool(state, code, "sell", now):
            parts.append(f"反T开腿冷却中({config.V3_COOLDOWN_MIN}分钟)")
        elif not hot:
            gap_hi = (plan["sell_low"] - p) / p * 100
            dv = f"{dev * 100:+.2f}%" if vwap else "无VWAP"
            parts.append(f"反T未触发(距高抛区{gap_hi:+.2f}%, VWAP乖离{dv}<"
                         f"+{config.V3_VWAP_DEV * 100:.0f}%)")
    if "buy_low" in plan:
        if env["one_way_dn"]:
            parts.append(f"单边下跌禁正T(gap{env['gap'] * 100:+.2f}%"
                         + ("/弱势股" if env["weak"] else "") + ")")
        elif pt_today:
            parts.append("正T已开腿(隔日出场)")
        elif not vwap:
            parts.append("正T无VWAP数据")
        elif not cool(state, code, "buy", now):
            parts.append(f"正T开腿冷却中({config.V3_COOLDOWN_MIN}分钟)")
        elif dev > -config.V3_VWAP_DEV:
            thr = (config.V3_SUPPORT_DEV if cx.get("lower")
                   else config.V3_VWAP_DEV)
            parts.append(f"正T未触发(VWAP乖离{dev * 100:+.2f}%需≤"
                         f"-{thr * 100:.1f}%"
                         + (", 下沿支撑已放宽" if cx.get("lower") else "") + ")")
        elif not stable:
            parts.append("正T超跌未企稳(3根5分钟仍创新低)")
        elif not bull:
            parts.append("正T超跌未收阳")
        elif lot < config.LOT_MIN:
            parts.append(f"正T量不足{config.LOT_MIN}股")
    return "; ".join(parts) or "无T区计划"


# ---------------- 推送 ----------------
def tail(state):
    return account.today_t_summary_html(state)


def notify_sell_open(state, code, name, q, leg, env, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    grid_k = leg.get("grid_k", config.V3_GRID_K)
    levels = " / ".join(account.fmt_price(leg["sell_price"] - k * env["sprd"])
                        for k in grid_k)
    half = bool(leg.get("half"))
    plan_txt = ("半仓单档回补" if half else f"网格回补计划(各1/{len(grid_k)})")
    open_reason = leg.get("open_reason") or "反T卖出(标准触发)"
    notify.send(
        f"🎯 v3反T卖出·已成交 {name}",
        "<br>".join([
            head(name, code, p, pct),
            notify.colored(notify.bold(f"📤 卖出{leg['qty0']}股@"
                                       f"{account.fmt_price(leg['sell_price'])}"),
                           config.C_GREEN),
            f"📐 {plan_txt}: {levels}",
            notify.colored(f"🌙 {config.V3_CLOSE_EOD}未回补部分现价兜底闭合",
                           config.C_GRAY),
            notify.colored(f"💡 操作理由: {open_reason}", config.C_ORANGE),
            tail(state)]))


def notify_rebuy(state, code, name, q, leg, gi, rec, env, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    done = sum(1 for f in leg["fills"] if f)
    dev = (leg["sell_price"] - rec["price"]) / leg["sell_price"] * 100
    # 档位目标价 + 剩余档状态(按 leg 实际档位数, 兼容半仓单档)
    k_list = leg.get("grid_k", config.V3_GRID_K)
    future_parts = []
    for gj in range(gi + 1, len(k_list)):
        if gj < len(leg["fills"]) and not leg["fills"][gj]:
            tgt = leg["sell_price"] - k_list[gj] * env["sprd"]
            future_parts.append(f"第{gj + 1}档目标{account.fmt_price(tgt)}")
    open_reason = leg.get("open_reason", "")
    rebuy_reason = f"卖价{account.fmt_price(leg['sell_price'])}下方第{gi + 1}档(间距{env['sprd']:.3f}), 现价触目标价自动接回"
    if future_parts:
        rebuy_reason += f"; 剩余: {', '.join(future_parts)}"
    if done == len(leg["fills"]) and leg["qty"] == 0:
        rebuy_reason += " ✅全部回补完成, 腿闭合"
    reason = f"{open_reason} → {rebuy_reason}" if open_reason else rebuy_reason
    notify.send(
        f"🔄 v3网格回补{gi + 1}档·已成交 {name}",
        "<br>".join([
            head(name, code, p, pct),
            notify.colored(notify.bold(f"📥 买入{rec['qty']}股@"
                                       f"{account.fmt_price(rec['price'])} "
                                       f"(低于卖价{dev:.2f}%)"), config.C_RED),
            f"📊 本腿已回补{done}/{len(leg['fills'])}档, "
            f"剩余{leg['qty']}股未回补",
            (notify.colored(f"🌙 剩余部分{config.V3_CLOSE_EOD}兜底闭合",
                            config.C_ORANGE) if leg["qty"] > 0 else ""),
            notify.colored(f"💡 操作理由: {reason}", config.C_ORANGE),
            tail(state)]))


def notify_pt(state, code, name, q, carry, dev, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    notify.send(
        f"🚀 v3正T买入·已成交 {name}",
        "<br>".join([
            head(name, code, p, pct),
            notify.colored(notify.bold(f"📥 买入{carry['qty']}股@"
                                       f"{account.fmt_price(carry['price'])}"),
                           config.C_RED),
            f"📉 VWAP乖离{dev * 100:+.1f}%(深于-{config.V3_VWAP_DEV * 100:.0f}%), "
            f"超跌企稳确认(3根5分钟不创新低+收阳)",
            notify.colored("🌅 T+1: 次日开盘出场(隔日T, 含隔夜风险)", config.C_ORANGE),
            notify.colored(f"💡 操作理由: VWAP深乖离超跌反弹"
                           f"{' · 密集区下沿支撑' if carry.get('chip_lo') else ''}"
                           f", 隔日平仓锁定利润", config.C_ORANGE),
            tail(state)]))


def notify_carry_exit(state, code, name, q, rec, carry, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    pnl = rec["qty"] * (rec["price"] - carry["price"])
    txt = (notify.colored(notify.bold(f"{'🟢盈利' if pnl > 0 else '🔴亏损'}"
                                      f"{account.fmt_pnl(pnl)}(未计费)"),
                          config.C_RED if pnl > 0 else config.C_GREEN))
    notify.send(
        f"🌅 v3隔日T出场·已卖出 {name}",
        "<br>".join([
            head(name, code, p, pct),
            f"📤 卖出{rec['qty']}股@{account.fmt_price(rec['price'])} "
            f"(昨买{account.fmt_price(carry['price'])})",
            txt,
            notify.colored(f"💡 操作理由: 昨日VWAP深乖离接的正T腿, "
                           f"今日开盘纪律出场(锁定{'盈利' if pnl > 0 else '止损隔夜风险'})",
                           config.C_ORANGE),
            tail(state)]))


def notify_fallback(state, code, name, q, rec, leg, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    dev = (leg["sell_price"] - rec["price"]) / leg["sell_price"] * 100
    # 拼兜底理由: 开腿时间+原因, 网格几档未触发
    open_time = leg.get("open_time", "")
    open_reason = leg.get("open_reason", "")
    n_grid = sum(1 for f in leg["fills"] if f)
    total_grid = len(leg["fills"])
    grid_parts = []
    for gi, f in enumerate(leg["fills"]):
        grid_parts.append(f"第{gi + 1}档{'✅已回补' if f else '❌未触发'}")
    grid_status = ", ".join(grid_parts)
    fallback_reason = (f"今日{open_time}高抛{leg['qty0']}股@{account.fmt_price(leg['sell_price'])}"
                       if open_time else f"今日高抛{leg['qty0']}股@{account.fmt_price(leg['sell_price'])}")
    fallback_reason += f"; 网格{n_grid}/{total_grid}档触发({grid_status})"
    fallback_reason += f"; 按V3纪律{config.V3_CLOSE_EOD}现价闭合反T腿, 保证日内零空仓"
    reason = f"{open_reason} → {fallback_reason}" if open_reason else fallback_reason
    notify.send(
        f"🌙 v3收盘兜底回补·已闭合 {name}",
        "<br>".join([
            head(name, code, p, pct),
            f"📥 兜底买入{rec['qty']}股@{account.fmt_price(rec['price'])} "
            f"(卖价{account.fmt_price(leg['sell_price'])}, "
            f"{'低于卖价' if dev > 0 else '高于卖价(冲高回落失败)'}{abs(dev):.2f}%)",
            notify.colored("✅ 反T腿已全部闭合, 持仓还原", config.C_RED),
            notify.colored(f"💡 操作理由: {reason}", config.C_ORANGE),
            tail(state)]))


def notify_stop_alert(state, code, name, q, line, dry):
    if dry:
        return
    p, pct = q["price"], q.get("pct", 0) or 0
    notify.send(
        f"⚠️ v3止损告警(仅提醒) {name}",
        "<br>".join([
            head(name, code, p, pct),
            notify.colored(notify.bold(f"🚑 已破止损线 {account.fmt_price(line)}"),
                           config.C_GREEN),
            notify.colored("v3策略不清仓: 反T网格回补+兜底即T腿风控, 底仓不动",
                           config.C_GRAY),
            notify.colored("(需恢复清仓保护请将STRAT_V3_EN置False)", config.C_GRAY),
            notify.colored("💡 操作理由: 触发STOP_LOSS_MODE=告警模式, 破止损线后仅推送提示; "
                           "反T腿仍按网格回补+尾盘兜底闭合, T腿风险由回补纪律而非清仓控制",
                           config.C_ORANGE),
            tail(state)]))
