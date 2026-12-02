# -*- coding: utf-8 -*-
"""单独运行任一策略插件(只打印它给出的动作, 不落账、不推送)
=========================================================================
用法:
  python run_strategy.py quant|ttrade                     列出该子系统全部插件
  python run_strategy.py ttrade <插件名> [--code 600557] [--date 2026-12-02 --at 10:30]
  python run_strategy.py quant <插件名> [--date 2026-12-02]
  python run_strategy.py ttrade <定时任务名> --run [--at 09:26]   执行定时任务(强制dry)
安全: 本入口永远不写账本、不发微信 —— account.execute_* 被拦截, notify.send 只打印标题,
状态只读入内存(改动随进程结束丢弃)。--date/--at 指定回放时刻(默认现在), 行情取实时快照。"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _shield():
    """拦截落账与推送"""
    from common import notify
    from ttrade import account as tacc
    from quant import account as qacc

    def _no(*a, **k):
        raise RuntimeError("run_strategy禁止落账(只打印动作)")
    notify.send = lambda title, content="", **k: print(f"  [通知已拦截] {title}")
    for m in (tacc, qacc):
        m.execute_buy, m.execute_sell = _no, _no
        for fn in ("save_state", "append_trades_csv", "append_trade_log"):
            if hasattr(m, fn):
                setattr(m, fn, _no)


def _list(reg, sub):
    print(f"\n== {sub} 策略插件 ==")
    for s in sorted(reg.all(), key=lambda s: s.order):
        print(f"  {s.name:<18} {s.label}")


def _now(args):
    d = args.date or datetime.date.today().isoformat()
    hh, mm = (args.at or datetime.datetime.now().strftime("%H:%M")).split(":")
    return datetime.datetime.fromisoformat(d) + datetime.timedelta(
        hours=int(hh), minutes=int(mm))


def _run_ttrade(inst, args):
    from common import quotes
    from ttrade import state as tstate
    from ttrade import config_ttrade as config
    from ttrade.strategies.jobs import JobCtx, JobStrategy
    from ttrade import ttrade_v3
    state = json.load(open(config.STATE_PATH, encoding="utf-8"))
    now = _now(args)
    if isinstance(inst, JobStrategy):
        ctx = JobCtx(state, now, True, tstate.load_t_plan())
        for a in inst.evaluate(ctx):
            print(f"  {a}")
        if args.run:
            print("  -> 执行(dry, 不落账):")
            inst.execute(ctx, [])
        return
    codes = [c for c, p in state.get("positions", {}).items() if p.get("shares", 0) > 0]
    code = args.code or (codes[0] if codes else "")
    if not code:
        print("无持仓, 请用 --code 指定代码")
        return
    plan = tstate.load_t_plan().get(code) or {"name": code}
    q = quotes.fetch_quotes([code]).get(code)
    if not q:
        print(f"取不到 {code} 行情")
        return
    ctx = ttrade_v3.prepare_ctx(state, code, plan, q, now, dry=True)
    if ctx is None:
        print(f"{code}: 无T区计划且无急拉, 本轮无事可做")
        return
    ctx.load_leg()
    print(f"{ctx.name}({code}) {now:%Y-%m-%d %H:%M} 现价{ctx.p:.2f} "
          f"VWAP{ctx.vwap and round(ctx.vwap, 2)} 乖离{ctx.dev * 100:+.2f}% "
          f"环境[平开弃做={ctx.env['flat']} 单边下跌={ctx.env['one_way_dn']}] "
          f"ML={ctx.mlp} 未回补腿={ctx.leg and ctx.leg.get('qty')}")
    if not inst.enabled(ctx):
        print("  插件已关闭(见对应config的开关)")
        return
    acts = inst.evaluate(ctx)
    print("\n".join(f"  {a}" for a in acts) if acts else "  (本轮无动作)")


def _run_quant(inst, args):
    """quant插件单独评估: 进出场规则(逐子账户按最新日K评估) / 流程阶段(只评估不执行)"""
    import config_quant as config
    from core import adaptive
    from core.indicators import build_ind
    from common import quotes
    from quant import account
    from quant.strategies import context as qctx
    state = account.load_state()
    now = _now(args)
    ctx = qctx.Ctx(state, True, now)
    try:
        ctx.idx_bars = quotes.fetch_kline_bars(config.REGIME_INDEX_ALIAS, klt=101, lmt=120) or []
        ctx.cal = [b["dt"][:10] for b in ctx.idx_bars]
    except Exception as e:
        print(f"指数日K获取失败(门控/日历不可用): {e}")
    if isinstance(inst, adaptive.Rule):
        for code, acct in sorted(state["accounts"].items()):
            bars = quotes.fetch_kline_bars(code, klt=101, lmt=120) or []
            if len(bars) < 2:
                print(f"  {acct['name']}({code}): 日K不足")
                continue
            sig = adaptive.Sig(acct, build_ind(bars), bars, len(bars) - 1, None, None)
            if not inst.enabled(sig):
                print(f"  {acct['name']}({code}): 不适用(持股{acct['sh']} "
                      f"{'趋势腿' if acct['sh_tr'] else 'scalp腿'})")
                continue
            d = inst.evaluate(sig)
            d = None if d is adaptive.BLOCK else d
            print(f"  {acct['name']}({code}): "
                  + (f"{d['act']} {d.get('reason', '')}" if d else "无信号"))
        return
    ctx.rep_date = args.date or (ctx.cal[-1] if ctx.cal else now.date().isoformat())
    if not inst.enabled(ctx):
        print("  插件已关闭(见 config_quant 对应开关)")
        return
    acts = inst.evaluate(ctx)
    print("\n".join(f"  {a}" for a in acts) if acts else "  (本轮无动作)")


def main():
    ap = argparse.ArgumentParser(description="单独运行策略插件(不落账)")
    ap.add_argument("subsystem", choices=["quant", "ttrade"])
    ap.add_argument("name", nargs="?", help="插件名; 省略=列出全部")
    ap.add_argument("--code", help="ttrade: 股票代码(默认第一只持仓)")
    ap.add_argument("--date", help="回放日期 YYYY-MM-DD(默认今天)")
    ap.add_argument("--at", help="回放时刻 HH:MM(默认现在)")
    ap.add_argument("--dry", action="store_true", help="兼容参数(本入口恒为dry)")
    ap.add_argument("--run", action="store_true", help="定时任务类插件: 执行(强制dry)")
    args = ap.parse_args()
    _shield()
    if args.subsystem == "ttrade":
        import ttrade.strategies as pkg
    else:
        import quant.strategies as pkg
    if not args.name or args.name == "list":
        _list(pkg.REGISTRY, args.subsystem)
        return 0
    inst = pkg.REGISTRY.get(args.name)
    print(f"== {args.subsystem}/{inst.name} {inst.label} ==")
    if args.subsystem == "ttrade":
        _run_ttrade(inst, args)
    else:
        _run_quant(inst, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
