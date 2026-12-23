# -*- coding: utf-8 -*-
"""国金QMT(迅投)接入层 —— 行情(xtdata) + 账户/持仓/成交(xttrader)

设计原则:
1. 全部函数失败只返回错误信息, 绝不抛异常打断盯盘/看板主流程;
2. xtquant 优先用系统 site-packages, 找不到再挂载 QMT 客户端自带的 python 目录;
3. xtdata/xttrader 都需要 QMT 客户端常驻登录, 且客户端要开“极简模式/xtquant服务”;
4. 只读接入(行情/持仓/成交), 不在这里下单 —— 交易逻辑改动一律先回测。

配置见 config_common: QMT_ENABLED / QMT_CLIENT_DIR / QMT_USERDATA_DIR / QMT_ACCOUNT_ID
"""
import datetime
import os
import sys
import threading
import time

import config_common as config

_LOCK = threading.Lock()
_XT = {}        # 已加载的 xtquant 模块
_TRADER = {}    # 交易连接缓存 {"conn": XtQuantTrader, "acc": StockAccount, "id": account}
_CONN = {"ts": 0.0, "ok": False}          # 连接状态短缓存 {"ts","ok"}
_NAME_CACHE = {}                          # 6位代码 -> 证券简称
_LIST_CACHE = {"ts": 0.0, "codes": []}    # 全市场A股代码表缓存


class QmtError(RuntimeError):
    """QMT 不可用(未安装/客户端未启动/未开极简模式/账号未配置)"""


# ---------------------------------------------------------------- 加载
def _site_package_dirs():
    cands = []
    for base in (config.QMT_CLIENT_DIR,):
        if not base:
            continue
        for sub in ("bin.x64/Lib/site-packages", "Lib/site-packages",
                    "bin.x64/Lib", "python/Lib/site-packages"):
            cands.append(os.path.join(base, *sub.split("/")))
    return cands


def _ensure_import():
    """惰性导入 xtquant, 返回 (ok, 错误信息)"""
    if _XT.get("xtdata"):
        return True, ""
    try:
        from xtquant import xtconstant, xtdata, xttrader
    except ImportError:
        for p in _site_package_dirs():
            if os.path.isdir(os.path.join(p, "xtquant")) and p not in sys.path:
                sys.path.insert(0, p)
        try:
            from xtquant import xtconstant, xtdata, xttrader
        except ImportError as e:
            return False, f"未找到 xtquant({e}); 请先安装并登录国金QMT客户端"
    _XT.update(xtconstant=xtconstant, xtdata=xtdata, xttrader=xttrader)
    return True, ""


def _xt_code(code):
    """000158 -> 000158.SZ ; 已带后缀原样返回"""
    c = str(code).strip().upper()
    if "." in c:
        return c
    if c.startswith(("6", "5", "9")):
        return c + ".SH"
    if c.startswith(("4", "8", "92")):
        return c + ".BJ"
    return c + ".SZ"


def _pure_code(code):
    return str(code).split(".")[0]


def _short(e):
    s = str(e).replace("\n", " ")
    return s[:160]


