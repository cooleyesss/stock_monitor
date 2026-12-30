# -*- coding: utf-8 -*-
"""日K缓存预热(方案2): 把概念宇宙/选股池涉及的股票日K灌入 kline180 缓存池
目的: 让 quant 日跑的概念宇宙扫描(20日均额/近5日收益)直接命中本地缓存, 免逐只外呼
特性: 断点续传(warm_progress.json) / 可重复跑(已完成的自动跳过) / 失败可重试
用法:
  python -m common.warm_kline               补缺预热(概念映射全部股票, 跳过已完成)
  python -m common.warm_kline --limit 200   只预热前200只(试跑)
  python -m common.warm_kline --codes 600000,000001
  python -m common.warm_kline --force       全量重拉
"""
import argparse
import datetime
import json
import os
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import quotes  # noqa: E402
from common import concept_map  # noqa: E402

PROG = os.path.join(_ROOT, "data", "cache", "succ", "warm_progress.json")


def _codes():
    s = set(concept_map.load()) | set(concept_map.load_legacy())
    return sorted(s)


def _load_prog():
    try:
        return set(json.load(open(PROG, encoding="utf-8")))
    except Exception:
        return set()


def _save_prog(done):
    os.makedirs(os.path.dirname(PROG), exist_ok=True)
    tmp = PROG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sorted(done), fh)
    os.replace(tmp, PROG)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--codes", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--lmt", type=int, default=60)
    ap.add_argument("--workers", type=int, default=3, help="并发线程数(过高会触发数据源限流)")
    ap.add_argument("--min-dt", default="",
                    help="成功判定的最早末根日期(默认今日, 盘后补历史可传 YYYY-MM-DD)")
    a = ap.parse_args()

    codes = [c.strip() for c in a.codes.split(",") if c.strip()] if a.codes else _codes()
    _today = a.min_dt or datetime.date.today().strftime("%Y-%m-%d")
    done = set() if a.force else _load_prog()
    todo = [c for c in codes if c not in done]
    if a.limit:
        todo = todo[:a.limit]
    print("[预热] 目标%d只, 已缓存%d只, 本轮待处理%d只"
          % (len(codes), len(done & set(codes)), len(todo)))
    ok = fail = 0
    t0 = time.time()

    def _one(code):
        try:
            bars = quotes.fetch_kline_bars_cached(code, klt=101, lmt=a.lmt)
        except Exception:
            return code, False
        if not bars:
            return code, False
        # 只认"末根=目标交易日"为成功: 数据源滞后返回旧K线时视为未完成, 下次重跑补
        return code, str(bars[-1].get("dt", ""))[:10] >= _today

    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = max(1, int(a.workers))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_one, c) for c in todo]
        for i, fu in enumerate(as_completed(futs), 1):
            code, good = fu.result()
            if good:
                ok += 1
                done.add(code)
            else:
                fail += 1
            if i % 50 == 0:
                _save_prog(done)
                el = time.time() - t0
                print("[预热] %d/%d 成功%d 失败%d 用时%.0fs 预计剩余%.0fs"
                      % (i, len(todo), ok, fail, el, el / i * (len(todo) - i)))
    _save_prog(done)
    print("[预热] 完成: 成功%d 失败%d 用时%.0fs, 累计已缓存%d只"
          % (ok, fail, time.time() - t0, len(done)))
    if fail:
        print("[预热] 有失败项, 直接重跑本命令即可续传(已成功的跳过)")


if __name__ == "__main__":
    main()
