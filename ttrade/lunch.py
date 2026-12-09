# -*- coding: utf-8 -*-
"""
午盘重预测 (11:31 触发)
====================================
在主进程午休时刻(11:31)被调用, 读取上午1分钟走势, 对 t_plan.csv 的做T区间
做午盘二次调整, 写回同一文件(runner 检测 mtime 变化自动重载并重置当日T量缓存),
下午按新计划执行. 与 auction.py 同哲学: 所有调整都是 ATR×系数的小幅偏移,
不做剧烈重算; 区别在于 auction 只看"昨收→今开"一个变量, lunch 看整个上午演化.

上午形态分类(开盘/上午收盘/上午高低点/上午VWAP):
  up 单边上涨    涨幅≥+1.5%且收盘>VWAP       -> 低吸区上移(防回落接飞刀)
  v_recover 探底回升 低点≤开盘-1%且收盘收复VWAP -> 低吸区抬至回踩确认位(VWAP-0.5ATR)
  down 单边下跌  跌幅≤-1%且收盘<VWAP          -> 区间整体下移(反弹即卖不贪)
  flat 窄幅震荡  其余                          -> 计划维持不动

T量调整(仅弱市防御): 大盘bad环境且非up形态 -> T量减半; 个股形态不单独削量
(down形态下午冲高概率71%为各形态最高, 跌势减半挡反弹兑现).
次日不受影响: TPLAN_GEN_EN=True 时 9:26 重新生成全量计划.
"""
import os
import sys
import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import config_ttrade as config
from common import quotes, notify
from common import mkt_judge
from ttrade import state as tstate
from ttrade import account
from ttrade import vote
from ttrade.auction import _load_last_close_atr, _plan_to_rows, _rows_to_plan_file

# 形态判定阈值
_UP_TH = 0.015            # 单边上涨: 上午涨幅≥+1.5%
_DOWN_TH = -0.010         # 单边下跌: 上午跌幅≤-1%
_DIP_TH = -0.010          # 探底: 上午低点距开盘≤-1%

# 调整幅度(ATR倍数, 与auction.py同量级)
# 定参依据(2026-11-23, 21交易日140样本统计): 各形态下午冲高均值+0.6%~+1.7%
# (60~71%概率冲过11:30价), 故up/v_recover高抛区不上移(保留冲高兑现);
# 下午低点均值-1.4%~-1.6%, 低吸区上移/抬确认位防回落接飞刀有效
_UP_BUY_SHIFT = 0.3       # up: 低吸区上移
_UP_SELL_SHIFT = 0.0      # up: 高抛区不上移(下午冲高+1.28%均值, 上移挡兑现)
_DIVER_BUY_FLOOR_K = 0.5  # v_recover: 低吸区下限抬至 VWAP-0.5ATR(回踩确认位)
_DIVER_SELL_SHIFT = 0.0   # v_recover: 高抛区不上移(下午冲高+0.94%均值)
_DOWN_BUY_SHIFT = 0.3     # down: 低吸区下移
_DOWN_SELL_SHIFT = 0.3    # down: 高抛区下移(反弹即卖不贪)

# v3联动参数(实盘ttrade_v3与回测bt_ttrade共用)
_V3_PT_BLOCK_DOWN = True  # down形态: 下午禁正T(v3的one_way_dn只看竞价gap, lunch用上午实际走势确认)
_V3_PT_DEV_VR = 0.008     # v_recover形态: 正T VWAP乖离门槛放宽到-0.8%(44样本统计:
                          # 下午最小乖离中位-0.64%, -1.5%仅16%日可达; 上午已证明有承接)

_SHAPE_CN = {"up": "单边上涨", "v_recover": "探底回升",
             "down": "单边下跌", "flat": "窄幅震荡"}


def am_bars(code, td):
    """上午1分钟bar切片(时间≤11:30); 不足20根视为数据不足返回[]"""
    try:
        bars = quotes.get_bars_1m(code) or []
    except Exception:
        return []
    am = [b for b in vote.bars_of_day(bars, td) if b["dt"][11:16] <= "11:30"]
    return am if len(am) >= 20 else []


