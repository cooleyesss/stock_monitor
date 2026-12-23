# -*- coding: utf-8 -*-
"""次日信号执行(逐字迁自quant/engine.py): _advance 推进子账户到最新bar ——
昨日收盘信号->盘中双窗口(quant/runner.py)或今日开盘价兜底成交 -> 收盘经core.adaptive.decide生成次日信号;
含ST买入硬拦截、形成中bar丢弃、day_plan裁剪。盘中双窗口执行器见 quant/runner.py(同一入口的两段)
"""
import config_quant as config
from core import adaptive
from core.indicators import build_ind
from quant import account
from quant.strategies.base import _is_st


def _drop_forming_bar(bars, now):
    """当日bar在15:00前为形成中, 丢弃以保证只用已收盘数据"""
    if bars and bars[-1]["dt"][:10] == now.strftime("%Y-%m-%d") and now.hour < 15:
        return bars[:-1]
    return bars


def _cancel_reason(acct, p, o):
    if p["act"] == "SELL":
        return "持股不足一手, 卖出跳过"
    if p["act"] == "BUY_SCALP" and p.get("need") is not None and o < p["need"]:
        return f"开盘{o:.3f}<确认位{p['need']:.2f}, 超跌信号取消"
    return "资金不足/不足一手, 买入放弃"


def _day_plan_pick(state, acct, code, date, fills, dry):
    """双窗口协调(2026-10-26): 该日该票信号若已被盘中runner处理(filled/cancelled)
    则返回True(引擎跳过开盘价补成交); filled仅补展示与兜底登记(资金/费用簿记已在
    盘中由runner完成, 此处登记幂等); 无记录/仍pending返回False走原开盘价兜底"""
    dp = (state.get("day_plan") or {}).get(date, {}).get(code)
    if not dp or dp.get("status") == "pending":
        return False
    rec = dp.get("rec")
    if dp.get("status") == "filled" and rec:
        fills.append(rec)               # 仅日报展示
        if rec["side"] == "SELL" and acct["sh"] == 0:
            acct["cost"] = 0.0          # 兜底登记(runner已做, 幂等); 防picker冷却失效
            state.setdefault("last_sell", {})[code] = rec["date"]
        account.append_log(f"{date} 盘中已成交(双窗口): "
                           f"{'买入' if rec['side'] == 'BUY' else '卖出'} "
                           f"{acct['name']}({code}) {rec['qty']}股@{rec['price']:.3f} "
                           f"[{dp.get('note') or ''}]", dry=dry)
    else:
        account.append_log(f"{date} 盘中已取消(双窗口): {acct['name']}({code}) "
                           f"{dp.get('act') or ''} [{dp.get('note') or ''}]", dry=dry)
    acct["pending"] = None
    return True


def _prune_day_plan(state):
    """day_plan只留最近3个交易日(防状态文件膨胀)"""
    dp = state.get("day_plan") or {}
    if len(dp) > 3:
        for k in sorted(dp)[:-3]:
            dp.pop(k)


