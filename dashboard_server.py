# -*- coding: utf-8 -*-
"""实时看板 Web 服务
启动: python dashboard_server.py [--port 8777]  ->  http://127.0.0.1:8777
页面: 三标签(首页大盘研判+主线脉络 / ttrade / quant), 周期选择器, 持仓编辑抽屉
数据: dashboard_api 聚合现有落盘文件, 盘中随 runner 每分钟落盘自动同步
注意: 只读本项目数据文件 + 持仓母表, 不持有全局状态, 不与盘中 runner 抢写;
      持仓保存复用 holdings_editor 的母表/分发逻辑。"""
import argparse
import json
import os
import sys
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


def main(port=8777):
    os.makedirs(os.path.dirname(INDEX_FILE), exist_ok=True)
    url = f"http://127.0.0.1:{port}"
    print(f"实时看板已启动: {url}  (Ctrl+C 退出)")
    print(f"  首页大盘研判+主线脉络 / ttrade / quant  三标签")
    print(f"  持仓编辑抽屉 -> 复用 mystock_test.csv 母表 + 分发到 quant/ttrade")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    p = 8777
    if "--port" in sys.argv:
        p = int(sys.argv[sys.argv.index("--port") + 1])
    main(p)
