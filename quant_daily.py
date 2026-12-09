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
    return 0 if engine.run(dry=args.dry, push=not args.no_push,
                           dash=not args.no_dashboard) else 1


if __name__ == "__main__":
    sys.exit(main())