def _advance(state, acct, code, bars, fills, dry, mkt_cl=None):
    """推进一个子账户到最新bar; 返回新处理的最大日期(无推进返回None)
    mkt_cl=指数收盘序列(与bars位置对齐, v2.2冰点左侧判定; None=该维度停用)"""
    dates = [b["dt"][:10] for b in bars]
    last = (acct.get("last_date") or "")[:10]
    if last:
        if last not in dates:
            print(f"[量化] {acct['name']}({code}) last_date={last}超出K线窗口, "
                  f"跳过(连续缺跑过久需人工检查)")
            return None
        start = dates.index(last) + 1
    else:   # 初始化后首跑: 从快照日(含)收盘开始决策
        start = next((k for k, d in enumerate(dates) if d >= state["init_date"]),
                     len(bars))
    if start >= len(bars):
        return None                        # 已是最新, 幂等跳过
    ind = build_ind(bars)
    for i in range(max(start, 1), len(bars)):
        p = acct.get("pending")            # ①昨日收盘信号 -> 盘中双窗口/今日开盘价兜底
        if _day_plan_pick(state, acct, code, dates[i], fills, dry):
            p = None                        # 盘中runner已处理(filled/cancelled), 跳过补成交
        if p and p["act"].startswith("BUY") and _is_st(acct.get("name")):
            account.append_log(f"{dates[i]} {acct['name']}({code}): ST股买入硬拦截, "
                               f"{p['act']}信号取消(死规则)", dry=dry)
            p = None
            acct["pending"] = None
        if p and p["act"].startswith("BUY") and getattr(config, "ENTRY_CHAND_GUARD", False):
            # 2026-12-23方案A: 开盘买入前复核吊灯线(上一完整交易日), 开盘价<=线则取消买入
            _ch = None
            try:
                from quant.strategies import intraday_watch as _iw
                _ch = _iw.chand_line(bars[:i], dates[i])
            except Exception:
                _ch = None
            if _ch is not None and bars[i]["open"] <= _ch:
                account.append_log(
                    f"{dates[i]} 开盘 取消 {acct['name']}({code}) {p['act']}信号: "
                    f"开盘{bars[i]['open']:.2f}已跌破吊灯线{_ch:.2f}, 不买入", dry=dry)
                acct["pending"] = None
                p = None
        if p:
            rec = adaptive.apply_fill(acct, code, acct["name"], dates[i],
                                      bars[i]["open"], p,
                                      check_open=not p.get("o_checked"))
            if rec:
                rec["ts"] = "09:30:00"      # 开盘价成交(历史操作记录用)
                old_sh = acct["sh"] - rec["qty"] if rec["side"] == "BUY" else 0
                if rec["side"] == "BUY" and acct["sh"] > 0:
                    acct["cost"] = round((acct["cost"] * old_sh + rec["amount"]
                                          + rec["fee"]) / acct["sh"], 4)
                elif rec["side"] == "SELL" and acct["sh"] == 0:
                    acct["cost"] = 0.0
                    state.setdefault("last_sell", {})[code] = rec["date"]
                state["cum_fee"] = state.get("cum_fee", 0) + rec["fee"]
                fills.append(rec)
                account.append_trade(rec, acct["cash"], dry=dry)
            else:
                account.append_log(f"{dates[i]} 开盘 取消 {acct['name']}({code}) "
                                   f"{p['act']}信号: {_cancel_reason(acct, p, bars[i]['open'])}",
                                   dry=dry)
                print(f"[量化] {acct['name']}({code}) {p['act']}未成交: "
                      f"{_cancel_reason(acct, p, bars[i]['open'])}")
            acct["pending"] = None
        o_nxt = bars[i + 1]["open"] if i + 1 < len(bars) else None   # ②收盘决策
        d = adaptive.decide(acct, ind, bars, i, o=o_nxt, mkt_cl=mkt_cl)
        if d and d["act"].startswith("BUY") \
                and acct["cash"] < bars[i]["close"] * config.LOT_MIN * 1.01:
            # 资金已归集入选股池的空仓账户: decide重新发出的BUY信号无资金支撑,
            # 不挂单(避免日报出现"0持股+现金0+买入信号"与选股池资金脱节的假信号),
            # 待调仓日资金重新分配后再由信号入场
            account.append_log(
                f"{dates[i]} {acct['name']}({code}) {d['act']}信号挂起: "
                f"子账户现金{acct['cash']:,.2f}不足1手(资金在选股池, 调仓日分配)",
                dry=dry)
            print(f"[量化] {acct['name']}({code}) {d['act']}信号挂起: "
                  f"现金不足1手, 待调仓日分配资金")
            d = None
        if d:
            d["signal_date"] = dates[i]
            d["o_checked"] = o_nxt is not None
            acct["pending"] = d
        acct["last_date"] = dates[i]
    return acct["last_date"]


# ================= 插件封装 =================
from core.strategy import Action, Strategy  # noqa: E402
from quant.strategies import REGISTRY  # noqa: E402


@REGISTRY.register
class Entry(Strategy):
    name, label, order = "entry", "次日信号执行", 5

    def evaluate(self, ctx):
        """当前挂着的次日信号(只读)"""
        out = []
        for code, a in sorted(ctx.state["accounts"].items()):
            p = a.get("pending")
            if p:
                out.append(Action(p["act"], side="SELL" if p["act"] == "SELL" else "BUY",
                                  note=f"{a['name']}({code}) {p.get('reason', '')}"))
        return out

    def execute(self, ctx, actions):
        ctx.advance_all()