def classify(am):
    """上午形态分类(纯函数, 供回测复用): 返回(形态, 指标dict)
    指标: open/close/high/low=上午OHLC, vwap=上午VWAP, pct=上午涨幅"""
    if len(am) < 20:
        return None, {}
    o, c = am[0]["open"], am[-1]["close"]
    hi = max(b["high"] for b in am)
    lo = min(b["low"] for b in am)
    vwap, _ = vote.calc_vwap(am)
    if not vwap or not o or o <= 0:
        return None, {}
    pct = c / o - 1
    lo_pct = lo / o - 1
    info = {"open": o, "close": c, "high": hi, "low": lo,
            "vwap": vwap, "pct": pct, "lo_pct": lo_pct}
    # 探底回升优先归类(深跌后收复VWAP是比"涨幅达标"更可操作的信号)
    if lo_pct <= _DIP_TH and c >= vwap:
        return "v_recover", info
    if pct >= _UP_TH and c > vwap:
        return "up", info
    if pct <= _DOWN_TH and c < vwap:
        return "down", info
    return "flat", info


def pm_lot(t_qty, shape, regime_bad):
    """下午T量: 仅大盘bad环境且非up形态时减半(弱市防御);
    个股形态不单独削量(21日140样本: down形态下午冲高概率71%为各形态最高,
    跌势日减半挡反弹兑现利润; 重复开腿由v3腿数上限防); 返回None=不调整"""
    lot = t_qty if t_qty and t_qty > 0 else 0
    if lot <= 0 or not regime_bad or shape == "up":
        return None
    lot = lot // 2 // 100 * 100
    return max(lot, 100)


def _shift_zone(lo, hi, shift):
    """区间整体平移shift(可负), 返回(新lo, 新hi); 区间为空返回原值"""
    if lo is None or hi is None:
        return lo, hi
    return round(lo + shift, 2), round(hi + shift, 2)


def adjust_row(row, shape, info, atr, regime_bad):
    """按形态对一只票的计划行做午盘调整, 返回(新行, 说明list); 无变更返回(row, [])"""
    if shape is None or not info or not atr or atr <= 0:
        return row, []
    notes = []
    row = dict(row)
    lot = row.get("t_qty")

    # ── 区间调整 ──
    if shape == "up":
        row["buy_low"], row["buy_high"] = _shift_zone(
            row.get("buy_low"), row.get("buy_high"), atr * _UP_BUY_SHIFT)
        notes.append(f"单边上涨{info['pct']*100:+.1f}% 低吸区上移{atr*_UP_BUY_SHIFT:.2f}"
                     f"(防回落接飞刀)")
    elif shape == "v_recover":
        floor = round(info["vwap"] - atr * _DIVER_BUY_FLOOR_K, 2)
        if row.get("buy_low") is not None and row["buy_low"] < floor:
            width = (row.get("buy_high") or row["buy_low"]) - row["buy_low"]
            row["buy_low"] = floor
            row["buy_high"] = round(floor + width, 2)
            notes.append(f"探底回升(低点{info['lo_pct']*100:+.1f}%收复VWAP) "
                         f"低吸区抬至回踩确认位{floor}")
    elif shape == "down":
        row["buy_low"], row["buy_high"] = _shift_zone(
            row.get("buy_low"), row.get("buy_high"), -atr * _DOWN_BUY_SHIFT)
        row["sell_low"], row["sell_high"] = _shift_zone(
            row.get("sell_low"), row.get("sell_high"), -atr * _DOWN_SELL_SHIFT)
        notes.append(f"单边下跌{info['pct']*100:+.1f}% 区间下移{atr*_DOWN_SELL_SHIFT:.2f}"
                     f"(反弹即卖不贪)")

    # ── T量调整(仅弱市防御) ──
    if lot and lot > 0:
        new_lot = pm_lot(lot, shape, regime_bad)
        if new_lot and new_lot != lot:
            notes.append(f"T量{lot}→{new_lot}(大盘弱势减半)")
            row["t_qty"] = new_lot

    if not notes:
        return row, []
    return row, notes


