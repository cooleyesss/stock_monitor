# -*- coding: utf-8 -*-
"""微信推送(PushPlus) + HTML着色小工具"""
import re
import time

import requests
import config_common as config

DRY = False   # 干跑模式由 main.py 置True: 只打印不真实推送


_PPC_MAX = 19000          # pushplus服务端上限2万字, 留余量
_SEC_MARK_OLD = "<div style='font-weight:bold"   # 旧版sec()起始标记(分段切点)
_SEC_MARK_V2 = "<div class='np-sec'"             # V2版sec()起始标记
_SEG_GAP = 6              # 多段推送间隔秒数(防触发服务端限频, 2026-11-23)

# ── 日报视觉V2(2026-11-23 方案落地): 分节条/财报式表格/KPI卡, STYLE_V2一键回滚 ──
STYLE_V2 = config.PUSH_STYLE_V2

_V2_CSS = (
    "<style>"
    ".np-sec{display:flex;align-items:center;gap:6px;margin:14px 0 6px}"
    ".np-sec .m{width:4px;height:14px;border-radius:2px;background:#e8463a;flex:none}"
    # 分节标题: 深蓝灰底+白色加粗字(2026-11-24 用户反馈深色#1f2430在深色模式看不清;
    # 自带背景保证浅色/深色宿主下均清晰, 与表头同一视觉规范)
    ".np-sec .t{font-weight:700;font-size:14px;color:#ffffff;background:#3f4a5a;"
    "padding:2px 10px;border-radius:6px;line-height:20px}"
    ".np-sec .l{flex:1;height:1px;background:#e6e8ec}"
    ".np-kpi{background:#f4f5f7;border-radius:10px;padding:12px 14px;margin:4px 0 8px}"
    ".np-kpi .lab{font-size:12px;color:#5b6270}"
    ".np-kpi .row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}"
    ".np-kpi .big{font-size:22px;font-weight:600;letter-spacing:-0.3px;"
    "font-family:Inter,-apple-system,'PingFang SC',sans-serif;"
    "font-variant-numeric:tabular-nums;color:#1f2430}"
    ".np-kpi .sub{font-size:12px;color:#5b6270;margin-top:4px;line-height:1.6}"
    ".np-chip{display:inline-block;border-radius:99px;padding:0 8px;"
    "font-size:12px;font-weight:500;background:#eceef1;color:#5b6270}"
    # 表格: 白底+深蓝灰表头白字(深浅模式均可读); 表体显式白底防深色宿主吞字
    "table.np-tb{border-collapse:collapse;width:100%;margin:4px 0 8px;background:#ffffff}"
    ".np-tb th{font-size:12px;font-weight:700;color:#ffffff;background:#3f4a5a;"
    "text-align:left;padding:7px 8px;white-space:nowrap}"
    ".np-tb td{font-size:12px;color:#2a2f3a;background:#ffffff;padding:7px 8px;"
    "border-bottom:1px solid #eef0f3;white-space:nowrap;"
    "font-variant-numeric:tabular-nums}"
    ".np-tb tr:nth-child(even) td{background:#f7f8fa}"
    ".np-tb td.num,.np-tb th.num{text-align:right;"
    "font-family:ui-monospace,'SF Mono',Menlo,Consolas,monospace}"
    "</style>")

# 数值单元格判定: 去HTML标签后仅含数字/百分号/单位/符号(用于右对齐+等宽)
_NUM_RE = re.compile(r"^[+\-±]?[\d,，.\s%％万亿手股日倍元()（）:/\-—所]*$")


def _cell_txt(c):
    return re.sub(r"<[^>]+>", "", str(c)).strip()



def _send_one(title, content, retries=2):
    """单条推送; 2026-11-23 pushplus限频(推送频率过快)时等待重试而非丢弃"""
    for attempt in range(retries + 1):
        try:
            r = requests.post("http://www.pushplus.plus/send", json={
                "token": config.PUSHPLUS_TOKEN, "title": title,
                "content": content, "template": "html",
            }, timeout=10)
            if r.json().get("code") == 200:
                print("已推送: " + title)
                return True
            txt = r.text[:300]
            if ("频率" in txt or "频繁" in txt) and attempt < retries:
                print(f"  pushplus限频, 30秒后重试({attempt + 1}/{retries}): {title}")
                time.sleep(30)
                continue
            print("推送失败: " + title)
            print("  pushplus返回:", txt)
            return False
        except Exception as e:
            if attempt < retries:
                time.sleep(10)
                continue
            print("推送异常:", e)
            return False
    return False


def _split_content(content, limit=_PPC_MAX):
    """超限内容按小节边界贪心切分; 单节仍超限则硬切"""
    mark = _SEC_MARK_V2 if STYLE_V2 else _SEC_MARK_OLD
    parts, buf = [], ""
    segs = content.split(mark)
    segs = [segs[0]] + [mark + s for s in segs[1:]]
    for s in segs:
        if buf and len(buf) + len(s) > limit:
            parts.append(buf)
            buf = ""
        if len(s) > limit:                      # 单节超限: 硬切
            while len(s) > limit:
                parts.append(s[:limit])
                s = s[limit:]
        buf += s
    if buf:
        parts.append(buf)
    return parts