def _num(v):
    """数值字段兜底: 非数值/缺失 -> None"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _xt_code_loose(code):
    """东财/腾讯/裸代码 -> QMT代码; 板块指数(90.BKxxxx)QMT无对应返回None
    999999=上证指数别名; 1.xxxxxx=沪 0.xxxxxx=深(东财secid); sh600036=腾讯代码"""
    c = str(code).strip().upper()
    if not c:
        return None
    if c == str(config.REGIME_INDEX_ALIAS):
        return "000001.SH"
    if c.startswith("90."):
        return None
    if c[:2] in ("SH", "SZ", "BJ") and len(c) == 8:
        return c[2:] + "." + c[:2]
    if "." in c:
        a, b = c.split(".", 1)
        if a in ("SH", "SZ", "BJ"):
            return b + "." + a
        if a in ("0", "1"):
            return b + (".SH" if a == "1" else ".SZ")
        return c
    return _xt_code(c)


# ---------------------------------------------------------------- 行情
def is_connected(ttl=None):
    """QMT连接是否可用(短缓存, 供行情热路径用, 不抛异常)"""
    ttl = config.QMT_STATUS_TTL if ttl is None else float(ttl)
    now = time.time()
    # 未连接时探测会阻塞约2秒(等xtquant服务超时), 负结果缓存更久(3倍TTL)
    if now - _CONN["ts"] < (ttl if _CONN["ok"] else ttl * 3):
        return _CONN["ok"]
    ok = False
    if config.QMT_ENABLED:
        imp_ok, _ = _ensure_import()
        if imp_ok:
            try:
                ok = bool(_XT["xtdata"].get_trading_dates("SH"))
            except Exception:
                ok = False
    _CONN.update(ts=now, ok=ok)
    return ok


def stock_list():
    """全市场A股代码表(6位, 缓存1小时); 失败抛 QmtError"""
    ok, err = _ensure_import()
    if not ok:
        raise QmtError(err)
    now = time.time()
    if _LIST_CACHE["codes"] and now - _LIST_CACHE["ts"] < 3600:
        return list(_LIST_CACHE["codes"])
    try:
        codes = _XT["xtdata"].get_stock_list_in_sector("沪深A股") or []
    except Exception as e:
        raise QmtError(f"取全市场代码表失败: {_short(e)}")
    out = sorted({_pure_code(c) for c in codes if _pure_code(c)})
    _LIST_CACHE.update(ts=now, codes=out)
    return list(out)


def names(codes):
    """代码 -> 证券简称(缓存)"""
    out = {}
    ok, _ = _ensure_import()
    if not ok:
        return out
    for c in codes or []:
        c6 = _pure_code(c)
        if c6 in _NAME_CACHE:
            out[c6] = _NAME_CACHE[c6]
            continue
        xtc = _xt_code_loose(c)
        if not xtc:
            continue
        try:
            d = _XT["xtdata"].get_instrument_detail(xtc) or {}
            nm = d.get("InstrumentName") or ""
        except Exception:
            nm = ""
        if nm:
            _NAME_CACHE[c6] = nm
            out[c6] = nm
    return out


def _tick_row(t):
    """xtquant full_tick -> 统一字段; 无效(停牌/无价)返回None
    tick.time 为毫秒时间戳 -> 转秒对齐行情层 ts 口径(epoch 秒)"""
    try:
        price = float(t.get("lastPrice") or t.get("last_price") or 0)
        pre = float(t.get("lastClose") or t.get("preClose") or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    ts = _num(t.get("time")) or _num(t.get("timetag")) or 0.0
    if ts > 1e11:                 # 毫秒 -> 秒
        ts /= 1000.0
    return {"price": price,
            "pct": round((price / pre - 1) * 100, 2) if pre > 0 else None,
            "ts": int(ts) if ts > 0 else 0,
            "high": _num(t.get("high")), "low": _num(t.get("low")),
            "open": _num(t.get("open")), "pre_close": pre or None,
            "vol": _num(t.get("volume")) or 0.0,      # 手
            "amount": _num(t.get("amount")) or 0.0}   # 元


def quotes_ex(codes):
    """批量最新行情快照(带时间戳/高低/量额), 键保留调用方原始代码
    返回 {原code: {price,pct,ts,high,low,open,pre_close,vol,amount,name}}; 失败抛 QmtError"""
    ok, err = _ensure_import()
    if not ok:
        raise QmtError(err)
    pairs = []
    for c in codes or []:
        xtc = _xt_code_loose(c)
        if xtc:
            pairs.append((str(c), xtc))
    if not pairs:
        return {}
    try:
        ticks = _XT["xtdata"].get_full_tick([x for _, x in pairs]) or {}
    except Exception as e:
        raise QmtError(f"取行情失败: {_short(e)}")
    want_names = list({orig for orig, _ in pairs if _pure_code(orig) not in _NAME_CACHE})
    if want_names:
        names(want_names)
    out = {}
    for orig, xtc in pairs:
        row = _tick_row(ticks.get(xtc) or {})
        if not row:
            continue
        row["name"] = _NAME_CACHE.get(_pure_code(orig)) or ""
        out[orig] = row
    return out


def whole_quote(codes=None):
    """全市场/批量最新快照(带ts): codes=None 表示全A(需先能取 stock_list); 失败抛 QmtError"""
    if codes is None:
        codes = stock_list()
    return quotes_ex(codes)


def status():
    """接入状态: 是否装包 / 是否能连上xtquant服务 / 客户端目录 / 账号"""
    info = {"enabled": bool(config.QMT_ENABLED), "installed": False, "connected": False,
            "client_dir": config.QMT_CLIENT_DIR, "userdata": config.QMT_USERDATA_DIR,
            "account": config.QMT_ACCOUNT_ID, "version": "", "last_trade_day": "",
            "msg": ""}
    if not config.QMT_ENABLED:
        info["msg"] = "QMT接入已在配置中关闭(QMT_ENABLED=0)"
        return info
    ok, err = _ensure_import()
    if not ok:
        info["msg"] = err
        return info
    info["installed"] = True
    info["version"] = str(getattr(_XT["xtdata"], "__version__", "") or "")
    try:
        days = _XT["xtdata"].get_trading_dates("SH")
        info["connected"] = bool(days)
        info["last_trade_day"] = str(days[-1]) if days else ""
        info["msg"] = f"已连接(最近交易日 {info['last_trade_day']})" if days else "已连服务但无交易日数据"
    except Exception as e:      # 客户端未启动时这里抛“无法连接xtquant服务”
        info["msg"] = f"未连接: {_short(e)}"
    return info


def quotes(codes):
    """批量最新价: {code6: {"price":.., "pct":.., "name":..}} ; 失败抛 QmtError"""
    ok, err = _ensure_import()
    if not ok:
        raise QmtError(err)
    lst = [x for x in (_xt_code_loose(c) for c in codes if str(c).strip()) if x]
    if not lst:
        return {}
    try:
        ticks = _XT["xtdata"].get_full_tick(lst) or {}
    except Exception as e:
        raise QmtError(f"取行情失败: {_short(e)}")
    out = {}
    for xtc, t in ticks.items():
        if not t:
            continue
        price = t.get("lastPrice") or t.get("last_price")
        pre = t.get("lastClose") or t.get("preClose") or 0
        pct = round((price / pre - 1) * 100, 2) if (price and pre) else None
        out[_pure_code(xtc)] = {"price": price, "pct": pct}
    return out


def klines(code, period="1m", count=240):
    """K线: period 支持 1m/5m/15m/30m/1h/1d ; 返回 [{dt, open, high, low, close, vol, amount}]
    注意 xtdata 的 period 写法为 '1m' '5m' '1d' 等; 失败抛 QmtError"""
    ok, err = _ensure_import()
    if not ok:
        raise QmtError(err)
    try:
        data = _XT["xtdata"].get_market_data_ex(
            [], [_xt_code(code)], period=period, count=int(count),
            dividend_type="none", fill_data=True) or {}
        df = data.get(_xt_code(code))
        if df is None or not len(df):
            return []
        rows = []
        for idx, r in df.iterrows():
            rows.append({"dt": str(idx), "open": float(r["open"]), "high": float(r["high"]),
                         "low": float(r["low"]), "close": float(r["close"]),
                         "vol": float(r["volume"]), "amount": float(r["amount"])})
        return rows
    except QmtError:
        raise
    except Exception as e:
        raise QmtError(f"取K线失败: {_short(e)}")


# ---------------------------------------------------------------- 交易账户(只读查询)
def _connect_trader():
    """连接 xttrader(需客户端登录 + userdata_mini 路径 + 资金账号)"""
    if _TRADER.get("conn"):
        return _TRADER["conn"], _TRADER["acc"]
    if not config.QMT_ACCOUNT_ID:
        raise QmtError("未配置资金账号 QMT_ACCOUNT_ID")
    ok, err = _ensure_import()
    if not ok:
        raise QmtError(err)
    path = config.QMT_USERDATA_DIR
    if not path or not os.path.isdir(path):
        raise QmtError(f"未找到 userdata_mini 目录: {path}")
    with _LOCK:
        if _TRADER.get("conn"):
            return _TRADER["conn"], _TRADER["acc"]
        try:
            conn = _XT["xttrader"].XtQuantTrader(path, int(config.QMT_SESSION_ID))
            conn.start()
            r = conn.connect()
            if r != 0:
                raise QmtError(f"connect 返回 {r}(客户端未登录或极简模式未开)")
            acc = _XT["xttrader"].StockAccount(config.QMT_ACCOUNT_ID)
            if conn.subscribe(acc) != 0:
                raise QmtError("subscribe 失败(账号可能未登录)")
        except QmtError:
            raise
        except Exception as e:
            raise QmtError(f"连接交易服务失败: {_short(e)}")
        _TRADER.update(conn=conn, acc=acc)
        return conn, acc


def _instrument_names(codes):
    """代码 -> 名称(持仓对象不带名称时兜底)"""
    out = {}
    try:
        for c in codes:
            d = _XT["xtdata"].get_instrument_detail(_xt_code(c)) or {}
            out[_pure_code(c)] = d.get("InstrumentName") or ""
    except Exception:
        pass
    return out


def assets():
    """账户资金: {cash, total, market_value, frozen}"""
    conn, acc = _connect_trader()
    try:
        a = conn.query_stock_asset(acc)
    except Exception as e:
        raise QmtError(f"查询资金失败: {_short(e)}")
    if a is None:
        raise QmtError("查询资金返回空(账号未登录?)")
    return {"cash": float(getattr(a, "cash", 0) or 0),
            "total": float(getattr(a, "total_asset", 0) or 0),
            "market_value": float(getattr(a, "market_value", 0) or 0),
            "frozen": float(getattr(a, "frozen_cash", 0) or 0)}


def positions():
    """当前持仓 -> [{code,name,qty,can_use,cost,px,mv,pnl}] (只读)"""
    conn, acc = _connect_trader()
    try:
        ps = conn.query_stock_positions(acc) or []
    except Exception as e:
        raise QmtError(f"查询持仓失败: {_short(e)}")
    codes = [_pure_code(getattr(p, "stock_code", "")) for p in ps]
    names = _instrument_names(codes) if codes else {}
    px = {}
    try:
        px = quotes(codes) if codes else {}
    except QmtError:
        px = {}
    out = []
    for p in ps:
        code = _pure_code(getattr(p, "stock_code", ""))
        qty = int(getattr(p, "volume", 0) or 0)
        if not code or qty <= 0:
            continue
        cost = float(getattr(p, "open_price", 0) or getattr(p, "avg_price", 0) or 0)
        price = (px.get(code) or {}).get("price") or 0
        out.append({"code": code, "name": names.get(code) or code, "qty": qty,
                    "can_use": int(getattr(p, "can_use_volume", 0) or 0),
                    "cost": round(cost, 3), "px": price,
                    "mv": round(price * qty, 2) if price else 0.0,
                    "pnl": round((price - cost) * qty, 2) if (price and cost) else 0.0})
    return out


def trades_today(day=None):
    """当日成交 -> [{code,side,qty,price,amount,time}] ; day 默认今天"""
    conn, acc = _connect_trader()
    try:
        ts = conn.query_stock_trades(acc) or []
    except Exception as e:
        raise QmtError(f"查询成交失败: {_short(e)}")
    day = (day or datetime.date.today().isoformat()).replace("-", "")
    out = []
    for t in ts:
        tm = str(getattr(t, "traded_time", ""))
        if day and day not in tm:
            continue
        side = "buy" if int(getattr(t, "order_type", 0) or 0) in (23, 0) else "sell"
        out.append({"code": _pure_code(getattr(t, "stock_code", "")),
                    "side": side, "qty": int(getattr(t, "traded_volume", 0) or 0),
                    "price": float(getattr(t, "traded_price", 0) or 0),
                    "amount": float(getattr(t, "traded_amount", 0) or 0),
                    "time": tm[-6:] if tm else ""})
    return out


def holdings_rows(broker=None):
    """持仓 -> 持仓母表行(dict), 字段与截图识别一致, 供看板一键同步"""
    today = datetime.date.today().isoformat()
    rows = []
    for p in positions():
        rows.append({"code": p["code"], "name": p["name"],
                     "cost": "" if not p["cost"] else f"{p['cost']:g}",
                     "px": "" if not p["px"] else f"{p['px']:g}",
                     "qty": str(p["qty"]),
                     "date": today, "note": "QMT同步",
                     "broker": broker or "国金证券"})
    return rows
