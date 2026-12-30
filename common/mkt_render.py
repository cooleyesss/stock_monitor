# -*- coding: utf-8 -*-
"""大盘研判/主线脉络的简版渲染(公共层, 2026-12-09)
=====================================================================
供 T 侧日报(ttrade)使用: T 侧关注"今天能不能做T", 不需要量化日报那么长的策略会诊表,
故这里只渲染时间轴卡片 + 1/3/5日方向 + 关键价位 + 情景一句话。
量化侧(quant/report.py)保留完整版渲染, 两者读同一份 common.mkt_view / common.mainline_flow。
"""
import config_common as config
from common import notify

_CN_D = {"bull": "看多", "neutral": "中性", "bear": "看空"}
_COL_D = {"bull": config.C_RED, "bear": config.C_GREEN}
_CN_STATE = {"退潮": config.C_GREEN, "逆势": config.C_RED,
             "扩张": config.C_RED, "常态": config.C_GRAY}


def mlflow_cards(res, keep=5):
    """主线演变脉络时间轴卡片(版A双主角, 4行×N列): 题材(涨幅·涨停家数)+行业切片 /
    情绪状态 / 相关题材板块涨幅 / 断板与龙头
    行业口径(东财hybk)会把同一条产业链切成多个行业, 故把题材(涨停原因, 同花顺)提为主标题"""
    days = (res or {}).get("days") or []
    if not days:
        return ""
    ds = days[-keep:]
    w = 100.0 / len(ds)
    top = mid = tag = bot = ""
    for r in ds:
        col = _CN_STATE.get(r.get("state"), config.C_GRAY)
        chg = r.get("zt_chg")
        chg_txt = f"{chg * 100:+.0f}%" if isinstance(chg, (int, float)) else "-"
        brk = r.get("break") or {}
        ld = r.get("leader") or {}
        tt = r.get("tag_theme") or {}
        tags = tt.get("tags") or []
        t0 = tags[0] if tags else None
        sub = []
        if brk.get("name"):
            sub.append(f"断板 {brk['name']}")
        if ld.get("name"):
            sub.append(f"龙头 {ld['name']}{ld.get('lbc')}板")
        if t0:                                  # 题材为主标题, 行业退为切片小字
            p = t0.get("pct")
            head = t0["tag"] + (f" {p:+.2f}%" if isinstance(p, (int, float)) else "")
            line1 = f"题材涨停{t0['n']}·首板{t0['first']}"
            line2 = f"行业 {r.get('sector') or '-'} {r.get('sector_zt', 0)}家"
        else:
            head = r.get("sector") or "-"
            line1 = f"{r.get('sector_zt', 0)}家·首板{r.get('sector_first', 0)}"
            line2 = ""
        top += (f"<td style='width:{w:.1f}%;padding:2px;vertical-align:top;'>"
                f"<div style='background:{col};color:#fff;border-radius:8px;padding:6px 4px;"
                f"text-align:center;font-size:12px;line-height:1.35;'>"
                f"<div style='opacity:.85;font-size:11px;'>{r['dt'][5:]}</div>"
                f"<b style='font-size:13px;'>{head}</b>"
                f"<div style='font-size:11px;'>{line1}</div>"
                + (f"<div style='font-size:10px;opacity:.85;'>{line2}</div>" if line2 else "")
                + "</div></td>")
        mid += (f"<td style='padding:2px;vertical-align:top;'>"
                f"<div style='background:#ffffff;border:1px solid {col};border-radius:8px;"
                f"padding:5px 4px;text-align:center;font-size:12px;color:{col};'>"
                f"<b>{r.get('state')}</b><div style='color:#5b6270;font-size:11px;'>"
                f"涨停{r.get('total_zt', '-')} 环比{chg_txt}</div></div></td>")
        blocks = [b for b in (tt.get("boards") or [])[:2]
                  if isinstance(b.get("pct"), (int, float))]
        tag += (f"<td style='padding:2px;vertical-align:top;'>"
                f"<div style='background:#f2f6fd;border:1px dashed #3f7fd0;"
                f"border-radius:8px;padding:5px 4px;text-align:center;font-size:11px;"
                f"line-height:1.45;color:#3f7fd0;'>"
                + ("<br>".join(f"{b['name']} {b['pct']:+.2f}%" for b in blocks) or "—")
                + "</div></td>")
        bot += (f"<td style='padding:2px;vertical-align:top;'>"
                f"<div style='background:#2a2f3a;color:#e8eaee;border-radius:8px;"
                f"padding:5px 4px;text-align:center;font-size:11px;line-height:1.4;'>"
                f"{'<br>'.join(sub) if sub else '—'}</div></td>")
    return (f"<table style='width:100%;border-collapse:separate;border-spacing:0;"
            f"table-layout:fixed;'><tr>{top}</tr><tr>{mid}</tr><tr>{tag}</tr>"
            f"<tr>{bot}</tr></table>")


def brief(view, flow=None, with_flow=True):
    """T侧简版: 主线时间轴 + 1/3/5日方向 + 关键价位 + 情景一句话"""
    if not view and not flow:
        return ""
    out = notify.sec("大盘研判 (信息层 · 不参与自动决策)")
    if with_flow and flow:
        out += mlflow_cards(flow)
    cons = (view or {}).get("consensus") or {}
    if cons:
        cells = []
        for h in ("1", "3", "5"):
            c = cons.get(h) or {}
            d = c.get("direction", "neutral")
            cells.append(f"未来{h}日 {_CN_D.get(d, d)}({c.get('score', 0):+.2f})")
        out += notify.colored(" · ".join(cells), config.C_GRAY)
    lv = (view or {}).get("levels") or {}
    if lv.get("support_20d"):
        rng = lv.get("expected_range") or [None, None]
        txt = (f"收盘{lv.get('close', 0):.0f} 支撑{lv['support_20d']:.0f} "
               f"压力{lv['resistance_20d']:.0f}")
        if rng[0]:
            txt += f" 预期波动{rng[0]:.0f}~{rng[1]:.0f}"
        out += notify.colored("关键价位: " + txt, config.C_GRAY)
    if view and view.get("situation"):
        out += notify.colored(view["situation"], config.C_GRAY)
    return out
