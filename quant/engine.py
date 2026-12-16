# -*- coding: utf-8 -*-
"""量化独立账户日频引擎: 收盘后运行一次 —— 编排器
(2026-12-02重构: 选股/调仓/候选池/资金归集/信号执行拆为 quant/strategies/ 下的独立插件,
 日报文案拆到 quant/report.py, 本文件只剩流程编排与权益记录; 各步逻辑未改)
流程(严格无未来函数, 与回测run_ps_stock语义一致):
  ①上一交易日收盘决策的pending -> 盘中双窗口择机执行(quant/runner.py: 早盘9:30~10:00/
     尾盘14:30~14:55, 14:55兜底; 协调标记state["day_plan"]), runner未跑时仍以今日开盘价
     兜底(scalp需开盘>=确认位, 否则取消记日志)                                    [entry]
  ②以今日收盘decide -> 存pending待明日; 漏跑多天逐日补跑(成交用信号日+1的历史开盘价)
  ③调仓日(2026-10-30弹性机制: 常规每PICK_REBAL=5个交易日; 持股<3只提前补仓;
     在管达5只封顶不新建仓; 候选池Top动量>=15%的特别好机会可忽略调仓日临时建仓)
     归集"已清仓子账户"的现金到选股池, 并按全局选股规则补入新标的       [cash/rebalance/pool]
幂等: 子账户last_date>=最新bar日期则跳过; 收盘前(15:00前)运行自动丢弃当日形成中bar
输出: quant_state.json状态(含逐日权益) + quant_trades.csv流水 + quant_trades.log日志
      + 微信复盘日报(quant/report.py) + dashboard_quant.html(持仓标的日K与操作点, 每日收盘生成)
单独评估某个策略: python run_strategy.py quant <插件名> [--date 2026-12-02]"""
import copy
import datetime
import os

import config_quant as config
from common import notify, quotes, theme
from quant import account, dashboard, report
from quant.strategies import REGISTRY
from quant.strategies.context import Ctx
from quant.strategies.entry import _drop_forming_bar, _prune_day_plan
from quant.strategies.pool import _pool_best

KLT_DAILY, BARS_LMT = 101, 120      # 日K, 120根(覆盖MA60+动量)


def _short_daily_msg(title, total, chg, n_fills, dash_path=None):
    """日报"已生成"摘要(QUANT_PUSH_TEXT=False): 只报状态与关键数字, 不推正文"""
    chg_txt = f" · 较昨日{chg:+,.2f}" if isinstance(chg, (int, float)) else ""
    lines = [f"总资产 {total:,.2f}{chg_txt}", f"本次成交 {n_fills} 笔"]
    if dash_path:
        lines.append("看板 " + os.path.basename(dash_path))
    return title.replace("日报", "日报已生成"), "<br>".join(lines)


def _record_equity(state, rep_date, total):
    """逐日权益记录(同一日期覆盖), 供dashboard权益曲线; 自2026-10-14起逐日累计"""
    pool = state.get("pool_cash", 0.0)
    pt = {"date": rep_date, "total": round(total, 2),
          "quant": round(total - pool, 2), "pool": round(pool, 2)}
    eq = state.setdefault("equity", [])
    if eq and eq[-1]["date"] == rep_date:
        eq[-1] = pt
    else:
        eq.append(pt)


