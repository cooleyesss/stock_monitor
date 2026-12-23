# -*- coding: utf-8 -*-
"""每日收盘后刷新日级标签(15:05 触发, 由 dashboard_server 定时线程调用)

做两件事:
  1. 对 ttrade 持仓 + quant 持仓/候选 的日K缓存做增量刷新(截至当日收盘)
     (同时更新磁盘 + 进程内 _K180_MEM, 看板下次请求即读到最新, 无需重启)
  2. 基于刷新后的日K计算 daily_labels, 打印每只的日级标签供核对

断点续传(2026-12-18 新增):
  - 进度落盘 data/ttrade/eod_refresh_state.json: {"date","done":[...],"failed":{...}}
  - 已确认拿到当日收盘bar的股票记入 done, 重试时直接跳过(不重复请求)
  - 缓存里已是当日完整收盘bar(eod_saved)的股票免网络直接记 done
  - 刷新走 refresh=False 的增量拉取: 收盘后 _k180_fresh 会自动强制增量(只补尾部,
    不再整段重建200根), 避免一次拉太多触发数据源熔断
  - 单只失败仅记 failed; 本轮结束后若仍有未完成股票抛 RuntimeError, 调度层
    5 分钟后断点重试(只重试未完成的那部分)

可单独命令行触发:  python eod_refresh.py [--reset]
"""
import datetime
import json
import os
import sys
import time

import config_common as config
from common import quotes as q
from common import labels as L

_CHECKPOINT = os.path.join(config.TT_DATA_DIR, "eod_refresh_state.json")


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


def _load_ckpt(td):
    """读取当日断点; 日期不是今天就重置为空进度"""
    try:
        with open(_CHECKPOINT, encoding="utf-8") as f:
            ck = json.load(f)
    except Exception:
        ck = {}
    if not isinstance(ck, dict) or ck.get("date") != td:
        ck = {"date": td, "done": [], "failed": {}}
    ck.setdefault("done", [])
    ck.setdefault("failed", {})
    return ck


def _save_ckpt(ck):
    try:
        os.makedirs(os.path.dirname(_CHECKPOINT), exist_ok=True)
        tmp = _CHECKPOINT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ck, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _CHECKPOINT)
    except Exception as e:
        print(f"[EOD] 断点文件写入失败: {e}")


def _cache_has_eod(code, td):
    """缓存里是否已有当日完整收盘bar(eod_saved=True, 免网络)"""
    try:
        rec = q._k180_load(code) or {}
        bars = rec.get("bars") or []
        return bool(bars
                    and str(bars[-1].get("dt", ""))[:10] == td
                    and rec.get("eod_saved"))
    except Exception:
        return False


def _labels_of(codes, td, log=print):
    """从缓存读取日K计算日级标签(不联网), 打印并返回 {code: label}"""
    result = {}
    for code in codes:
        try:
            rec = q._k180_load(code) or {}
            bars = rec.get("bars") or []
            if not bars:
                continue
            lb = L.daily_labels(bars)
            day = lb.get("primary") or "-"
            last_dt = str(bars[-1].get("dt", ""))[:10]
            result[code] = day
            flag = "" if last_dt == td else f" (警告: 末根={last_dt} 非今日)"
            log(f"[EOD]   {code} last={last_dt} close={bars[-1].get('close')} "
                f"日级={day}{flag}")
        except Exception as e:
            log(f"[EOD]   {code} 标签计算失败: {e}")
    return result


def refresh_eod_labels(codes=None, retry=3, log=print):
    """断点续传刷新日K缓存并计算日级标签。返回 {code: label} 摘要。
    本轮仍有未完成(失败)股票时抛 RuntimeError(调度层据此 5 分钟后断点重试)。"""
    codes = codes or _collect_codes()
    if not codes:
        log("[EOD] 无持仓/候选代码, 跳过")
        return {}

    td = datetime.date.today().strftime("%Y-%m-%d")
    ck = _load_ckpt(td)
    done = set(ck["done"])
    pending = [c for c in codes if c not in done]
    if not pending:
        log(f"[EOD] {td} 全部 {len(codes)} 只已完成(断点续传), 跳过")
        return _labels_of(codes, td, log)

    log(f"[EOD] {td} 开始刷新日K: 待处理 {len(pending)}/{len(codes)} 只"
        f"(已完成 {len(done)}): {pending}")
    ok = 0
    for code in pending:
        # 1) 缓存已是当日完整收盘bar -> 免网络直接记完成
        if _cache_has_eod(code, td):
            done.add(code)
            ck["done"] = sorted(done)
            ck["failed"].pop(code, None)
            _save_ckpt(ck)
            ok += 1
            log(f"[EOD]   {code} 缓存已是当日完整bar, 跳过网络")
            continue
        # 2) 增量刷新(收盘后 _k180_fresh 自动强制增量, 只补尾部不整段重建)
        bars = None
        last_err = None
        for attempt in range(retry):
            try:
                bars = q.fetch_kline_bars_cached(code, klt=101, lmt=120,
                                                 refresh=False)
                if bars and str(bars[-1].get("dt", ""))[:10] == td:
                    break
                tail = str(bars[-1].get("dt", ""))[:10] if bars else "空"
                last_err = f"末根仍是 {tail}, 尚未出今日收盘bar"
                bars = None
            except Exception as e:
                last_err = e
                bars = None
            time.sleep(3)
        if not bars:
            ck["failed"][code] = str(last_err)
            _save_ckpt(ck)
            log(f"[EOD]   {code} 本轮未完成: {last_err}")
            continue
        done.add(code)
        ck["done"] = sorted(done)
        ck["failed"].pop(code, None)
        _save_ckpt(ck)
        ok += 1

    res = _labels_of(codes, td, log)
    left = [c for c in codes if c not in done]
    log(f"[EOD] 本轮完成 {ok} 只, 累计 {len(done)}/{len(codes)}, 未完成 {len(left)}")
    if left:
        raise RuntimeError(f"还有 {len(left)} 只未完成(断点已保存, 稍后只重试这些): {left}")
    return res


def main():
    if "--reset" in sys.argv:
        try:
            os.remove(_CHECKPOINT)
            print("已清除断点文件")
        except FileNotFoundError:
            pass
    print(f"=== EOD 刷新触发 {datetime.datetime.now():%Y-%m-%d %H:%M:%S} ===")
    try:
        refresh_eod_labels()
        print("=== EOD 刷新成功 ===")
    except Exception as e:
        print(f"=== EOD 本轮未全部完成: {e} ===")
        sys.exit(1)


if __name__ == "__main__":
    main()
