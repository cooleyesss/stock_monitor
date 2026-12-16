# -*- coding: utf-8 -*-
"""每日收盘后刷新日级标签(15:05 触发, 由 dashboard_server 定时线程调用)

做两件事:
  1. 对 ttrade 持仓 + quant 持仓/候选 的日K缓存强制 refresh=True
     (同时更新磁盘 + 进程内 _K180_MEM, 看板下次请求即读到最新, 无需重启)
  2. 基于刷新后的日K计算 daily_labels, 打印每只的日级标签供核对

可单独命令行触发:  python eod_refresh.py
失败的股票会重试(默认3轮, 间隔3秒); 全部失败抛 RuntimeError 交由调度层延时重试。
"""
import datetime
import json
import os
import sys

import config_common as config
from common import quotes as q
from common import labels as L


def _collect_codes():
    """收集需要刷新日K的代码: ttrade持仓 + quant持仓/候选"""
    codes = set()
    # ttrade 持仓
    try:
        st = json.load(open(config.STATE_PATH, encoding="utf-8")) or {}
        codes.update((st.get("positions") or {}).keys())
    except Exception:
        pass
    # quant 持仓 + 候选池
    try:
        from quant import account as qacc
        qst = json.load(open(qacc.STATE_PATH, encoding="utf-8")) or {}
        codes.update((qst.get("accounts") or {}).keys())
        codes.update((qst.get("cand_pool") or {}).keys())
    except Exception:
        pass
    return sorted(c for c in codes if c)


def refresh_eod_labels(codes=None, retry=3, log=print):
    """刷新日K缓存并计算日级标签。返回 {code: label} 摘要。
    若所有股票都失败则抛 RuntimeError(调度层据此延时重试)。"""
    codes = codes or _collect_codes()
    if not codes:
        log("[EOD] 无持仓/候选代码, 跳过")
        return {}

    log(f"[EOD] 开始刷新 {len(codes)} 只日K: {codes}")
    result = {}
    ok, fail = 0, 0
    for code in codes:
        bars = None
        last_err = None
        for attempt in range(retry):
            try:
                bars = q.fetch_kline_bars_cached(code, klt=101, lmt=120,
                                                 refresh=True)
                if bars:
                    break
            except Exception as e:
                last_err = e
            import time
            time.sleep(3)
        if not bars:
            fail += 1
            log(f"[EOD]   {code} 刷新失败: {last_err}")
            continue
        try:
            lb = L.daily_labels(bars)
            day = lb.get("primary") or "-"
            last_dt = (bars[-1].get("dt") or "")[:10]
            result[code] = day
            ok += 1
            log(f"[EOD]   {code} last={last_dt} close={bars[-1].get('close')} "
                f"日级={day}")
        except Exception as e:
            fail += 1
            log(f"[EOD]   {code} 标签计算失败: {e}")

    log(f"[EOD] 完成: 成功 {ok}, 失败 {fail}")
    if ok == 0:
        raise RuntimeError(f"全部 {len(codes)} 只刷新失败")
    return result


def main():
    print(f"=== EOD 刷新触发 {datetime.datetime.now():%Y-%m-%d %H:%M:%S} ===")
    try:
        refresh_eod_labels()
        print("=== EOD 刷新成功 ===")
    except Exception as e:
        print(f"=== EOD 刷新失败: {e} ===")
        sys.exit(1)


if __name__ == "__main__":
    main()
