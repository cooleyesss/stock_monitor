"""个股细分题材标签 — 供实时持仓/关注股/候选池展示

双源合并 + 定序:
  1) 同花顺个股概念页 http://basic.10jqka.com.cn/<code>/concept.html  (词表全, 但标签顺序每次随机)
  2) 东财 F10 精准概念  RPT_F10_CORETHEME_BOARDTYPE (IS_PRECISE=1, 带固定 BOARD_RANK, 顺序稳定)
排序口径(2026-12-25 用户确认"热点优先+东财定序"):
  ① 命中当日涨停板块榜(同花顺, 按涨停家数) → 越热越靠前
  ② 命中主线产业链关键词
  ③ 东财精准概念排名
  ④ 兜底按词表顺序
落盘: data/cache/store/stock_concept/<YYYY-MM-DD>.json  {code: {"tags": [...], "em": [...], "ts": unix}}
策略: 前端 10 秒轮询, get_tags 只读本地, 缺失的由后台线程渐进补齐(每次最多 PREFETCH_N 只)
"""
import datetime
import re
import threading
import time

import requests

import config_common as config
from common import market_store

DATASET = "stock_concept"
PREFETCH_N = 8          # 每次后台补齐最多抓几只, 防止一次拉太多拖慢轮询
KEEP_MAX = 40           # 单只最多存几个标签(同花顺页一般 20~40 个, 不再截断到 12)
POOL_N = 6              # 代表池大小: 东财精准概念前N个视为"核心归属", 池内再按当日热度排
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
# 噪声: 公司事件/资金/区域/时点类, 不是产业题材
_NOISE = re.compile(r"(预增|预减|预盈|预亏|季报|年报|中报|业绩|回购|增持|减持|股权|重组|并购|"
                    r"定增|解禁|融资融券|股通|漂亮|专精特新|国企改革|创投|参股|分拆|破净|"
                    r"低价|次新|龙虎榜|重仓|调研|举牌|摘帽|ST|MSCI|富时|标普|机构|QFII|基金|"
                    r"北向|昨日|涨停|跌停|高送转|分红|指数|证金|汇金|持股|高股息|超级品牌|"
                    r"人民币贬值|京津冀|西部大开发|长三角|粤港澳|自贸区|一带一路|乡村振兴|数字乡村|"
                    r"新疆|西藏|海南|雄安|成渝|东北振兴|风险提示|连续亏损|不分红|中盘股|题材股|"
                    r"高市盈率|高振幅|高换手|成交前十|热股|央国企改革|国企|独角兽|MSCI)")
_LOCK = threading.Lock()
_RUNNING = [False]


def _norm(s):
    """标签归一化(用于跨源匹配): 去"概念/板块/Ⅱ/Ⅲ"与括号内容"""
    s = str(s or "")
    s = re.sub(r"[（(].*?[)）]", "", s)
    for pat in ("概念", "板块", "Ⅱ", "Ⅲ", "指数", " "):
        s = s.replace(pat, "")
    return s.strip()


def _keywords():
    """主线产业链关键词(标签排序第二优先)"""
    out = []
    for kws in (getattr(config, "THEME_TAG_FAMILY", None) or {}).values():
        out.extend(kws or ())
    return out


def _hot_map(day=None):
    """当日题材板块榜 → {归一化板块名: 名次}, 越热名次越小"""
    try:
        from common import theme_tag
        rows = theme_tag.block_top(day or datetime.date.today().isoformat()) or []
    except Exception:
        return {}
    rows = sorted(rows, key=lambda r: -(r.get("zt") or 0))
    out = {}
    for i, r in enumerate(rows):
        k = _norm(r.get("name"))
        if k and k not in out:
            out[k] = i
    return out


