# -*- coding: utf-8 -*-
"""新闻雷达(2026-11-16 用户需求: 新闻/舆情辅助预测板块与个股方向)

两个职责:
  ① 盘中秒级告警 poll(): 主循环每轮调用, 轮询东财7x24快讯(增量),
     关联码(stockList自带个股/板块码)或重磅关键词命中 -> DeepSeek判定 ->
     重大级秒级微信推送(只观察不交易); 一般级仅记录。
  ② 8:45隔夜汇总 morning_brief(): 交易日前拉"上一交易日15:00收盘后"的全部快讯
     (覆盖夜间+周末), DeepSeek分批打分 -> ①宏观要点 ②板块情绪 ③持仓股相关新闻,
     微信推送 + 存data/ttrade/news_history.json(按日累积)。
     供 9:00 SVM日频训练做新闻特征 + 9:26 t_plan生成参考。

失败安全: 接口/LLM任何失败 -> 降级关键词版或跳过, 不影响主流程;
         无新闻记录时SVM新闻特征=0(退化为纯价格特征)。
LLM成本控制: 盘中仅"关联持仓/板块码 或 重磅关键词命中"的条目才送LLM;
         8:45汇总按批(25条/批)压缩成标题列表送LLM。
"""
import datetime
import json
import os

import requests

from ttrade import config_ttrade as config
from common import news as news_api
from common import notify


# ---------------- 通用小工具 ----------------
def names_of(state, tplan):
    """code -> 名称(t_plan优先, 持仓兜底)"""
    names = {}
    for src in ((tplan or {}), (state.get("positions") or {})):
        for c, p in src.items():
            if isinstance(p, dict) and p.get("name"):
                names.setdefault(c, p["name"])
    return names


def _llm(prompt, max_tokens=800):
    """通用DeepSeek调用(新闻雷达专用, 不依赖state); 失败返回None"""
    if not (getattr(config, "NEWS_LLM_EN", False) and config.DEEPSEEK_ENABLED):
        return None
    try:
        r = requests.post(config.DEEPSEEK_API_URL, timeout=config.DEEPSEEK_TIMEOUT,
                          headers={"Authorization": "Bearer " + config.DEEPSEEK_API_KEY,
                                   "Content-Type": "application/json"},
                          json={"model": config.DEEPSEEK_MODEL,
                                "messages": [{"role": "user", "content": prompt}],
                                "temperature": 0.2, "max_tokens": max_tokens})
        r.raise_for_status()
        return ((r.json().get("choices") or [{}])[0]
                .get("message", {}).get("content", "").strip()) or None
    except Exception as e:
        print("[新闻雷达] LLM调用失败(降级关键词版):", str(e)[:80])
        return None


def _json_of(text):
    """从LLM回复中提取第一个JSON对象; 失败返回None"""
    if not text:
        return None
    s = text.find("{")
    e = text.rfind("}")
    if s < 0 or e <= s:
        return None
    try:
        return json.loads(text[s:e + 1])
    except Exception:
        return None


def _codes_of_item(item):
    """stockList关联码 -> A股6位代码集合
    只认 '0.'(深)/'1.'(沪) 命名空间; '105.'美股 '90.'板块 '150.'全球指数等
    一律忽略(原实现按"末段6位数字"取码, 会把 150.013446 误当成A股013446)"""
    out = set()
    for s in item["stockList"]:
        if "." not in s:
            continue
        ns, code = s.split(".", 1)
        if ns in ("0", "1") and code.isdigit() and len(code) == 6:
            out.add(code)
    return out


# ---------------- 盘中轮询(秒级告警) ----------------
def _seen_store():
    """已读快讯realSort去重档 + 已推标题档(跨重启); 只保留最近N条防膨胀
    返回 (seen, pushed); pushed: [[归一化标题, "YYYY-MM-DD HH:MM:SS"], ...]"""
    path = config.NEWS_SEEN_FILE
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return [], []
    if isinstance(data, list):        # 旧版只存realSort
        return data, []
    if isinstance(data, dict):
        return (data.get("seen") or [], data.get("pushed") or [])
    return [], []