def _regime_bad(now):
    """大盘门控快照(供T量减半判断): bad=True; 数据缺失按False"""
    try:
        iq = quotes.get_index_quote()
        ib = quotes.get_bars_1m(config.REGIME_INDEX_ALIAS)
        reg = vote.regime_state(iq, vote.bars_of_day(ib, tstate.today_str(now)))
        return reg.get("state") == "bad", reg.get("reason", "")
    except Exception:
        return False, "大盘数据缺失"


def repredict(state, now=None, dry=False):
    """11:31 午盘重预测入口: 上午形态 → 调整下午做T区间/T量 → 写回 → 推送摘要
    返回调整明细list[(code, name, note), ...]"""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return []
    plan = tstate.load_t_plan()
    if not plan:
        return []
    td = now.strftime("%Y-%m-%d")
    regime_bad, regime_why = _regime_bad(now) if config.QUANT_ENABLED else (False, "")
    # 大盘大方向(2026-12-09): 午盘重预测同样先看大盘, 结论随摘要推送
    mkt_j = None
    try:
        mkt_j = mkt_judge.judge()
        print("[大盘大方向] " + mkt_judge.brief(mkt_j))
    except Exception as e:
        print("[大盘大方向] 午盘研判失败(不阻断):", e)

    orig_rows = _plan_to_rows(plan)
    new_rows, all_notes, shapes = [], [], {}
    n_nodata = 0
    for r in orig_rows:
        code = r["code"]
        am = am_bars(code, td)
        shape, info = classify(am)
        shapes[code] = shape
        if shape is None:
            n_nodata += 1        # 1分钟数据不足(源故障/停牌): 不调整不报错
        atr = _load_last_close_atr(code)[1]
        nr, notes = adjust_row(r, shape, info, atr, regime_bad)
        if notes:
            nr["说明"] = (nr.get("说明") or "") + " | 午盘调整(" + ",".join(notes) + ")"
            all_notes.extend([(code, r["name"], n) for n in notes])
        new_rows.append(nr)

    # v3联动: 当日形态写入state(rollover每日重置), ttrade_v3正T判断读取
    # (down->下午禁正T / v_recover->乖离门槛放宽, 开关见config.V3_LUNCH_*)
    if not dry:
        state["lunch_shape"] = shapes
        tstate.save_state(state)

    # 汇总(含未调整票的形态, 供摘要展示)
    n_adj = sum(1 for c, _, _ in all_notes)
    if n_adj == 0:
        print(f"[午盘重预测 {now.strftime('%H:%M:%S')}] "
              f"{len(new_rows) - n_nodata}只票上午均窄幅震荡, 计划不变"
              + (f"({n_nodata}只数据不足跳过)" if n_nodata else ""))
        return []

    if dry:
        print(f"[DRY] 午盘重预测 {n_adj}项调整:")
        for c, n, note in all_notes:
            print(f"  {c} {n}: {note}")
        return all_notes

    _rows_to_plan_file(new_rows)
    mtime = datetime.datetime.fromtimestamp(os.path.getmtime(config.T_PLAN_CSV))
    print(f"[午盘重预测 {mtime.strftime('%H:%M:%S')}] {n_adj}项调整, "
          f"已写回 t_plan.csv")
    # 推送摘要(11:35前送达, 留足午休人工复核时间)
    lines = [f"11:31 午盘重预测 · {len(new_rows)}只票 / {n_adj}项调整"]
    if regime_why:
        lines.append(f"大盘: {regime_why}")
    if mkt_j:
        lines.append("🧭 " + mkt_judge.brief(mkt_j))
    for c, n, note in all_notes:
        lines.append(f"  • {c} {n}: {note}")
    try:
        notify.send("🍱 午盘重预测 · t_plan 已更新", "\n".join(lines))
    except Exception as e:
        print("[午盘重预测] 推送失败:", e)
    return all_notes


if __name__ == "__main__":
    dry = "--test" in sys.argv or "--dry" in sys.argv
    st = tstate.load_state() or tstate.init_state()
    repredict(st, datetime.datetime.now(), dry=dry)
