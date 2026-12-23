"""本地数据仓: 接口刷来的数据统一落盘, 取数时本地优先, 接口只补增量/缺失

落盘布局: data/cache/store/<dataset>/<YYYY-MM-DD>.json
策略:
  - 交易时段: 快照超过 LIVE_TTL 秒才回源刷新, 刷新后合并落盘
  - 非交易时段: 当日快照直接命中, 不再回源
  - 历史日期: 只读本地, 永不回源
  - 接口失败: 用本地快照兜底
所有写入走临时文件 + os.replace, 避免与盘中 runner 并发时出现半截文件。
"""
import datetime
import json
import os
import time

import config_common as config

STORE_DIR = os.path.join(config.BASE_DIR, "data", "cache", "store")
LIVE_TTL = 20          # 盘中快照新鲜期(秒), 期内直接用本地, 超时才回源补增量
_MEM = {}              # (dataset, date) -> (ts, payload) 进程内一级缓存


def _today(now=None):
    return (now or datetime.datetime.now()).strftime("%Y-%m-%d")


def is_trading_time(now=None):
    """交易日 9:15~15:05 视为盘中(节假日由接口空数据自然回退)"""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= m <= 15 * 60 + 5


def path(dataset, date=None):
    return os.path.join(STORE_DIR, dataset, (date or _today()) + ".json")


def load(dataset, date=None):
    """读本地快照; 不存在/损坏返回 {}
    2026-12-22 修复: ①缓存时间戳用文件mtime(不是首次load时刻), 否则刚load完 age()≈0
    -> fresh()误判新鲜; ②其它进程改写了磁盘文件(mtime变新)时自动重读, 防进程内缓存过期"""
    date = date or _today()
    key = (dataset, date)
    p = path(dataset, date)
    try:
        disk_ts = os.path.getmtime(p)
    except Exception:
        disk_ts = 0.0
    if key in _MEM and _MEM[key][0] >= disk_ts:
        return _MEM[key][1]
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _MEM[key] = (disk_ts if disk_ts else time.time(), data)
    return data


def save(dataset, payload, date=None):
    """原子写整份快照"""
    date = date or _today()
    p = path(dataset, date)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        try:
            os.remove(p + ".tmp")
        except Exception:
            pass
        return False
    _MEM[(dataset, date)] = (time.time(), payload)
    return True


def merge(dataset, items, date=None):
    """合并写入: 同名键覆盖, 其余保留; 返回合并后的完整快照
    2026-12-22: 合并基准以磁盘最新为准(load 已按mtime校验), 防旧进程缓存覆盖其它进程的新写入"""
    date = date or _today()
    cur = dict(load(dataset, date))
    cur.update(items or {})
    save(dataset, cur, date)
    return cur


def age(dataset, date=None):
    """快照年龄(秒); 不存在返回 None"""
    date = date or _today()
    key = (dataset, date)
    if key in _MEM:
        return time.time() - _MEM[key][0]
    try:
        return time.time() - os.path.getmtime(path(dataset, date))
    except Exception:
        return None


def missing(dataset, keys, date=None):
    """本地缺失的键(供接口只补缺失)"""
    cur = load(dataset, date)
    return [k for k in keys if k not in cur]


def fresh(dataset, date=None, ttl=None):
    """本地快照是否可直接使用: 历史/非交易时段命中即用, 盘中需在 TTL 内"""
    date = date or _today()
    a = age(dataset, date)
    if a is None:
        return False
    if date != _today():
        return True
    if not is_trading_time():
        return True
    return a <= (LIVE_TTL if ttl is None else ttl)
