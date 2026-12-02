# -*- coding: utf-8 -*-
"""调仓(逐字迁自quant/engine.py): 常规到期due/持股不足early/特别好机会hot 三种触发 + 建仓
"""
import config_quant as config
from common import quotes
from core import adaptive
from quant import picker
from quant import account
from quant.strategies.base import _is_hot, _is_st
from quant.strategies.cash import _sweep_cash
from quant.strategies.market_gate import _mkt_gate
from quant.strategies.pool import _pool_best, _pool_upsert


def _rebal_trig(state, rep_date, cal):
    """常规调仓触发预判(due/early, 无网络请求): run()用其决定扫描顺序——
    常规调仓日由_rebalance内部扫描, 否则先每日扫描再判"好机会"旁路"""
    if not config.PICK_ENABLED or not cal or rep_date not in cal:
        return ""
    lr = state.get("last_rebal")
    if lr not in cal or (cal.index(rep_date) - cal.index(lr)) >= config.PICK_REBAL:
        return "due"
    n_busy = sum(1 for a in state["accounts"].values()
                 if a["sh"] > 0 or a.get("pending") or a["cash"] > 0)
    if n_busy < config.PICK_MIN_HOLD:
        return "early"
    return ""



def _rebalance(state, rep_date, cal, dry, idx_bars=None, scan=None):
    """调仓日: ①清仓子账户现金归集入池 ②按全局选股规则补入新标的(次日开盘买入)
    触发条件(2026-10-30 弹性调仓): 常规到期due(每PICK_REBAL个交易日) / 持股低于
    下限early(提前补仓) / 候选池特别好机会hot(2026-11-10 用户规则: 忽略调仓日与
    冷却期临时建仓, v3按多因子分PICK_HOT_V3_SCORE判定; 大盘门控关闭时hot不触发);
    在管达上限封顶; v3模式加大盘门控(上证收盘<MA20暂停新开仓, 持仓退出不受影响)
    scan: 非调仓日前置扫描的picker.select结果(好机会旁路复用, 全天仅一次全市场扫描;
    其passing已由_daily_pool_scan入池, 本函数不再重复入池/扫描)
    返回选股结果dict或None(非调仓日)"""
    _sweep_cash(state)
    if not config.PICK_ENABLED or not cal or rep_date not in cal:
        return None
    held = {c for c, a in state["accounts"].items() if a["sh"] > 0}
    # 在管子账户数(持仓/挂单/已分配资金都占位): 弹性调仓的持股口径,
    # 防止挂单未成交时被当作0持股而超额建仓(2026-10-30 用户规则)
    n_busy = sum(1 for a in state["accounts"].values()
                 if a["sh"] > 0 or a.get("pending") or a["cash"] > 0)
    trig = _rebal_trig(state, rep_date, cal)
    if not trig and config.PICK_HOT_EN and n_busy < config.PICK_MAX_HOLD:
        # 好机会(2026-10-30用户规则; 2026-11-10扩展v3+豁免冷却期):
        # 候选池Top标的达标 -> 忽略调仓日临时建仓; 门控关闭时不触发
        # (门控优先于好机会, 避免空烧调仓周期; v2.5模式_mkt_gate恒放行)
        if _mkt_gate(idx_bars, rep_date)[0]:
            top, _zt = _pool_best(state, cal, rep_date)
            if top and _is_hot(top[0]):
                trig = "hot"
    if not trig:
        return None
    state["last_rebal"] = rep_date
    if scan is not None:                        # 好机会旁路: 复用前置扫描结果
        sel = scan
    else:
        try:
            sel = picker.select(held=held, cool_dates=state.get("last_sell", {}))
        except Exception as e:
            print("[量化] 选股失败:", e)
            account.append_log(f"{rep_date} 选股失败: {e}", dry=dry)
            return None
    sel["rep_date"] = rep_date
    sel["trig"] = trig
    sel["trig_txt"] = {"due": "常规调仓",
                       "early": f"持股{n_busy}只<{config.PICK_MIN_HOLD}提前补仓",
                       "hot": "好机会临时建仓"}[trig]
    sel["invested"] = []
    sel["new_closes"] = {p["code"]: p["close"] for p in sel["picks"]}
    # 建仓目标合并: ①手动观察池(用户在holdings_editor维护, 优先分配) ②智能选股picks
    # 已在管理中(持股/挂单/候选待信号有现金)的标的跳过不重复分配
    # 手动观察池合并: 2026-10-20 撤回"共振升级"时一并停用(功能代码与 watchlist.csv 保留,
    # 编辑器页签仍在; 重新启用只需把下面 watch 换回 account.load_watchlist())
    watch = []
    sel["watchlist"] = watch
    targets = []
    # 持仓封顶(2026-10-30 用户规则): 在管达PICK_MAX_HOLD后不再新建仓, 资金留选股池
    max_new = max(0, config.PICK_MAX_HOLD - n_busy)
    for w in watch:
        if _is_st(w.get("name")):
            account.append_log(f"{rep_date} 手动观察池{w.get('name')}为ST股, "
                               f"跳过建仓(死规则)", dry=dry)
            continue
        a = state["accounts"].get(w["code"])
        if a and (a["sh"] > 0 or a.get("pending") or a["cash"] > 0):
            continue
        targets.append({"code": w["code"], "name": w["name"], "src": "手动",
                        "reason": "手动观察池" + (f"·{w['note']}" if w["note"] else ""),
                        "close": None})
    # v3大盘门控: 上证收盘<MA_N -> 本轮暂停新开仓(持仓退出不受影响, 与回测同口径)
    gate_ok, gate_txt = _mkt_gate(idx_bars, rep_date)
    sel["gate_ok"], sel["gate_txt"] = gate_ok, gate_txt
    if not gate_ok:
        account.append_log(f"{rep_date} 大盘门控关闭: {gate_txt}, 本轮暂停新开仓"
                           f"(已持仓标的退出不受影响)", dry=dry)
    if config.PICK_POOL_REAL_EN:
        # 调仓日择优建仓(2026-10-21 用户规则②): 今日扫描先入池, 再从累积候选池择优
        # (好机会旁路复用前置扫描时passing已入池, 跳过防hits双计)
        if scan is None:
            _pool_upsert(state, sel.get("passing") or [], rep_date)
        best, zt_on = _pool_best(state, cal, rep_date)
        sel["zt_mkt"] = zt_on
        if gate_ok:
            for e in best[:max(0, max_new - len(targets))]:
                if _is_st(e.get("name")) or any(t["code"] == e["code"] for t in targets):
                    continue
                sel.setdefault("new_closes", {})[e["code"]] = e["close"]
                if config.PICK_V3_EN:
                    reason = (e.get("reason")
                              or f"多因子{e.get('score', 0):+.2f}"
                              f" | 中期动量{e.get('m120', 0) * 100:+.0f}%"
                              f" | 20日{e['mom'] * 100:+.1f}%"
                              + (" | ⚠连板极端" if e.get("extreme") else ""))
                    reason += f" | 在池上榜{e.get('hits', 1)}次"
                    if trig == "hot":
                        reason += f" | ⭐特别好机会(分≥{config.PICK_HOT_V3_SCORE:.1f}" \
                                  f"豁免调仓日/冷却期)"
                else:
                    reason = (f"{e.get('board_disp') or (e['board_kind_cn'] + '·' + e['board_name'])}"
                              f"{e['board_mom'] * 100:+.1f}% | 个股动量{e['mom'] * 100:+.1f}%"
                              f" | 在池上榜{e.get('hits', 1)}次"
                              + (" | ⚠连板极端" if e.get("extreme") else ""))
                targets.append({"code": e["code"], "name": e["name"], "src": "池选",
                                "reason": reason, "close": e["close"]})
    else:
        for p in sel["picks"]:
            if len(targets) >= max_new:
                break
            if any(t["code"] == p["code"] for t in targets):
                continue
            a = state["accounts"].get(p["code"])
            if a and (a["sh"] > 0 or a.get("pending") or a["cash"] > 0):
                continue
            targets.append({"code": p["code"], "name": p["name"], "src": "选股",
                            "reason": picker.brief_reason(p), "close": p["close"]})
    if config.PICK_LIVE and targets:
        alloc = state.get("pool_cash", 0.0) / len(targets)
        for t in targets:
            code = t["code"]
            ref_close = t["close"]
            if ref_close is None:                       # 手动池标的需取现价判断一手
                try:
                    ref_close = quotes.fetch_kline_bars(code, klt=101, lmt=5)[-1]["close"]
                except Exception as e:
                    account.append_log(f"{rep_date} 观察池 {t['name']}({code}) 取价失败: {e}, "
                                       f"本次分配跳过", dry=dry)
                    continue
                sel.setdefault("new_closes", {})[code] = ref_close
            if alloc < ref_close * config.LOT_MIN * 1.01:
                continue                                # 分摊后不足1手, 放弃
            a = state["accounts"].get(code)
            if a is None:
                a = adaptive.new_leg_state(cash=0.0, shares=0, leg="trend")
                a["name"] = t["name"]
                state["accounts"][code] = a
            a["cash"] = a["cash"] + alloc
            state["pool_cash"] = state.get("pool_cash", 0.0) - alloc
            a["last_date"] = rep_date
            a["pool"] = True
            a["src"] = t["src"]
            if config.PICK_RESON_EN:
                # 共振模式: 入选=入池等信号, 不直接挂单;
                # 之后每日收盘由decide按v2.2(趋势/超跌/冰点)择机, 退出=趋势腿破MA10
                a["pending"] = None
            else:
                a["pending"] = {"act": "BUY_TREND", "signal_date": rep_date,
                                "o_checked": True, "reason": "选股入选"}
            sel["invested"].append({"code": code, "name": t["name"], "src": t["src"],
                                    "alloc": alloc, "reason": t["reason"]})
            account.append_log(
                f"{rep_date} {t['src']}入池 {t['name']}({code}): {t['reason']}; "
                f"分配资金{alloc:,.2f}元, "
                + ("待v2.2信号择机入场" if config.PICK_RESON_EN else "次日开盘买入"), dry=dry)
    btxt = (f"行业板块{sel.get('board_n', 0)}个(全市场)" if sel.get("v3")
            else f"热门板块{len(sel['boards'])}个")
    gtxt = (f", 门控{'放行' if gate_ok else '关闭(' + gate_txt + ')'}"
            if config.PICK_V3_EN and config.PICK_V3_GATE_MA else "")
    account.append_log(
        f"{rep_date} 选股扫描({sel['trig_txt']}, 在管{n_busy}/{config.PICK_MAX_HOLD}): "
        f"{btxt}{gtxt}, 候选{sel['cand_n']}只, "
        f"过门槛{len(sel['passing'])}只, 入选{len(sel['picks'])}只, "
        f"观察池{len(watch)}只, 实际建仓{len(sel['invested'])}只, "
        f"选股池余额{state.get('pool_cash', 0.0):,.2f}",
        dry=dry)
    return sel


# ================= 插件封装 =================
from core.strategy import Action, Strategy  # noqa: E402
from quant.strategies import REGISTRY  # noqa: E402

_TRIG_CN = {"due": "常规调仓日", "early": "持股不足提前补仓"}


@REGISTRY.register
class Rebalance(Strategy):
    name, label, order = "rebalance", "调仓触发与建仓", 30

    def due(self, ctx):
        return _rebal_trig(ctx.state, ctx.rep_date, ctx.cal)

    def build(self, ctx):
        """调仓日扫描并建仓(次日开盘买入); 非调仓日返回None。scan=复用非调仓日的前置扫描"""
        return _rebalance(ctx.state, ctx.rep_date, ctx.cal, ctx.dry,
                          idx_bars=ctx.idx_bars, scan=ctx.scan)

    def evaluate(self, ctx):
        mode = self.due(ctx)
        return [Action("REBALANCE", note=_TRIG_CN[mode])] if mode else []

    def execute(self, ctx, actions):
        ctx.sel = self.build(ctx)
