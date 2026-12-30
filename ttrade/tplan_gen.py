# -*- coding: utf-8 -*-
"""
t_plan 每日自动生成 (9:25 程序启动时触发)
==========================================
每日开盘前根据四因子重算做T计划价位, 覆盖写内部 t_plan.csv
(config_common.T_PLAN_CSV = data/ttrade/t_plan.csv):
  因子A 个股行情(技术面基准): 现价锚定(2026-12-07 重构) ->
      锚 = 当日竞价价(9:26取数), 取不到用昨收 ->
      低吸区 = [锚-FAR×ATR, 锚-NEAR×ATR], 高抛区 = [锚+NEAR2×ATR, 锚+FAR2×ATR],
      止损线 = 低吸下限 - S×ATR, 单次T价差 = max(0.15, 0.5×ATR)
      BOLL降级为方向过滤: 锚<中轨(弱势) 高抛贴价+低吸加深; 锚<下轨-0.5ATR 低吸置空
      (旧法锚在BOLL下轨/中轨, 趋势期跟不上价格, 带宽1.9×ATR远超日内振幅, 已作废)
      V3_LEVELS_EN=True 时改为价位驱动(2026-12-13): 支撑位/压力位/筹码密集区
      生成区间(ttrade/levels.py), 无有效价位时回退上述ATR档
  因子B 大盘竞价: |竞价涨跌|≥2.5% -> 低吸置空观望(锚定后只保留该风险闸, 不再偏移价位)
  因子C 个股竞价: |gap|≥max(3%, 2ATR) -> 低吸置空; 平开但放量(量比≥3) -> 高抛上移
      (锚已取竞价价, 原多档偏移会与锚重复计入, 2026-12-07 收敛)
  因子D 个股新闻: 近3日新闻标题关键词判定 ->
      利空(减持/立案/预亏...) 当日停低吸 / 利好(预增/中标/回购...) 低吸高抛区上移
票池来自现有计划(首跑从旧外部文件 T_PLAN_LEGACY_CSV 种子导入), 只重算价位不换票;
手工修改内部 t_plan.csv 当日即时生效(runner mtime 热加载), 次日9:25被重算覆盖。
生成失败不阻塞主流程: 整体捕获异常保留现有计划并日志告警。
"""
import os
import sys
import shutil
import datetime

# 支持 python ttrade/tplan_gen.py 直接运行: 把项目根加入 sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import config_ttrade as config
from common import quotes, notify
from common import mkt_judge
from ttrade import state as tstate
from core.indicators import build_ind
from ttrade import auction

# 新闻关键词词典(命中即判定; 利空优先于利好)
_NEWS_BAD = ("减持", "质押", "立案", "调查", "预亏", "亏损", "诉讼", "违规",
             "退市", "商誉减值", "下调", "警示", "处罚", "冻结", "问询")
_NEWS_GOOD = ("预增", "中标", "回购", "增持", "分红", "签约", "获批", "扭亏",
              "业绩增长", "订单", "合作")


def _seed_import():
    """首跑种子迁移: 内部计划不存在时从旧外部文件复制(票池/T量/量比门槛来源),
    价位随后被四因子全量重算覆盖"""
    if os.path.exists(config.T_PLAN_CSV):
        return
    if config.T_PLAN_LEGACY_CSV and os.path.exists(config.T_PLAN_LEGACY_CSV):
        shutil.copy2(config.T_PLAN_LEGACY_CSV, config.T_PLAN_CSV)
        print(f"[t_plan] 种子导入: {config.T_PLAN_LEGACY_CSV} -> {config.T_PLAN_CSV}")
    else:
        print("[t_plan] 内部计划与旧种子文件均不存在, 本轮跳过生成")


