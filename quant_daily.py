# -*- coding: utf-8 -*-
"""量化子系统入口: 以持仓快照为期初, v2.2双模策略日频自动交易+复盘日报推送
与 T 子系统(main.py / sim_state.json)完全独立, 可同时运行
用法:
  python quant_daily.py --init [--force]   从持仓CSV(data/quant/holdings.csv)初始化子账户
  python quant_daily.py --dry              干跑: 推进+打印+dashboard, 不写状态不推送
  python quant_daily.py [--no-push]        收盘后日跑: 推进+记日志+推送复盘日报+生成dashboard
  python quant_daily.py --no-dashboard      同上但不生成dashboard_quant.html
建议每个交易日15:15由 stop.ps1(计划任务 StockMonitor_Stop)自动触发"""
import argparse
import datetime
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from quant import account, engine


def _wait_eod_settled():
    """自动收盘跑已改在15:15触发(数据早已落定, 本函数仅作安全网):
    若手动在15:00~15:03窗口内运行, 仍等待到15:03再取数——
    东财/腾讯日K在15:00收盘竞价后需数秒~数分钟合并收盘成交,
    15:01整取到的当日bar收盘价可能仍是竞价前价格(2026-10-21实测偏差+0.1~0.3%)"""
    now = datetime.datetime.now()
    if now.weekday() >= 5:
        return
    target = now.replace(hour=15, minute=3, second=0, microsecond=0)
    if datetime.time(15, 0) <= now.time() < datetime.time(15, 3):
        wait = (target - now).total_seconds()
        print(f"[EOD] 等待收盘数据落定 {wait:.0f}s (至15:03)...")
        time.sleep(max(wait, 0))


def _wait_kline_ready(timeout_min=95):
    """2026-12-22: 等日K源真正出当日数据再跑日频引擎
    背景: 12-21 15:15 data源故障时, 日K缓存/接口停在12-14~12-18, 候选池用旧数据重算却盖了
    12-21日期。探测上证指数日K: 末根日期==今天才放行; 否则每60s重试, 超时后照常执行
    (届时 picker 的数据日期守卫会跳过滞后标的, 不会再写入旧数据)"""
    now = datetime.datetime.now()
    if now.weekday() >= 5 or now.time() < datetime.time(15, 0):
        return
    try:
        from common import quotes
        import config_quant as _cq
        probe = getattr(_cq, "REGIME_INDEX_ALIAS", "999999")
    except Exception:
        return
    today = now.strftime("%Y-%m-%d")
    deadline = time.time() + timeout_min * 60
    waited = 0
    while True:
        try:
            bars = quotes.fetch_kline_bars(probe, klt=101, lmt=5) or []
            last = str(bars[-1].get("dt") or "")[:10] if bars else ""
        except Exception as e:
            last = ""
            print(f"[EOD] 日K就绪探测失败: {e}")
        if last == today:
            if waited:
                print(f"[EOD] 日K已就绪({today}), 已等待{waited}s")
            return
        if time.time() >= deadline:
            print(f"[EOD] 等待日K就绪超时({timeout_min}min, 最新={last or '无'} != {today}), "
                  f"继续执行(滞后标的将被跳过)")
            return
        print(f"[EOD] 日K尚未更新到{today}(最新={last or '无'}), 60s后重试...")
        time.sleep(60)
        waited += 60


def main():
    p = argparse.ArgumentParser(description="量化独立账户(v2.1双模策略)")
    p.add_argument("--init", action="store_true", help="从持仓CSV初始化子账户")
    p.add_argument("--force", action="store_true", help="允许覆盖已有量化状态")
    p.add_argument("--dry", action="store_true", help="干跑(不写文件不推送)")
    p.add_argument("--no-push", action="store_true", help="只记录不推送微信")
    p.add_argument("--no-dashboard", action="store_true",
                   help="不生成 dashboard_quant.html")
    args = p.parse_args()
    # 临时暂停开关(2026-12-09): data/quant/_skip_YYYYMMDD.flag 存在则跳过当日日跑,
    # 用于"改版期间先不发旧版日报"; 推进/推送/dashboard 全部跳过, 不推进账户状态
    import os
    skip = os.path.join(os.path.dirname(account.STATE_PATH),
                        "_skip_" + datetime.date.today().strftime("%Y%m%d") + ".flag")
    if os.path.exists(skip):
        print(f"[暂停] 检测到 {os.path.basename(skip)}, 今日量化日跑跳过(不推进/不推送/不看板)")
        return 0
    _wait_eod_settled()                 # 收盘自动跑等待数据落定(手动跑不受影响)
    if args.init:
        import os
        if os.path.exists(account.STATE_PATH) and not args.force:
            print("量化状态已存在, 如需重建请加 --force (将清空策略状态重新起步)")
            return 1
        st = account.init_state()
        account.save_state(st, dry=args.dry)
        print("初始化完成" + ("(dry未落盘)" if args.dry else
                            f", 状态文件: {account.STATE_PATH}"))
        return 0
    # 看板"回测对照"数据由入口注入(quant不直接引用backtest; backtest不可用时看板降级为纯实盘页)
    try:
        from backtest import daily as bt
        from quant import dashboard
        dashboard.set_backtest_provider(bt.dashboard_payload)
    except Exception as e:
        print("[量化] 回测对照数据源不可用, 看板降级为纯实盘页:", e)
    _wait_kline_ready()                 # 2026-12-22: 等日K出当日数据再跑(防候选池用旧数据盖新日期)
    return 0 if engine.run(dry=args.dry, push=not args.no_push,
                           dash=not args.no_dashboard) else 1


if __name__ == "__main__":
    sys.exit(main())