def run(dry=False, push=True, now=None, dash=True):
    """日频主流程; 返回True(已推送)/False, dry或push=False时返回日报正文(供重出/追加复用)"""
    now = now or datetime.datetime.now()
    state = account.load_state()
    if not state:
        print("量化账户未初始化, 请先运行: python quant_daily.py --init")
        return False
    state.setdefault("pool_cash", state.get("free_cash", 0.0))   # 旧状态迁移: 自由现金入池
    _prune_day_plan(state)             # 双窗口day_plan只留最近3日(防膨胀)
    before = copy.deepcopy(state)      # 推进前快照(昨收): 供dashboard"当日持仓变化"对比
    ctx = Ctx(state, dry, now, klt=KLT_DAILY, lmt=BARS_LMT)
    fills, last_closes, rep_dates, bars_map = (ctx.fills, ctx.last_closes,
                                               ctx.rep_dates, ctx.bars_map)
    # 指数日K一次取回: ①交易日历(调仓判定) ②v2.2冰点左侧的市场收盘序列 ③市场环境信息层
    _ib = []
    try:
        _ib = _drop_forming_bar(
            quotes.fetch_kline_bars(config.REGIME_INDEX_ALIAS,
                                    klt=KLT_DAILY, lmt=BARS_LMT), now)
        ctx.idx_cl = [b["close"] for b in _ib]
        ctx.idx_last = _ib[-1]["dt"][:10] if _ib else ""
        ctx.cal = [b["dt"][:10] for b in _ib]
    except Exception as e:
        print("[量化] 指数日K获取失败(交易日历/冰点左侧停用):", e)
    ctx.idx_bars = _ib
    REGISTRY.get("entry").execute(ctx, None)          # ①②逐子账户推进+生成次日信号
    if not last_closes:
        print("[量化] 无有效行情, 本次运行取消")
        return False
    rep_date = max(d for d in rep_dates if d)
    ctx.rep_date = rep_date
    stale = [c for c, a in state["accounts"].items()
             if a["sh"] > 0 and c not in last_closes]      # 节点拒连导致未取到日K
    ctx.stale = stale
    if stale:
        print(f"[量化] 持仓行情缺失{len(stale)}只: {stale} (按最近一次收盘价估值)")
    # ── 调仓与候选扫描(2026-11-10 重构扫描顺序, 全天仅一次全市场扫描) ──
    # 常规调仓日(due/early): rebalance内部扫描 -> pool复用(旧行为);
    # 非常规调仓日: 先归集+每日扫描刷新候选池(供好机会旁路用当日快照, 池内择优按
    # 归集后口径), 再由rebalance判定"特别好机会"是否临时建仓(复用扫描结果)
    reb, pool, cash = (REGISTRY.get(n) for n in ("rebalance", "pool", "cash"))
    cal, sel, obs = ctx.cal, None, None
    if reb.due(ctx):
        sel = ctx.sel = reb.build(ctx)
        if sel:
            last_closes.update(sel.get("new_closes") or {})
        obs = ctx.obs = pool.scan(ctx, sel=sel)
    else:
        cash.sweep(ctx)
        obs = ctx.obs = pool.scan(ctx, sel=None)
        ctx.scan = obs[3] if obs else None
        sel = ctx.sel = reb.build(ctx)
        if sel:
            last_closes.update(sel.get("new_closes") or {})
            if obs and sel.get("invested"):
                # 好机会建仓后重算池内择优展示(剔除已建仓, 与调仓日口径一致)
                inv = {x["code"] for x in sel["invested"]}
                obs_best, _zt = _pool_best(state, cal, rep_date, extra_exclude=inv)
                obs = ctx.obs = (obs[0], obs_best, obs[2], obs[3])
    if config.THEME_EN:                        # 主线判定(收盘后更新并落盘, 次日选股生效)
        try:
            ctx.theme = theme.refresh(rep_date, now=now)
        except Exception as e:
            print(f"[量化] 主线判定失败(沿用上次结果): {e}")
            ctx.theme = theme.current()
    plans = report._build_plans(state, bars_map, cal, rep_date)
    rebal_info = report._rebal_info(state, cal, rep_date)
    menv = None                                   # 市场环境(信息层): 失败不阻断主流程
    try:
        menv = report._mkt_env(state, _ib, rep_date)
    except Exception as e:
        print("[量化] 市场环境(信息层)生成失败:", e)
    mview = None                                  # 大盘研判(信息层): 失败不阻断主流程
    try:
        from common import mkt_view
        mview = mkt_view.view(asof=str(rep_date))
    except Exception as e:
        print("[量化] 大盘研判(信息层)生成失败:", e)
    mflow = None                                  # 主线演变脉络(信息层): 同上
    try:
        from common import mainline_flow
        mflow = mainline_flow.build(days=5, save=True)
    except Exception as e:
        print("[量化] 主线演变脉络生成失败:", e)
    idle_reason = report._idle_cash_reason(state, cal, rep_date, sel=sel, menv=menv)
    # 日级量价标签(2026-12-13): 与dashboard看板同口径, 信息层不参与决策
    try:
        from common import labels as labels_mod
        labels = {c: labels_mod.daily_labels(b) for c, b in bars_map.items() if b}
    except Exception as e:
        print("[量化] 日级标签计算失败(不影响日报):", e)
        labels = {}
    body, total, chg = report.build_report(state, fills, last_closes, rep_date, sel, stale, plans,
                                           obs=obs, cal=cal, menv=menv, theme=ctx.theme,
                                           mview=mview, mflow=mflow, labels=labels)
    _record_equity(state, rep_date, total)          # 逐日权益(供dashboard画曲线)
    account.append_log(
        f"===== 量化日报 {rep_date} ===== 总资产{total:,.2f} "
        f"本次成交{len(fills)}笔 选股池{state.get('pool_cash', 0.0):,.2f}", dry=dry)
    account.save_state(state, dry=dry)
    dash_path = None
    if dash:                                        # dashboard是产物不是状态, 干跑也生成便于预览
        try:
            dash_path = dashboard.build(state, bars_map=bars_map, fills=fills,
                                        rep_date=rep_date, sel=sel, now=now,
                                        before=before, plans=plans,
                                        rebal_info=rebal_info, obs=obs, menv=menv,
                                        idle_reason=idle_reason,
                                        mview=mview, mflow=mflow)
        except Exception as e:
            print("[量化] dashboard生成失败:", e)
    title = f"📊 量化独立账户日报 {rep_date}"
    if dry or not push:
        print(f"[{'DRY' if dry else 'NO-PUSH'}] {title}")
        for code in sorted(state["accounts"]):
            a = state["accounts"][code]
            p = a.get("pending")
            print(f"  {a['name']}({code}): 持股{a['sh']} 现金{a['cash']:,.2f} "
                  f"信号:{(p['act'] + ' ' + p.get('reason', '')) if p else ('持有' if a['sh'] else '观望')}")
        if fills:
            for r in fills:
                print(f"  成交 {r['date']} {r['side']} {r['name']} {r['qty']}@{r['price']:.3f} {r['reason']}")
        if sel:
            print(f"  [选股] 板块: " + (f"{sel.get('board_n', 0)}个行业板(全市场)"
                  if sel.get("v3")
                  else str([(b['kind_cn'], b['name']) for b in sel['boards']])))
            print(f"  [选股] 候选{sel['cand_n']} 过门槛{len(sel['passing'])} "
                  f"入选{[(p['name'], p['code']) for p in sel['picks']]} "
                  f"建仓{[(x['name'], round(x['alloc'])) for x in sel['invested']]}")
            if sel.get("gate_txt"):
                print(f"  [选股] 大盘门控: {sel['gate_txt']}"
                      f"{'(放行)' if sel.get('gate_ok', True) else '(闭门暂停新开仓)'}")
            print(f"  [选股] 剔除 {sel['skip']} 选股池 {state.get('pool_cash', 0.0):,.2f}")
        else:
            print("  [选股] 本轮非调仓日")
        if obs and obs[0]:
            pool_txt = ", ".join(f"{e['name']}{e['mom'] * 100:+.1f}%" for e in obs[0])
            print(f"  [观察池] 展示前{len(obs[0])}只: {pool_txt}")
            if obs[1] is not None:
                print(f"  [观察池] 调仓日择优模拟: {[e['name'] for e in obs[1]]}")
        if config.THEME_EN and ctx.theme:
            print(f"  [主线] {theme.summarize(ctx.theme)}"
                  f"(判定日{ctx.theme['date']}, 成分股{len(ctx.theme.get('members') or [])}只)")
        if menv and menv.get("idx"):
            _mi = menv["idx"]
            _up = sum(1 for r in menv["rows"] if r["above"])
            print(f"  [市场环境] 上证收{_mi['close']:.0f} "
                  f"(MA20{'上▲' if _mi['ma20'] and _mi['close'] >= _mi['ma20'] else '下▼'}); "
                  f"持仓板块MA20上方 {_up}/{len(menv['rows'])}")
        print(f"  总资产 {total:,.2f} (策略市值 "
              f"{total - state.get('pool_cash', 0.0):,.2f} + 选股池 "
              f"{state.get('pool_cash', 0.0):,.2f})")
        if dash_path:
            print(f"  dashboard -> {dash_path}")
        return body            # 2026-11-23: dry分支返回报告正文(供重出/追加消息面复用)
    # 推送分流(2026-12-09 用户要求): QUANT_PUSH_TEXT=False 时只发"日报已生成"摘要,
    # 正文仍全量生成并写入看板/归档, 仅省掉微信文字版
    if getattr(config, "QUANT_PUSH_TEXT", True):
        notify.send(title, body)
    else:
        notify.send(*_short_daily_msg(title, total, chg, len(fills or []), dash_path))
    if dash_path:
        account.append_log(f"{rep_date} dashboard -> {dash_path}", dry=dry)
    return True