def _load_rows():
    """直接读内部 t_plan.csv 全部列(含T类型/说明原值保留) -> auction row 结构列表;
    load_t_plan()不解析T类型/说明, 直接读CSV避免写回时丢失这两列"""
    import csv
    rows = []
    try:
        with open(config.T_PLAN_CSV, encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                code = (r.get("代码") or "").strip()
                if len(code) != 6 or not code.isdigit():
                    continue
                _f = lambda k: None if not (r.get(k) or "").strip() else float(r[k])
                rows.append({
                    "code": code,
                    "name": (r.get("名称") or "").strip() or code,
                    "T类型": (r.get("T类型") or "").strip(),
                    "说明": (r.get("说明") or "").strip(),
                    "buy_low": _f("低吸下限"), "buy_high": _f("低吸上限"),
                    "buy_vr_max": _f("低吸量比上限"),
                    "sell_low": _f("高抛下限"), "sell_high": _f("高抛上限"),
                    "sell_vr_min": _f("高抛量比下限"),
                    "stop_loss": _f("止损线"),
                    "min_spread": _f("单次T价差下限"),
                    "t_qty": _f("T量"),
                })
    except FileNotFoundError:
        return []
    return rows


def _base_from_anchor(row, ind, i, anchor, atr, is_auction):
    """因子A: 现价锚定重算价位(overwrite row); 返回说明list
    锚=竞价价(9:26), 取不到用昨收; BOLL只做方向过滤:
      锚<BOLL中轨 -> 弱势: 高抛贴价(×WEAK_SELL_CUT 反弹即卖), 低吸加深(+WEAK_BUY_ADD ATR)
      锚<BOLL下轨-0.5ATR -> 破位: 低吸置空(不接飞刀), 止损线照算"""
    lo, mid, atr = ind.get("lo", [None])[i], ind.get("mid", [None])[i], ind["atr"][i]
    if not (lo and mid and atr and atr > 0 and anchor and anchor > 0):
        return []
    bn, bf = config.TP_BUY_NEAR, config.TP_BUY_FAR
    sn, sf = config.TP_SELL_NEAR, config.TP_SELL_FAR
    weak = anchor < mid
    if weak:
        bn, bf = bn + config.TP_WEAK_BUY_ADD, bf + config.TP_WEAK_BUY_ADD
        sn, sf = sn * config.TP_WEAK_SELL_CUT, sf * config.TP_WEAK_SELL_CUT
    row["buy_high"] = round(anchor - bn * atr, 2)
    row["buy_low"] = round(anchor - bf * atr, 2)
    row["sell_low"] = round(anchor + sn * atr, 2)
    row["sell_high"] = round(anchor + sf * atr, 2)
    row["stop_loss"] = round(row["buy_low"] - config.TP_STOP_A * atr, 2)
    row["min_spread"] = round(max(0.15, config.TP_SPRD_A * atr), 2)
    notes = [f"现价锚定({'竞价' if is_auction else '昨收'} {anchor:.2f}): "
             f"低吸{row['buy_low']}~{row['buy_high']}(-{bf:.2f}~-{bn:.2f}ATR), "
             f"高抛{row['sell_low']}~{row['sell_high']}(+{sn:.2f}~+{sf:.2f}ATR), "
             f"止损{row['stop_loss']}, ATR={atr:.2f}"
             + ("; 锚在BOLL中轨下方, 高抛贴价反弹即卖" if weak else "")]
    if anchor < lo - config.TP_BREAK_ATR * atr:
        row["buy_low"], row["buy_high"] = None, None
        notes.append(f"锚{anchor:.2f}低于BOLL下轨{lo:.2f}超{config.TP_BREAK_ATR:g}ATR, "
                     f"低吸置空防接飞刀")
    return notes


def _levels_plan(row, bars, ind, i, anchor, atr):
    """因子A替代(2026-12-13): 支撑位/压力位/筹码密集区定价(ttrade/levels.py);
    价位缺失/异常时回退ATR档锚定; 返回说明list"""
    from ttrade import levels as lv_mod
    z = None
    if getattr(config, "LV_CHIP_EN", True):
        try:
            from ttrade import chip as chip_mod
            z = chip_mod.chip_zone(bars)
        except Exception as e:
            print("[t_plan] 筹码密集区计算失败(仅用价位):", e)
    lv = lv_mod.daily_levels(bars, z)
    p = lv_mod.plan(anchor, atr, lv)
    if not p:
        return _base_from_anchor(row, ind, i, anchor, atr, bool(anchor))
    row.update(p)
    return [lv_mod.describe(anchor, lv, p)]


def _mkt_guard(row, mkt_pct):
    """因子B: 大盘竞价极端风险闸(锚定后不再按1%档偏移价位, 与竞价锚重复); 返回说明list"""
    if mkt_pct is None or abs(mkt_pct) < config.TP_MKT_EXTREME:
        return []
    row["buy_low"], row["buy_high"] = None, None
    return [f"大盘竞价{mkt_pct:+.1f}%≥{config.TP_MKT_EXTREME:g}%, 低吸置空观望"]


def _news_shift(row, code, atr):
    """因子D: 近3日新闻情绪修正; 返回说明list(无新闻/接口失败=不调整)"""
    if not config.TP_NEWS_EN:
        return []
    try:
        news = quotes.fetch_stock_news(code, lmt=config.TP_NEWS_LMT)
    except Exception:
        return []
    today = datetime.date.today()
    cut = today - datetime.timedelta(days=config.TP_NEWS_DAYS)
    recent = []
    for n in news:
        try:
            d = datetime.datetime.strptime(n["time"][:10], "%Y-%m-%d").date()
        except Exception:
            continue
        if d >= cut:
            recent.append(n)
    text = " ".join(n["title"] for n in recent)
    if not text:
        return []
    if any(w in text for w in _NEWS_BAD):
        row["buy_low"], row["buy_high"] = None, None
        return [f"近{config.TP_NEWS_DAYS}日利空新闻停吸: {recent[0]['title'][:30]}"]
    if any(w in text for w in _NEWS_GOOD):
        s = config.TP_NEWS_SHIFT * atr
        if row.get("buy_low"):
            row["buy_low"] = round(row["buy_low"] + s, 2)
            row["buy_high"] = round(row["buy_high"] + s, 2)
        if row.get("sell_low"):
            row["sell_low"] = round(row["sell_low"] + s, 2)
            row["sell_high"] = round(row["sell_high"] + s, 2)
        return [f"近{config.TP_NEWS_DAYS}日利好新闻区带上移{s:.2f}: {recent[0]['title'][:30]}"]
    return []


def _gap_guard(row, q, atr, last_close):
    """因子C(9:26竞价): 锚已取竞价价, 这里只保留风险闸与量比佐证, 不再按档位偏移价位
    (原0.5~3%多档偏移是为静态均线锚做补偿, 与竞价锚重复计入, 2026-12-07 收敛)"""
    if not q or not q.get("price") or last_close <= 0 or atr <= 0:
        return []
    gap_pct = (q["price"] - last_close) / last_close * 100
    gap_atr = atr / last_close * 100        # 2ATR对应的百分比阈值
    if abs(gap_pct) >= max(config.TP_G3, 2 * gap_atr):
        row["buy_low"], row["buy_high"] = None, None
        return [f"竞价{'高开' if gap_pct > 0 else '低开'}{gap_pct:+.1f}%(≥2ATR) 低吸置空"
                + ("防追高" if gap_pct > 0 else "防接飞刀")]
    vr = q.get("vr")
    if abs(gap_pct) < config.TP_G1 and vr is not None and vr >= config.TP_VR_TH \
            and row.get("sell_low"):
        s = config.TP_S1 * atr
        row["sell_low"] = round(row["sell_low"] + s, 2)
        row["sell_high"] = round(row["sell_high"] + s, 2)
        return [f"平开{gap_pct:+.1f}%但竞价放量(vr={vr:.1f}) 高抛上移{s:.2f}"]
    return []


def _ml_news_note(code, now):
    """v3(2026-11-16 因子E): 注入SVM今日方向+隔夜新闻雷达评分到计划说明
    仅展示参考(不改价位); 实际闸门在交易层ttrade_v3生效"""
    parts = []
    td = now.strftime("%Y-%m-%d")
    try:
        from ttrade import ml_guide
        p = ml_guide.day_pred(code, td) \
            if getattr(config, "V3_ML_EN", False) else None
        if p == 1:
            parts.append("ML今日看涨(正T为主,已禁反T卖)")
        elif p == 0:
            parts.append("ML今日看跌(反T为主,已禁正T+回补)")
    except Exception:
        pass
    try:
        from ttrade import news_radar
        sc, hits = news_radar.score_at(code, td)
        if hits:
            parts.append(f"隔夜新闻{('+' + str(sc)) if sc > 0 else sc}分({hits}条)")
    except Exception:
        pass
    return parts


def generate_daily_plan(now=None, dry=False, intraday=False):
    """9:26 入口: 四因子重算并覆盖写内部 t_plan.csv; 返回说明汇总list
    时点=9:26:00(集合竞价9:25撮合完, 行情快照~9:25:30稳定, 9:26数据最完整)
    intraday=True(2026-12-25): 盘中定时重算, 锚改用当前实时价, 并跳过竞价gap闸
    (盘中涨跌幅不等于竞价跳空, 用竞价闸会误判低吸置空)"""
    import re as _re
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return []
    # 等待竞价结果(9:25:00撮合完成, 9:26整取数最稳定):
    # 盘前 f2=0.0 会被误判"跳空极宽"导致低吸区被误置空
    ready = datetime.time(9, 26, 0)
    if not dry and not intraday and now.time() < ready and now.hour == 9:
        wait = (datetime.datetime.combine(now.date(), ready) - now).total_seconds()
        print(f"[t_plan] 等待竞价结果 {wait:.0f}s ...")
        import time as _t
        _t.sleep(max(wait, 0))
        now = datetime.datetime.now()
    _seed_import()
    rows = _load_rows()
    if not rows:
        print("[t_plan] 无计划可生成(空票池)")
        return []
    mkt_q = {}
    try:
        mkt_q = quotes.fetch_quotes([config.REGIME_INDEX_ALIAS])
    except Exception as e:
        print("[t_plan] 大盘竞价获取失败(跳过因子B):", e)
    mkt = mkt_q.get(config.REGIME_INDEX_ALIAS) or (next(iter(mkt_q.values())) if mkt_q else None)
    mkt_pct = mkt.get("pct") if mkt else None
    # 大盘大方向预估(2026-12-09): 做T计划生成前先定方向, 结论随9:26推送给用户
    mkt_j = None
    try:
        mkt_j = mkt_judge.judge()
        print("[大盘大方向] " + mkt_judge.brief(mkt_j))
    except Exception as e:
        print("[大盘大方向] 研判失败(不阻断计划生成):", e)
    all_notes, generated = [], 0
    for k, row in enumerate(rows):
        code, name = row["code"], row.get("name") or row["code"]
        # 原说明剔除前次自动生成段(防每日累积膨胀), 只保留用户手工注释
        old_parts = [p for p in (row.get("说明") or "").split(" | ")
                     if p.strip() and not _re.match(
                         r"^(\d{1,2}:\d{2})?(自动生成|盘中重算|午盘调整)\(",
                         p.strip())]
        old_note = " | ".join(old_parts)
        notes = []
        try:
            # 2026-12-18 修正: lmt 60→80. 9:26增量缓存常已带今日形成中bar,
            # 剔除后若只剩59根, chip_zone(60日窗口+中位量定流通盘)结果会漂移
            # (如300285低吸下限/止损差3.5元); 多拉20根后仍留≥60根, 与env_of同窗口
            bars = quotes.fetch_kline_bars(code, klt=101, lmt=80)
            if bars and bars[-1]["dt"][:10] == now.strftime("%Y-%m-%d"):
                bars = bars[:-1]           # 9:26时点丢弃今日forming bar(指标只用昨日收盘)
            ind = build_ind(bars)
            i = len(bars) - 1
            atr = ind["atr"][i] or 0
            last_close = bars[i]["close"]
            try:
                q = quotes.fetch_quotes([code]).get(code) or {}
            except Exception:
                q = {}
            anchor = q.get("price") or last_close      # 竞价价(9:26)优先, 取不到用昨收
            notes += _levels_plan(row, bars, ind, i, anchor, atr) \
                if getattr(config, "V3_LEVELS_EN", False) \
                else _base_from_anchor(row, ind, i, anchor, atr, bool(q.get("price")))
            notes += _mkt_guard(row, mkt_pct)                            # 因子B
            if not intraday:
                notes += _gap_guard(row, q, atr, last_close)             # 因子C(仅竞价)
            notes += _news_shift(row, code, atr)                         # 因子D
            notes += _ml_news_note(code, now)                            # 因子E(v3参考)
        except Exception as e:
            print(f"[t_plan] {name}({code}) 生成异常, 保留原价位:", e)
            notes = [f"生成异常保留原价位: {e}"]
        if notes:
            generated += 1
            label = f"{now.strftime('%H:%M')}盘中重算" if intraday else "9:26自动生成"
            row["说明"] = label + "(" + "; ".join(notes) + ")" \
                + (" | " + old_note if old_note else "")
        all_notes.append((code, name, notes))
    if dry:
        print(f"[DRY] t_plan 生成 {generated}/{len(rows)}只有调整, 大盘竞价={mkt_pct}%")
        if mkt_j:
            print("[DRY] " + mkt_judge.brief(mkt_j))
        for c, n, notes in all_notes:
            print(f"  {c} {n}:")
            for x in notes:
                print(f"    - {x}")
        return all_notes
    auction._rows_to_plan_file(rows)
    _push_report(all_notes, rows, generated, mkt_pct, mkt_j=mkt_j)
    print(f"[t_plan {now.strftime('%H:%M:%S')}] {generated}/{len(rows)}只有调整, "
          f"已写入 {config.T_PLAN_CSV}")
    return all_notes


def _code_ver():
    """代码版本标识: 监控进程加载的源码(ttrade/common/core)中最新修改的文件;
    进程启动早于该修改 = 内存里仍是旧代码(2026-12-08监控进程早于tplan_gen改动却未察觉)"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    latest, name = None, ""
    for sub in ("ttrade", "common", "core"):
        d = os.path.join(root, sub)
        for r, _dirs, files in os.walk(d):
            for f in files:
                if f.endswith(".py"):
                    mt = os.path.getmtime(os.path.join(r, f))
                    if latest is None or mt > latest:
                        latest, name = mt, f
    if latest is None:
        return ""
    ver = f"代码版本 {datetime.datetime.fromtimestamp(latest):%m-%d %H:%M}({name})"
    if config.PROC_START.timestamp() < latest:
        ver += notify.colored("⚠进程早于代码未重启", config.C_ORANGE)
    return ver


def _push_report(all_notes, rows, generated, mkt_pct, mkt_j=None):
    """9:26 计划推送: HTML彩色表格(深蓝灰底表头, 低吸绿/高抛红/止损橙)
    mkt_j: common.mkt_judge 的大盘大方向结论(2026-12-09), 置于表格上方作为当日前提"""
    def _num(v):
        return "—" if v is None else f"{v:.2f}"

    def _zone(lo, hi, color):
        if lo is None:
            return notify.colored("置空", config.C_GRAY)
        return notify.colored(f"{_num(lo)}~{_num(hi)}", color)

    mkt_txt = ""
    if mkt_pct is not None:
        mc = config.C_RED if mkt_pct > 0 else (
            config.C_GREEN if mkt_pct < 0 else config.C_GRAY)
        mkt_txt = f" · 大盘竞价{notify.colored(f'{mkt_pct:+.2f}%', mc)}"
    trows = []
    for code, name, notes in all_notes:
        row = next((r for r in rows if r["code"] == code), {})
        note_html = ("<span style='color:#888888;font-size:11px;'>"
                     + "<br>".join("• " + x for x in notes) + "</span>") \
            if notes else "<span style='color:#bbbbbb;'>—</span>"
        trows.append([
            code, name,
            _zone(row.get("buy_low"), row.get("buy_high"), config.C_GREEN),
            _zone(row.get("sell_low"), row.get("sell_high"), config.C_RED),
            notify.colored(_num(row.get("stop_loss")), config.C_ORANGE),
            _num(row.get("min_spread")),
            row.get("T类型") or "—",
            note_html,
        ])
    mkt_line = ""
    if mkt_j:
        mkt_line = notify.colored("🧭 " + mkt_judge.brief(mkt_j), config.C_ORANGE) + "<br>"
    content = (notify.sec(f"t_plan 自动生成 · {generated}/{len(rows)} 只有调整{mkt_txt}"
                          f" · {_code_ver()}")
               + mkt_line
               + notify.table(["代码", "名称", "低吸区", "高抛区", "止损线",
                               "T价差", "T类型", "调整说明"], trows))
    try:
        notify.send("📋 9:26 t_plan 自动生成", content)
    except Exception as e:
        print("[t_plan] 推送失败:", e)


if __name__ == "__main__":
    import sys
    generate_daily_plan(dry="--dry" in sys.argv or "--test" in sys.argv)