def send(title, content):
    """推送微信; DRY模式仅本地打印; 超过pushplus2万字上限自动按小节分段
    STYLE_V2: 每段注入样式块(分段后各段独立渲染, 不依赖前段)"""
    if STYLE_V2 and "<style>" not in content:
        content = _V2_CSS + content
    if DRY:
        print(f"[DRY-推送] {title}")
        return False
    if len(content) <= _PPC_MAX:
        return _send_one(title, content)
    # V2分段后各段会再注入样式块: 切分上限须预留样式块长度, 否则贴上限的段+样式块会超2万字被拒收
    parts = _split_content(content, _PPC_MAX - (len(_V2_CSS) if STYLE_V2 else 0))
    print(f"[推送] 正文{len(content)}字超限, 分{len(parts)}段推送(间隔{_SEG_GAP}秒)")
    ok = True
    for i, seg in enumerate(parts, 1):
        if i > 1 and STYLE_V2 and not seg.lstrip().startswith("<style>"):
            seg = _V2_CSS + seg               # 分段后每段自带样式块
        if i > 1:
            time.sleep(_SEG_GAP)               # 段间隔: 防限频
        ok = _send_one(f"{title}({i}/{len(parts)})", seg) and ok
    return ok


def colored(text, color):
    return f"<font color='{color}'>{text}</font>"


def bold(text):
    return f"<b>{text}</b>"


def sec(title):
    """报告小节标题: V2=红标分节条+细线; 旧版=蓝左条加粗"""
    if STYLE_V2:
        return (f"<div class='np-sec'><span class='m'></span>"
                f"<span class='t'>{title}</span><span class='l'></span></div>")
    return (f"<div style='font-weight:bold;font-size:14px;"
            f"border-left:4px solid #1a73e8;padding-left:6px;"
            f"margin:10px 0 4px;'>{title}</div>")


def chip(text, color=None):
    """V2胶囊标签: color传hex时前景色着色(红涨绿跌)"""
    style = f"color:{color};" if color else ""
    return f"<span class='np-chip' style='{style}'>{text}</span>"


def kpi_card(label, big_html, chip_html="", sub_html="", spark_html=""):
    """V2资产KPI卡: label小标 + big大数字 + chip涨跌胶囊 + sub副行 + spark迷你曲线"""
    row = (f"<div class='row'><span class='big'>{big_html}</span>"
           f"{chip_html}</div>")
    return (f"<div class='np-kpi'><div class='lab'>{label}</div>{row}"
            f"{spark_html}<div class='sub'>{sub_html}</div></div>")


def table(headers, rows):
    """HTML表格: headers=列名list; rows=行list(单元格可含HTML着色)
    V2=财报式(无竖线/斑马行/数值列右对齐等宽); 旧版=全边框深表头"""
    if STYLE_V2:
        n = len(headers)
        # 数值列判定: 首列除外, 非空单元格中数值样式占比>=0.6
        num_cols = set()
        for j in range(1, n):
            cells = [_cell_txt(r[j]) for r in rows if j < len(r) and _cell_txt(r[j])]
            if cells and sum(1 for t in cells if _NUM_RE.match(t)) / len(cells) >= 0.6:
                num_cols.add(j)
        ths = "".join(
            f"<th class='num' style='text-align:right;'>{h}</th>" if j in num_cols
            else f"<th>{h}</th>"
            for j, h in enumerate(headers))
        trs = []
        for r in rows:
            tds = "".join(
                f"<td class='num' style='text-align:right;'>{c}</td>" if j in num_cols
                else f"<td>{c}</td>"
                for j, c in enumerate(r))
            trs.append(f"<tr>{tds}</tr>")
        body = "".join(trs) or (
            f"<tr><td colspan='{max(n, 1)}' style='color:#5b6270;background:#ffffff;"
            f"padding:7px 8px;'>无</td></tr>")
        return f"<table class='np-tb'><thead><tr>{ths}</tr></thead><tbody>{body}</tbody></table>"
    ths = "".join(
        f"<th style='border:1px solid #2b3442;background:#3f4a5a;"
        f"color:#ffffff;font-weight:bold;padding:4px 8px;"
        f"font-size:12px;white-space:nowrap;'>{h}</th>"
        for h in headers)
    trs = []
    for r in rows:
        tds = "".join(
            f"<td style='border:1px solid #eee;padding:4px 8px;"
            f"font-size:12px;white-space:nowrap;'>{c}</td>"
            for c in r)
        trs.append(f"<tr>{tds}</tr>")
    body = "".join(trs) or ("<tr><td colspan='%d' style='border:1px solid #eee;"
                            "padding:4px 8px;font-size:12px;color:#bbbbbb;'>无</td></tr>"
                            % max(len(headers), 1))
    return (f"<table style='border-collapse:collapse;width:100%;"
            f"margin:2px 0 6px;'>{f'<tr>{ths}</tr>'}{body}</table>")


def pnl_color(v):
    """按盈亏符号取色: 红=赚 绿=亏 灰=平"""
    return config.C_RED if v > 0 else (config.C_GREEN if v < 0 else config.C_GRAY)