def _seen_save(sorts, pushed=()):
    os.makedirs(os.path.dirname(config.NEWS_SEEN_FILE), exist_ok=True)
    with open(config.NEWS_SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump({"seen": sorts[-config.NEWS_SEEN_KEEP:],
                   "pushed": list(pushed)[-100:]}, f)


# 快讯标题里不区分事件的套话, 归一化时剔掉, 避免"【公告】XX"与"XX"被判为不同
_NOISE = ("快讯", "重磅", "独家", "最新", "突发", "公告", "消息", "刚刚")


def _norm_title(title):
    s = "".join(ch for ch in (title or "") if ch.isalnum())   # 去标点/空格/表情
    for w in _NOISE:
        s = s.replace(w, "")
    return s


def _similar(a, b):
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    A = {a[i:i + 2] for i in range(len(a) - 1)}
    B = {b[i:i + 2] for i in range(len(b) - 1)}
    return bool(A and B) and len(A & B) / len(A | B) >= config.NEWS_DEDUP_SIM


def _dup_pushed(title, pushed, now):
    """同事件去重: 窗口内已推过相似标题 -> True"""
    key = _norm_title(title)
    for rec in pushed:
        try:
            t, ts = rec[0], datetime.datetime.strptime(rec[1], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        if (now - ts).total_seconds() <= config.NEWS_DEDUP_MIN * 60 and _similar(key, t):
            return True
    return False


def _hit_hot_kw(item):
    text = item["title"] + item["summary"][:60]
    return any(k in text for k in config.NEWS_KW_HOT)


def poll(now, holding_codes, dry=False):
    """主循环每轮调用: 拉最新一页快讯 -> 增量 -> 过筛 -> LLM分级 -> 重大秒级推送"""
    if not getattr(config, "NEWS_RADAR_EN", False):
        return
    try:
        items = news_api.fetch_fast_news(page_size=50)
    except Exception as e:
        print("[新闻雷达] 快讯拉取失败:", str(e)[:80])
        return
    seen, pushed = _seen_store()
    seen_set = set(seen)
    fresh = [x for x in items if x["realSort"] not in seen_set][:config.NEWS_POLL_MAX]
    if not fresh:
        return
    _seen_save(seen + [x["realSort"] for x in fresh], pushed)
    for it in fresh:
        hits = _codes_of_item(it) & set(holding_codes)
        if not (hits or _hit_hot_kw(it)):
            continue                      # 与持仓无关且无重磅词, 不打扰
        if _dup_pushed(it["title"], pushed, now):
            print(f"[新闻雷达] 同事件已推过, 跳过: {it['title'][:40]}")
            continue                      # 同一条消息换标题重发, 不重复打扰
        rec = _alert_one(it, sorted(hits), dry, now)
        if rec:
            pushed.append(rec)
    _seen_save(seen + [x["realSort"] for x in fresh], pushed)


def _alert_one(item, hits, dry, now):
    """单条候选快讯: LLM判定重大级才推送; 推送成功返回已推记录, 否则None"""
    title = item["title"]
    if not item["showTime"] or item["showTime"] < datetime.date.today().isoformat():
        return None                       # 只告警当日快讯(启动积压的老消息不推)
    j = _json_of(_llm(
        "你是A股新闻快评员。判断以下快讯对A股市场的重要性与方向。\n"
        f"【快讯】{item['showTime']} {title}\n{item['summary'][:300]}\n\n"
        "严格只输出JSON(不要其他内容): "
        '{"level": "重大"或"一般", "dir": "利好"或"利空"或"中性", '
        '"sectors": ["受益/受损板块名"], "brief": "30字内点评"}'))
    level = (j or {}).get("level", "")
    if level != "重大":
        return None                       # 一般级不推送(8:45汇总覆盖)
    d = (j or {}).get("dir", "中性")
    sectors = "、".join((j or {}).get("sectors") or []) or "—"
    icon = "🔴利好" if d == "利好" else ("🟢利空" if d == "利空" else "⚪中性")
    print(f"[新闻雷达] 重大{d}: {title[:40]}")
    if dry:
        print(f"[DRY-新闻雷达] 推送跳过: {icon} {title[:50]}")
        return None
    notify.send(
        f"🚨 新闻雷达·重大{d}",
        "<br>".join([
            notify.colored(notify.bold(f"{icon} {title}"), config.C_ORANGE),
            f"🕐 {item['showTime']} | 涉及板块: {sectors}",
            (f"⚠️ 关联持仓: {', '.join(hits)}" if hits else ""),
            f"💬 {(j or {}).get('brief', '')}",
            notify.colored("仅供观察参考, 不构成操作指令", config.C_GRAY)]))
    return (_norm_title(title), now.strftime("%Y-%m-%d %H:%M:%S"))


# ---------------- 8:45 隔夜汇总 ----------------
# 本地降级排序用的词表(LLM总编失败时兜底)
_GLOBAL_KW = ("英伟达", "黄仁勋", "纳指", "纳斯达克", "费城半导体", "标普", "道指",
              "美联储", "鲍威尔", "美股", "美元指数", "A50", "台积电", "三星")
_POLICY_KW = ("降准", "降息", "央行", "国务院", "证监会", "财政部", "发改委",
              "关税", "制裁", "出口管制", "监管")


def _rank_highlights(pool, top_n=None):
    """跨批要点重排(2026-11-24 修复): 原实现按批追加后截断[:8], 只保留最早
    2~3批(收盘后A股时段), 隔夜美股时段的重大事件(英伟达复职/纳指大涨)全被丢弃。
    改为全量候选去重 -> 一次LLM总编按"对A股影响"重排 -> 失败回落本地关键词打分。
    pool: [(HH:MM, 要点文本), ...]"""
    top_n = top_n or getattr(config, "NEWS_HIGHLIGHT_TOP", 10)
    seen, uniq = set(), []
    for t, txt in pool:
        txt = str(txt or "").strip()
        if not txt:
            continue
        key = txt[:12]                    # 前12字近似去重(同事件跨批重复)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((t, txt))
    if not uniq:
        return []
    # ① LLM总编: 全量候选一次重排(跨批公平比较, 不再先到先得)
    if getattr(config, "NEWS_RANK_LLM", True) and len(uniq) > top_n:
        cand = "\n".join(f"{i + 1}. {t} {txt}" for i, (t, txt) in enumerate(uniq))
        j = _json_of(_llm(
            "你是A股首席策略编辑。以下是隔夜全部要点候选(时间 内容)。\n"
            f"【候选{len(uniq)}条】\n{cand}\n\n"
            f"请挑选对今日A股影响最大的{top_n}条, 按重要性降序, 每条25字内, "
            "只写事件本身(不要编号), 保留关键主体名称(公司/人物/机构)。"
            "重要度优先顺序: ①全球市场剧变(美股/纳指/"
            "英伟达等科技巨头/美联储)>②中国货币政策与监管>③行业重大催化。\n"
            '严格只输出JSON(不要其他内容): {"highlights": ["..."]}', max_tokens=700))
        hl = [str(x)[:40] for x in ((j or {}).get("highlights") or [])
              if str(x).strip()]
        if hl:
            return hl[:top_n]
    # ② 本地降级: 全球/政策词加权, 同分取更晚时段(隔夜美股时段更贴近开盘)
    def _score(txt):
        s = 3 if any(k in txt for k in _GLOBAL_KW) else 0
        s += 2 if any(k in txt for k in _POLICY_KW) else 0
        s += sum(1 for k in config.NEWS_KW_HOT if k in txt)
        return s
    ranked = sorted(reversed(uniq), key=lambda x: -_score(x[1]))
    return [txt for _t, txt in ranked[:top_n]]


def load_history():
    """按日累积的隔夜汇总档: {date: {stocks:{code:{score,hits,titles}}, sectors, highlights}}"""
    try:
        with open(config.NEWS_HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_history(hist):
    os.makedirs(os.path.dirname(config.NEWS_HISTORY_FILE), exist_ok=True)
    with open(config.NEWS_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)


def score_at(code, on_date, hist=None):
    """on_date 当日的隔夜新闻情绪分(-2..+2)与相关条数; 无记录=(0,0)
    (SVM日频训练的新闻特征; 8:45生成, 9:00训练可用, 严格无未来函数)
    2026-12-18 修正:
      - 严格按当日键取值: 缺失日不再前向填充旧分数, 按无新闻=(0,0)处理
      - 只信任 v2 新口径(相关标题过滤+均值聚合); 旧版饱和+2记录视为无效=(0,0)"""
    hist = hist if hist is not None else load_history()
    rec = hist.get(str(on_date)[:10])
    if not rec or int(rec.get("v", 1) or 1) < 2:
        return 0.0, 0
    s = ((rec.get("stocks") or {}).get(code)) or {}
    return float(s.get("score", 0) or 0), int(s.get("hits", 0) or 0)


def morning_brief(now, state, tplan, dry=False):
    """8:45入口: 汇总上一交易日收盘以来的全部快讯 -> 推送 + 存history(当日键)
    幂等: history已有今日键则跳过"""
    td = now.strftime("%Y-%m-%d")
    hist = load_history()
    if td in hist:
        print(f"[新闻雷达] {td} 汇总已生成, 跳过(幂等)")
        return
    names = names_of(state, tplan)
    holding = set(names) | {config.ETF_CODE_MAP.get(c, c) for c in state["positions"]}
    start = news_api.prev_trading_close(now)
    items = news_api.fetch_news_since(start)
    print(f"[新闻雷达] 隔夜快讯{len(items)}条"
          f"(覆盖{start.strftime('%m-%d %H:%M')}以来), 开始汇总...")
    # 持仓相关(LLM前先粗筛: 关联码或股票名命中)
    rel = [it for it in items
           if _codes_of_item(it) & holding
           or any(n[:2] in it["title"] + it["summary"][:80] for n in names.values()
                  if len(n) >= 2)]
    rec = {"v": 2, "until": start.strftime("%Y-%m-%d %H:%M"), "n": len(items),
           "stocks": {}, "sectors": {}, "highlights": []}
    # LLM分批打分(全部条目按批, 每批只要标题; 无LLM则降级仅持仓相关)
    batches = [items[i:i + config.NEWS_LLM_BATCH]
               for i in range(0, len(items), config.NEWS_LLM_BATCH)]
    hl_pool = []                      # [(HH:MM, 要点)] 全量候选, 循环后统一重排
    agg = {}                          # code -> {"sum": 分值合计, "n": 相关批数, "titles": [...]}
    for bi, bat in enumerate(batches):
        lines = [f"{it['showTime'][11:16]} {it['title']}" for it in bat]
        hold_txt = "、".join(f"{n}({c})" for c, n in sorted(names.items())) or "无"
        j = _json_of(_llm(
            "你是A股晨报编辑。以下是隔夜财经快讯列表，请输出结构化摘要。\n"
            f"【持仓股】{hold_txt}\n【快讯{len(bat)}条】\n" + "\n".join(lines) +
            "\n\n严格只输出JSON(不要其他内容): "
            '{"stocks": {"代码": {"score": -2到2整数(利好正/利空负, 无关则不列), '
            '"titles": ["相关标题"]}}, '
            '"sectors": {"板块名": {"dir": 1或-1, "n": 条数}}, '
            '"highlights": ["最多3条宏观/重磅要点, 每条25字内"]}'))
        if not j:
            continue
        for c, s in (j.get("stocks") or {}).items():
            c = str(c).strip()[:6]
            if c not in names:
                continue
            sc = s if isinstance(s, int) else int(s.get("score", 0) or 0)  # 容错
            tl = [] if isinstance(s, int) else (s.get("titles") or [])
            nm = names.get(c) or ""
            # 2026-12-18 修正: 只认标题确实提及该股全称的条目(LLM常把大盘新闻套给
            # 全部持仓并逐批累加, 导致所有票饱和 +2); 聚合改为"相关批次均值",
            # hits 改记去重后的相关标题条数(原来记的是LLM批次数, 毫无意义)
            rel_tl = [str(t).strip() for t in tl if nm and nm in str(t)]
            if not rel_tl:
                continue
            a = agg.setdefault(c, {"sum": 0, "n": 0, "titles": []})
            a["sum"] += max(-2, min(2, sc))
            a["n"] += 1
            a["titles"] = (a["titles"] + rel_tl)[:8]
        for sn, s in (j.get("sectors") or {}).items():
            sname = str(sn).strip()[:8]
            if not sname:
                continue
            d = s if isinstance(s, int) else int(s.get("dir", 0) or 0)   # 容错: 允许直接给整数
            old = rec["sectors"].setdefault(sname, {"dir": 0, "n": 0})
            old["dir"] = d
            old["n"] += (1 if isinstance(s, int) else int(s.get("n", 1) or 1))
        hl_pool += [(bat[-1]["showTime"][11:16], str(x)[:40])
                    for x in (j.get("highlights") or [])]
    for c, a in agg.items():
        titles = list(dict.fromkeys(a["titles"]))[:5]
        rec["stocks"][c] = {
            "score": max(-2, min(2, int(round(a["sum"] / max(a["n"], 1))))),
            "hits": len(titles), "titles": titles}
    # 跨批要点重排(2026-11-24 修复): 不再"先到先得截断8条", 全量候选按
    # 对A股影响重排, 隔夜美股时段大事(英伟达/纳指/美联储)不再被丢弃
    rec["highlights"] = _rank_highlights(hl_pool)
    # 降级兜底: LLM没覆盖到的持仓相关条目按关键词补录(只认标题含该股简称的)
    for it in rel:
        c = next(iter(_codes_of_item(it) & holding), None)
        if c and c not in rec["stocks"]:
            nm = names.get(c) or ""
            txt = it["title"]
            if nm and nm not in txt and nm[:2] not in txt:
                continue
            sc = -1 if any(k in txt for k in config.NEWS_KW_BAD) else (
                1 if any(k in txt for k in config.NEWS_KW_GOOD) else 0)
            rec["stocks"][c] = {"score": sc, "hits": 1, "titles": [txt[:40]]}
    if dry:
        print(f"[DRY-新闻雷达] 汇总: {len(rec['stocks'])}只持仓相关, "
              f"{len(rec['sectors'])}个板块, 要点{len(rec['highlights'])}条")
        return
    hist[td] = rec
    _save_history(hist)
    _push_brief(rec, names, start, now)
    print(f"[新闻雷达] 隔夜汇总已存 {config.NEWS_HISTORY_FILE}")


def _push_brief(rec, names, start, now):
    secs = sorted(rec["sectors"].items(), key=lambda x: -abs(x[1]["dir"]) * x[1]["n"])
    sec_txt = "、".join(f"{n}({'利好' if v['dir'] > 0 else '利空'}×{v['n']})"
                        for n, v in secs[:6]) or "无明显方向"
    hl = "<br>".join("• " + h for h in rec["highlights"]) or "—"
    st_rows = []
    for c, s in sorted(rec["stocks"].items()):
        sc = s["score"]
        t = (f"+{sc}" if sc > 0 else str(sc)) if sc else "0"
        col = config.C_RED if sc > 0 else (config.C_GREEN if sc < 0 else config.C_GRAY)
        st_rows.append([names.get(c, c), notify.colored(t, col),
                        "; ".join(s["titles"][:2])[:60] or "—"])
    parts = [
        f"🗞 覆盖{start.strftime('%m-%d %H:%M')}以来快讯{rec['n']}条",
        notify.sec("宏观/重磅要点") + hl,
        notify.sec("板块情绪") + sec_txt]
    if st_rows:
        parts.append(notify.sec("持仓相关") + notify.table(
            ["股票", "隔夜分", "相关新闻"], st_rows))
    else:
        parts.append(notify.sec("持仓相关") + "隔夜无直接相关新闻")
    parts.append(notify.colored("仅供观察参考, 已作为9:00 SVM新闻特征与9:26 t_plan参考",
                                config.C_GRAY))
    notify.send(f"📰 新闻雷达·隔夜汇总 ({now.strftime('%m-%d')} 早)", "<br>".join(parts))
