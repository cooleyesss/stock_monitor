# -*- coding: utf-8 -*-
"""东财行情链路健康自检(单次执行·幂等) — 由任务计划程序每30分钟触发一次
================================================================
做什么:
  1. 直连(trust_env=False, 绕过任何系统代理)探测东财三大关键出口,
     判定口径与 common/quotes.py 完全一致(拿到有效数据=UP):
       push2his 日K  -> K线主源(项目K线链路首选)
       push2 实时    -> 实时行情主源
       push2 clist   -> 板块列表(东财独有, 无替代源)
  2. 边沿触发推送(防刷屏): 仅在 DOWN<->UP 跳变时发 PushPlus 微信通知
       DOWN -> UP : 「东财行情已恢复」 + 写 data/em_recovered.flag
                   -> 主进程(quotes.py)见到该flag立即重置东财熔断, 下次请求秒级切回东财
       UP   -> DOWN: 「东财行情掉线」(首次发现才推, 之后静默只记日志)
  3. 状态落盘 data/em_health.json: 供下次边沿判定 + 人工排查历史(留最近40条)

幂等: 同状态连续运行不会重复推送; 可随时手动 `python em_health_check.py` 重跑验证。
调度: Windows任务计划程序, 每30分钟 `python em_health_check.py`(工作目录=项目根)
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # 计划任务控制台默认gbk, 防中文打印报错
except Exception:
    pass

import requests  # noqa: E402
import config_common as config  # noqa: E402
from common import notify  # noqa: E402

DATA_DIR = os.path.join(ROOT, "data")
STATE_FILE = os.path.join(DATA_DIR, "em_health.json")
RECOVER_FLAG = os.path.join(DATA_DIR, "em_recovered.flag")
PROBE_CODE = "600036"            # 招商银行: 流动性好, 任意时段都有数据, 适合探活
RECOVER_FLAG_TTL = 300           # flag有效期(秒): 超过则主进程忽略, 防陈旧flag误触发
UA = {"User-Agent": "Mozilla/5.0"}


def _secid(code):
    code = str(code)
    return ("1." if code.startswith("6") else "0.") + code


def _probe(url, parse_fn, timeout=10):
    """单端点探测(直连绕代理); 返回 (ok:bool, detail:str)"""
    s = requests.Session()
    s.trust_env = False           # 关键: 忽略系统/环境代理, 直连东财
    t = time.time()
    try:
        r = s.get(url, timeout=timeout, headers=UA)
        dt = time.time() - t
        try:
            ok, detail = parse_fn(r)
            return ok, f"{r.status_code} {dt:.2f}s {detail}"
        except Exception as pe:
            return False, f"{r.status_code} {dt:.2f}s 解析失败:{type(pe).__name__}:{str(pe)[:50]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:80]}"


def probe_em():
    """探测东财三大出口; 返回 (overall_up, [{name,ok,detail}])"""
    results = []

    # 1) push2his 日K — 与 quotes._fetch_kline_bars_em 同构
    def _parse_kline(r):
        klines = (r.json().get("data") or {}).get("klines") or []
        if not klines:
            return False, "klines为空"
        return True, f"得{len(klines)}根, 最新={klines[-1].split(',')[0]}"

    for host in config.KLINE_HOSTS:
        if host.startswith("https://"):
            url = (host + "/api/qt/stock/kline/get?secid=" + _secid(PROBE_CODE) +
                   "&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56,f57"
                   "&klt=101&fqt=1&end=20500101&lmt=3")
            ok, detail = _probe(url, _parse_kline)
            results.append(("push2his日K", ok, detail))
            break

    # 2) push2 实时 — 与 quotes.fetch_quotes 同构(ulist.np/get)
    def _parse_quote(r):
        diff = (r.json().get("data") or {}).get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            return False, "diff为空"
        return True, f"name={diff[0].get('f14')} price={diff[0].get('f2')}"

    for host in config.QUOTE_HOSTS:
        if host.startswith("https://"):
            url = (host + "/api/qt/ulist.np/get?secids=" + _secid(PROBE_CODE) +
                   "&fields=f2,f3,f10,f12,f14,f124&fltt=2")
            ok, detail = _probe(url, _parse_quote)
            results.append(("push2实时", ok, detail))
            break

    # 3) clist 板块列表 — quotes 实测仅 http 可用
    def _parse_clist(r):
        total = (r.json().get("data") or {}).get("total")
        if not total:
            return False, "total为空"
        return True, f"total={total}"

    if config.CLIST_HOSTS:
        url = config.CLIST_HOSTS[0] + "/api/qt/clist/get?pn=1&pz=1&fs=m:0+t:6"
        ok, detail = _probe(url, _parse_clist)
        results.append(("clist板块", ok, detail))

    overall = bool(results) and all(r[1] for r in results)
    return overall, [{"name": r[0], "ok": r[1], "detail": r[2]} for r in results]


def _load_state():
    if not os.path.exists(STATE_FILE):
        return {"last_status": None, "last_up_ts": None, "last_down_ts": None,
                "last_notify_up_ts": None, "last_notify_down_ts": None, "history": []}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        st.setdefault("history", [])
        return st
    except Exception:
        return {"last_status": None, "last_up_ts": None, "last_down_ts": None,
                "last_notify_up_ts": None, "last_notify_down_ts": None, "history": []}


def _save_state(st):
    os.makedirs(DATA_DIR, exist_ok=True)
    st["history"] = (st.get("history") or [])[-40:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def _write_recover_flag():
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(RECOVER_FLAG, "w", encoding="utf-8") as f:
        f.write(str(int(time.time())))


def _notify(title, html):
    if not getattr(config, "PUSHPLUS_TOKEN", None):
        print(f"[自检] 未配置PUSHPLUS_TOKEN, 跳过推送: {title}")
        return False
    return notify.send(title, html)


def _detail_table(details):
    return notify.table(
        ["出口", "结果", "详情"],
        [[d["name"],
          notify.colored("OK", config.C_RED) if d["ok"] else notify.colored("FAIL", config.C_GREEN),
          d["detail"]] for d in details])


def main():
    now = int(time.time())
    overall, details = probe_em()
    status = "UP" if overall else "DOWN"
    st = _load_state()
    prev = st.get("last_status")

    st["history"].append({"ts": now, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "status": status, "details": details})
    if status == "UP":
        st["last_up_ts"] = now
    else:
        st["last_down_ts"] = now

    notified = ""
    # 边沿 DOWN -> UP: 恢复通知 + 写flag让主进程秒级切回
    if status == "UP" and prev != "UP":
        body = (notify.sec("东财行情链路恢复") +
                notify.kpi_card("状态", notify.bold("✅ 已恢复"),
                                notify.chip("UP", config.C_RED),
                                f"探测时间 {time.strftime('%Y-%m-%d %H:%M:%S')}") +
                _detail_table(details) +
                "<div style='color:#5b6270;font-size:12px;margin-top:6px'>"
                "主进程熔断已被通知, 下次取数将自动切回东财源(K线/实时); "
                "板块指数 90.BKxxxx K线(东财独有)也随之恢复可用。</div>")
        _notify("✅ 东财行情已恢复", body)
        _write_recover_flag()
        st["last_notify_up_ts"] = now
        notified = "已推送恢复通知 + 写切回flag"
    # 边沿 UP -> DOWN: 首次掉线通知一次, 之后静默
    elif status == "DOWN" and prev == "UP":
        body = (notify.sec("东财行情链路掉线") +
                notify.kpi_card("状态", notify.bold("❌ 掉线"),
                                notify.chip("DOWN", config.C_GREEN),
                                f"探测时间 {time.strftime('%Y-%m-%d %H:%M:%S')}") +
                _detail_table(details) +
                "<div style='color:#5b6270;font-size:12px;margin-top:6px'>"
                "K线/实时行情已自动降级到腾讯/新浪/baostock兜底, 不影响主链路; "
                "仅板块指数 90.BKxxxx K线(东财独有)会缺失。每30分钟自动复检, 恢复即推送通知。</div>")
        _notify("⚠️ 东财行情掉线(已降级兜底)", body)
        st["last_notify_down_ts"] = now
        notified = "已推送掉线通知"

    st["last_status"] = status
    _save_state(st)

    print(f"[自检 {time.strftime('%H:%M:%S')}] 东财={status} | " +
          " ".join(f"{d['name']}:{'OK' if d['ok'] else 'FAIL'}" for d in details) +
          (f" | {notified}" if notified else " | 状态无变化(静默)"))


if __name__ == "__main__":
    main()