def _fetch_ths(code):
    """同花顺个股概念词表(过滤噪声, 保留原始顺序)"""
    try:
        r = requests.get(f"http://basic.10jqka.com.cn/{code}/concept.html",
                         headers={**_UA, "Referer": "http://basic.10jqka.com.cn/"}, timeout=10)
        r.encoding = "gbk"
        raw = re.findall(r'class="gnName"[^>]*>\s*([^<]+?)\s*<', r.text or "")
    except Exception:
        return None
    clean = [t.strip() for t in raw if t and t.strip()]
    tags = []
    for t in clean:
        if _NOISE.search(t) or t in tags:
            continue
        tags.append(t)
    if not tags:                       # 全被过滤(如银行/纯事件驱动票): 退回原始前2个
        tags = list(dict.fromkeys(clean))[:2]
    return tags[:KEEP_MAX]


def _fetch_em(code):
    """东财 F10 精准概念(IS_PRECISE=1), 返回按 BOARD_RANK 的稳定顺序"""
    sec = code + (".SZ" if code[0] in "0123" else ".SH")
    try:
        r = requests.get("https://datacenter.eastmoney.com/securities/api/data/v1/get",
                         params={"reportName": "RPT_F10_CORETHEME_BOARDTYPE",
                                 "columns": "BOARD_NAME,IS_PRECISE,BOARD_RANK",
                                 "filter": f'(SECUCODE="{sec}")', "pageNumber": 1,
                                 "pageSize": 80, "sortTypes": 1, "sortColumns": "BOARD_RANK",
                                 "source": "HSF10", "client": "PC"},
                         headers={**_UA, "Referer": "https://emweb.securities.eastmoney.com/"},
                         timeout=10)
        rows = (r.json().get("result") or {}).get("data") or []
    except Exception:
        return []
    return [str(x.get("BOARD_NAME")) for x in rows if str(x.get("IS_PRECISE")) == "1"]


def _prefetch(codes):
    cache = market_store.load(DATASET)
    todo = [c for c in codes if c not in cache]
    if not todo:
        return
    with _LOCK:
        if _RUNNING[0]:
            return
        _RUNNING[0] = True
    try:
        got = {}
        for c in todo[:PREFETCH_N]:
            tags = _fetch_ths(c)
            if tags is None:
                continue
            got[c] = {"tags": tags, "em": _fetch_em(c) or [], "ts": int(time.time())}
            time.sleep(0.15)
        if got:
            market_store.merge(DATASET, got)
    except Exception as e:
        print(f"[细分题材] 补齐失败: {str(e)[:60]}")
    finally:
        with _LOCK:
            _RUNNING[0] = False


def _order(entry, hot, kws):
    """代表池=东财精准概念前 POOL_N 个(主营/核心), 池内按当日热度(涨停家数)重排,
    池外其余标签按 东财序 → 词表序 追加在尾部(仅供悬停查看)。
    2026-12-25: 纯热点排序会让泛概念(机器人/人工智能/华为)霸榜,
    纯东财序又会出现"两轮车"排在"减速器"前, 故改为"先定代表池再池内按热度排"。"""
    ths = [t for t in dict.fromkeys(entry.get("tags") or []) if not _NOISE.search(t)]
    em = [t for t in dict.fromkeys(entry.get("em") or []) if not _NOISE.search(t)]
    base = em or ths
    pool = base[:POOL_N]
    rest = base[POOL_N:]
    pool.sort(key=lambda t: (hot.get(_norm(t), 999), base.index(t)))
    return pool + rest + [t for t in ths if t not in pool and t not in rest]


def get_tags(codes, prefetch=True):
    """{code: [标签...](已排序)}; 只读本地, 缺失的起后台线程渐进补齐(不阻塞调用方)"""
    codes = [str(c) for c in (codes or []) if c]
    cache = market_store.load(DATASET)
    hot, kws = _hot_map(), _keywords()
    out = {}
    for c in codes:
        e = cache.get(c) or {}
        out[c] = _order(e, hot, kws) if (e.get("tags") or e.get("em")) else []
    if prefetch:
        missing = [c for c in codes if not out.get(c)]
        if missing and not _RUNNING[0]:
            threading.Thread(target=_prefetch, args=(missing,), daemon=True).start()
    return out
