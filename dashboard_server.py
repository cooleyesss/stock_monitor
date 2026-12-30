# -*- coding: utf-8 -*-
"""实时看板 Web 服务
启动: python dashboard_server.py [--port 8777]  ->  http://127.0.0.1:8777
页面: 三标签(首页大盘研判+主线脉络 / ttrade / quant), 周期选择器, 持仓编辑抽屉
数据: dashboard_api 聚合现有落盘文件, 盘中随 runner 每分钟落盘自动同步
注意: 只读本项目数据文件 + 持仓母表, 不持有全局状态, 不与盘中 runner 抢写;
      持仓保存复用 holdings_editor 的母表/分发逻辑。"""
import argparse
import datetime
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import config_common as config
import dashboard_api as api

INDEX_FILE = os.path.join(config.REPORT_DIR, "dashboard", "index.html")


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", status=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8", status)

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path == "/" or path == "/index.html":
            return self._serve_index()
        routes = {
            "/api/market": lambda: api.market(),
            "/api/mainline": lambda: api.mainline(),
            "/api/ttrade": lambda: api.ttrade(),
            "/api/quant": lambda: api.quant(),
            "/api/history": lambda: api.history(
                rng=(qs.get("range") or ["today"])[0],
                start=(qs.get("start") or [None])[0],
                end=(qs.get("end") or [None])[0],
                n=(qs.get("n") or [None])[0]),
            "/api/holdings": lambda: api.holdings_get(),
            "/api/quote": lambda: api.holdings_quotes(
                (qs.get("codes") or [""])[0].split(",")),
            "/api/qmt/status": lambda: api.qmt_status(),
            "/api/qmt/holdings": lambda: api.qmt_holdings(),
        }
        fn = routes.get(path)
        if not fn:
            return self._send("not found", "text/plain", 404)
        try:
            return self._json(fn())
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception as e:
            return self._json({"ok": False, "msg": f"解析失败: {e}"})
        try:
            if path == "/api/holdings/save":
                return self._json(api.holdings_save(payload.get("rows"),
                                                    bool(payload.get("auto"))))
            if path == "/api/holdings/distribute":
                return self._json(api.holdings_distribute(
                    tt=bool(payload.get("tt")), qt=bool(payload.get("qt"))))
            if path == "/api/holdings/ocr":
                return self._json(api.holdings_ocr(payload.get("img") or ""))
            if path == "/api/ttrade/watch/add":
                return self._json(api.watch_add(payload.get("q") or ""))
            if path == "/api/ttrade/watch/remove":
                return self._json(api.watch_remove(payload.get("code") or ""))
            if path == "/api/ttrade/position/add":
                return self._json(api.ttrade_pos_add(payload.get("q") or "",
                                                     payload.get("shares"),
                                                     payload.get("cost")))
        except Exception as e:
            return self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 500)
        return self._json({"ok": False, "msg": "未知路由"}, 404)

    def _serve_index(self):
        if not os.path.exists(INDEX_FILE):
            return self._send("index.html 未找到, 请确认 report/dashboard/index.html 存在",
                              "text/plain", 500)
        try:
            with open(INDEX_FILE, encoding="utf-8") as f:
                html = f.read()
        except Exception as e:
            return self._send(f"读取 index.html 失败: {e}", "text/plain", 500)
        return self._send(html)

    def log_message(self, *a):
        pass


def _log(msg):
    print(f"[{datetime.datetime.now():%H:%M:%S}] {msg}", flush=True)


def _is_trading_day(now=None):
    """交易日近似判断(与项目 market_opened 同口径: 工作日视为交易日, 节假日不单独剔除)"""
    now = now or datetime.datetime.now()
    return now.weekday() < 5


def _eod_scheduler_loop():
    """每个交易日 15:05 刷新日级标签; 未全部完成则每 5 分钟断点重试到 17:00。
    服务在 15:05~17:00 之间重启时会自动补跑当天(断点续传只处理未完成的股票)。"""
    import eod_refresh
    last_run_date = None
    while True:
        now = datetime.datetime.now()
        # 到点触发(含服务重启后的当日补跑): 交易日 15:05~17:00 且今天还没跑过
        if (_is_trading_day(now) and last_run_date != now.date()
                and now.time() >= datetime.time(15, 5)
                and now.time() < datetime.time(17, 0)):
            last_run_date = now.date()
            deadline = datetime.datetime.combine(now.date(), datetime.time(17, 0))
            attempt = 0
            while datetime.datetime.now() < deadline:
                attempt += 1
                try:
                    _log(f"[EOD调度] 第 {attempt} 次尝试刷新日级标签...")
                    eod_refresh.refresh_eod_labels(log=_log)
                    _log("[EOD调度] 日级标签刷新完成")
                    break
                except Exception as e:
                    _log(f"[EOD调度] 第 {attempt} 次未全部完成: {e}, 5分钟后断点重试")
                    time.sleep(300)
            else:
                _log("[EOD调度] 已到 17:00 仍未全部完成, 明天继续")
            continue
        # 否则睡到下一个 15:05
        target = now.replace(hour=15, minute=5, second=0, microsecond=0)
        if now >= target:
            target += datetime.timedelta(days=1)
        wait = (target - now).total_seconds()
        _log(f"[EOD调度] 下次刷新 {target:%Y-%m-%d %H:%M}, 等待 {int(wait)}s")
        time.sleep(max(wait, 1))


def main(port=8777):
    os.makedirs(os.path.dirname(INDEX_FILE), exist_ok=True)
    # 启动 EOD 定时刷新线程(daemon, 随主进程退出)
    t = threading.Thread(target=_eod_scheduler_loop, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}"
    print(f"实时看板已启动: {url}  (Ctrl+C 退出)")
    print(f"  首页大盘研判+主线脉络 / ttrade / quant  三标签")
    print(f"  持仓编辑抽屉 -> 复用 mystock_test.csv 母表 + 分发到 quant/ttrade")
    print(f"  [EOD] 每交易日 15:05 自动刷新日级标签")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    p = 8777
    if "--port" in sys.argv:
        p = int(sys.argv[sys.argv.index("--port") + 1])
    main(p)
