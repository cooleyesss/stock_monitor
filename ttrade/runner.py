# -*- coding: utf-8 -*-
"""
监控+做T模拟盘一体化主程序
========================================
一个进程同时完成: 实时监控告警 + AI守门 + 模拟盘做T + 微信推送
- 交易时段(工作日 9:30-11:30, 13:00-15:00) 每 REFRESH_SECONDS 秒拉一次行情
- 信号触发(价格区间+量比确认) -> 一次DeepSeek分析 -> 一条微信推送:
    告警(区间/量比/MACD) + AI结论 + 成交详情(持股/现金变动) + 当日T汇总
    AI建议观望且守门开启 -> 不成交; AI失败 -> 按原策略执行; 止损纪律优先不走AI
- 每天15:15推送收盘战报(今日做T盈亏+累计盈亏+AI研判统计+账户概况)
  并追加 v2.1 双模策略次日信号(core/adaptive.py, 回测固化策略的实盘落地)
用法:
    python ttrade/main.py            正常运行(循环)
    python ttrade/main.py --test     干跑一轮(不写状态/不推送/不下单, 打印AI结论)
    python ttrade/main.py --test-eod 预览收盘报告(仅打印)
    python ttrade/main.py --eod      收盘日跑(stop.ps1于15:15触发, 幂等): 收盘战报+看板+双模信号
                              与监控进程是否存活无关, 保证每天必有日报
    python ttrade/main.py --reset    删除状态文件, 从持仓CSV重新初始化
    python ttrade/main.py --manual-sell <代码|名称> <价格> <股数>   手动同步真实卖出
    python ttrade/main.py --backtest [--bt-days 5] [--bt-codes 600613,...] [--bt-zone-only]
                              历史回测(最近≤5个交易日分时逐bar回放量化引擎)
"""
import os
import sys
import time
import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# 支持 python ttrade/runner.py 直接运行: 把项目根加入 sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ttrade import config_ttrade as config
from common import mkt_judge
from common import notify
from common import quotes
from common import textparse
from ttrade import state as tstate
from ttrade import account
from ttrade import strategy
from ttrade import vote
from core import adaptive   # 跨层调用: 15:15 收盘战报追加量化策略次日信号(见 do_eod)

DRY_RUN = "--test" in sys.argv
TEST_EOD = "--test-eod" in sys.argv
EOD_RUN = "--eod" in sys.argv
RESET = "--reset" in sys.argv
MANUAL_SELL = "--manual-sell" in sys.argv
BACKTEST = "--backtest" in sys.argv
_MKT = {"date": None, "j": None}       # 大盘大方向当日缓存(见 _mkt_today)

if DRY_RUN:
    notify.DRY = True


_LIVE_PREP = {}   # (code, 日期) -> {"atr","lv"}: 盘中实时档位的日线基准, 每标的每日算一次


def _live_prep(code, today):
    """盘中实时档位用的日线基准(仅昨日已收盘日K, 无未来函数), 每日缓存一次"""
    key = (code, today)
    if key in _LIVE_PREP:
        return _LIVE_PREP[key]
    out = None
    try:
        bars = quotes.fetch_kline_bars(code, klt=101, lmt=80)
        if bars and bars[-1]["dt"][:10] == today:
            bars = bars[:-1]            # 剔除今日形成中bar, 指标只用昨日收盘
        if len(bars) >= 21:
            trs = [max(bars[i]["high"] - bars[i]["low"],
                       abs(bars[i]["high"] - bars[i - 1]["close"]),
                       abs(bars[i]["low"] - bars[i - 1]["close"]))
                   for i in range(-14, 0)]
            atr = sum(trs) / 14
            from ttrade import levels as lv_mod
            z = None
            if getattr(config, "LV_CHIP_EN", True):
                try:
                    from ttrade import chip as chip_mod
                    z = chip_mod.chip_zone(bars)
                except Exception:
                    z = None
            out = {"atr": atr, "lv": lv_mod.daily_levels(bars, z)}
    except Exception as e:
        print(f"[实时档位] {code} 日线基准获取失败: {e}")
    _LIVE_PREP[key] = out
    return out


def apply_live_levels(state, code, plan, px, now):
    """2026-12-25 盘中即时档位: 用当前价作锚实时算低吸/高抛/止损, 覆盖 t_plan 的静态价位
    t_plan.csv 至此降级为展示推送与T量来源, 不再作为交易价位入参
    防抖: 锚相对上次生效锚变动不足 LV_LIVE_DEBOUNCE 时沿用上次档位, 避免档位抖动"""
    prep = _live_prep(code, now.strftime("%Y-%m-%d"))
    if not prep or not prep.get("atr"):
        return False
    from ttrade import levels as lv_mod
    p = lv_mod.plan(px, prep["atr"], prep["lv"])
    if not p:
        return False
    today = now.strftime("%Y-%m-%d")
    cache = state.setdefault("live_levels", {})
    last = cache.get(code) or {}
    thr = getattr(config, "LV_LIVE_DEBOUNCE", 0.005)
    if (last.get("date") == today and last.get("anchor")
            and abs(px / last["anchor"] - 1) < thr and last.get("plan")):
        p = last["plan"]
    else:
        cache[code] = {"date": today, "anchor": px, "plan": p}
    for k in ("buy_low", "buy_high"):          # 破位置空 -> 删键(策略按无区间处理)
        if p.get(k) is None:
            plan.pop(k, None)
        else:
            plan[k] = p[k]
    plan["sell_low"] = p.get("sell_low")
    plan["sell_high"] = p.get("sell_high")
    if p.get("stop_loss"):
        plan["stop_loss"] = [p["stop_loss"]]
    if p.get("min_spread"):
        plan["min_spread"] = p["min_spread"]
    plan["live_anchor"] = px
    return True


def in_window(now):
    """工作日 9:30-11:30, 13:00-15:00"""
    if now.weekday() >= 5:
        return False
    t = now.time()
    am = datetime.time(9, 30) <= t <= datetime.time(11, 30)
    pm = datetime.time(13, 0) <= t <= datetime.time(15, 0)
    if config.LUNCH_BREAK:
        return am or pm
    return datetime.time(9, 30) <= t <= datetime.time(15, 0)


def seconds_to_next_window(now):
    """距下一个"需要醒来的时点"秒数(用于精确休眠); 窗口内返回0
    醒来时点(2026-11-16新闻雷达+SVM日频, 2026-11-23午盘重预测): 8:45(隔夜新闻汇总)
    / 9:00(ML日频重训) / 9:25(t_plan生成竞价) / 9:30开盘 / 11:31(午盘重预测)
    / 13:00午休结束; 收盘后睡到下一工作日8:45
    (监控进程15:15起不再被stop.ps1杀死, 过夜存活供次日早间雷达/训练)"""
    if now.weekday() >= 5:
        return config.IDLE_SLEEP_SECONDS
    t = now.time()
    if t < datetime.time(8, 45):
        target = datetime.datetime.combine(now.date(), datetime.time(8, 45))
    elif t < datetime.time(9, 0):
        target = datetime.datetime.combine(now.date(), datetime.time(9, 0))
    elif t < datetime.time(9, 25):
        target = datetime.datetime.combine(now.date(), datetime.time(9, 25))
    elif t < datetime.time(9, 30):
        target = datetime.datetime.combine(now.date(), datetime.time(9, 30))
    elif datetime.time(11, 30) < t < datetime.time(11, 31):
        target = datetime.datetime.combine(now.date(), datetime.time(11, 31))
    elif datetime.time(11, 31) <= t < datetime.time(13, 0):
        target = datetime.datetime.combine(now.date(), datetime.time(13, 0))
    elif t >= datetime.time(15, 0):
        d = now.date() + datetime.timedelta(days=1)
        while d.weekday() >= 5:
            d += datetime.timedelta(days=1)
        target = datetime.datetime.combine(d, datetime.time(8, 45))
    else:
        return 0
    return max(1.0, (target - now).total_seconds())


def collect_codes(state, tplan):
    """需要拉行情的代码: 持仓(可ETF映射) + 做T计划"""
    codes = set()
    for key in state["positions"]:
        codes.add(config.ETF_CODE_MAP.get(key, key))
    codes.update(tplan.keys())
    return {c for c in codes if len(c) == 6 and c.isdigit()}


def _mkt_today(now):
    """大盘大方向(每日一次, 进程内缓存): 做T策略/盘前计划/盘中统一读取
    数据不足返回 None(各调用方降级为无方向指导, 不编造)"""
    td = now.strftime("%Y-%m-%d")
    if _MKT["date"] != td:
        try:
            _MKT["j"] = mkt_judge.judge()
            print("[大盘大方向] " + (mkt_judge.brief(_MKT["j"]) if _MKT["j"]
                                   else "数据不足(无研判缓存), 今日不做方向约束"))
        except Exception as e:
            _MKT["j"] = None
            print("[大盘大方向] 研判失败(不阻断主流程):", e)
        _MKT["date"] = td
    return _MKT["j"]


def _regime_of_today(now):
    """大盘门控(每轮算一次全股共享): 上证行情+分时VWAP+日K多日形态; 失败按中性不拦截
    另附大盘大方向(common.mkt_judge, 每日一次缓存): regime["mkt"], 供策略/日志读取"""
    j = _mkt_today(now)
    try:
        iq = quotes.get_index_quote()
        ib = quotes.get_bars_1m(config.REGIME_INDEX_ALIAS)
        dk = quotes.fetch_kline_bars(config.REGIME_INDEX_ALIAS, 101, 30)  # 日K(klt=101, 缓存池)
        r = vote.regime_state(iq, vote.bars_of_day(ib, textparse.today_str(now)), dk)
    except Exception as e:
        print("[大盘门控] 获取失败, 本轮按中性处理:", e)
        r = {"state": "neutral", "phase": "range", "reason": "大盘数据缺失, 不拦截"}
    r["mkt"] = j
    r["mkt_dir"] = (j or {}).get("direction")
    r["mkt_guidance"] = (j or {}).get("guidance")
    return r


def run_cycle(state, now, dry=False):
    tplan = tstate.load_t_plan()
    # t_plan随时更新: 每轮触发前检测文件变化, 变了就重置当日T量缓存, 确保用最新T量/区间
    try:
        plan_mtime = os.path.getmtime(config.T_PLAN_CSV)
    except OSError:
        plan_mtime = None
    if plan_mtime != state.get("plan_mtime"):
        state["plan_mtime"] = plan_mtime
        state["today_lot"] = {}
        if not dry:
            print(f"[{now.strftime('%H:%M:%S')}] 检测到做T策略更新, T量缓存已重置")
    codes = collect_codes(state, tplan)
    quotes_raw = quotes.fetch_quotes(codes)
    fresh = {c: q for c, q in quotes_raw.items()
             if q.get("ts") and datetime.datetime.fromtimestamp(q["ts"]).date() == now.date()}
    if not fresh:
        print(f"[{now.strftime('%H:%M:%S')}] 今日休市或无最新行情, 跳过本轮")
        return
    prices = {c: q["price"] for c, q in fresh.items()}
    state["last_prices"].update(prices)
    if not state.get("baseline"):
        state["baseline"] = {"total_asset": round(account.total_asset(state, prices), 2),
                             "set_at": now.strftime("%Y-%m-%d %H:%M")}
        print(f"[基准] 期初总资产设定为 {account.fmt_amt(state['baseline']['total_asset'])}")
        tstate.save_state(state, dry)
    # 大盘门控(全股共享, 失败=neutral不拦截); 大盘大方向预估不再绑定量化开关(2026-12-09)
    regime = _regime_of_today(now)
    if regime and not dry:
        print(f"[大盘门控] {regime['reason']}")
    # 2026-12-25 盘中即时档位: 用当前价实时重算低吸/高抛/止损, 覆盖 t_plan 静态价位
    if getattr(config, "LV_LIVE_EN", True):
        _n_live = 0
        for code, plan in tplan.items():
            px = prices.get(code)
            if not px:
                continue
            try:
                if apply_live_levels(state, code, plan, px, now):
                    _n_live += 1
            except Exception as e:
                print(f"[实时档位] {code} 计算失败(沿用t_plan价位):", e)
        if _n_live:
            print(f"[{now.strftime('%H:%M:%S')}] 实时档位已更新 {_n_live} 只"
                  f"(锚=现价, t_plan价位不再作为交易入参)")
    # 逐股信号检查(告警+AI+模拟盘一体)
    for code, plan in tplan.items():
        q = fresh.get(code)
        if q:
            strategy.check_signal(state, code, plan, q, now, dry, regime)
    # 状态行
    status = " ".join(
        f"{state['positions'].get(c, {}).get('name', c)}{account.fmt_price(q['price'])}"
        + (f"(量比{q['vr']:.2f})" if q["vr"] is not None else "")
        for c, q in fresh.items() if c in tplan)
    n, gross, fee, net = account.today_t_summary(state)
    print(f"[{now.strftime('%H:%M:%S')}] {status} | "
          f"现金{account.fmt_amt(state['cash'])} "
          f"总资产{account.fmt_amt(account.total_asset(state, prices))} | "
          f"今日T:{n}笔 净{account.fmt_pnl(net)}")
    tstate.save_state(state, dry)


def main():
    # 历史回测: 用近期1分钟数据回放量化投票引擎(独立于实盘状态)
    if BACKTEST:
        from ttrade import replay as backtest

        def _val(flag, default):
            i = sys.argv.index(flag)
            return sys.argv[i + 1] if i + 1 < len(sys.argv) else default
        days = int(_val("--bt-days", "5")) if "--bt-days" in sys.argv else 5
        codes = (_val("--bt-codes", "").split(",")) \
            if "--bt-codes" in sys.argv else None
        backtest.run(days=days, codes=codes,
                     zone_only="--bt-zone-only" in sys.argv)
        return

    if RESET and os.path.exists(config.STATE_PATH):
        os.remove(config.STATE_PATH)
        print("已删除旧状态文件, 将重新初始化")
    state = tstate.load_state()
    if not state:
        state = tstate.init_state()
        tstate.save_state(state)

    # 看板"实时持仓·新增"待入账标记(2026-12-30): 启动即合并(盘后添加的, 下次启动生效)
    _msg = tstate.consume_pos_add(state)
    if _msg:
        print(_msg)

    # 手动同步真实卖出
    if MANUAL_SELL:
        i = sys.argv.index("--manual-sell")
        args = sys.argv[i + 1:i + 4]
        if len(args) < 3:
            print("用法: python ttrade/main.py --manual-sell <代码|名称> <价格> <股数>")
            return
        strategy.manual_sell(state, args[0], float(args[1]), int(args[2]))
        return

    if TEST_EOD:
        strategy.do_eod(state, datetime.datetime.now(), dry=True)
        adaptive.eod_scan_and_notify(state, tstate.load_t_plan(), dry=True)  # 跨层调用: 量化策略
        return

    if EOD_RUN:
        # 收盘日跑(stop.ps1于15:15触发): 收盘战报+dashboard_ttrade+双模信号,
        # 与监控进程是否存活无关; 幂等: eod_sent==今日则跳过(监控兜底已发过)
        now = datetime.datetime.now()
        td = textparse.today_str(now)
        if now.weekday() < 5 and now.time() < datetime.time(15, 0):
            print("15:00前不触发收盘日跑(防盘中误发), 预览请用 --test-eod")
            return
        if state.get("eod_sent") == td:
            print(f"{td} 收盘战报已发送, 跳过(幂等)")
            strategy.eod_dashboard_only(state, now)   # 战报幂等, 但看板/归档仍需日更
            return
        if strategy.do_eod(state, now):
            try:
                adaptive.eod_scan_and_notify(state, tstate.load_t_plan())
            except Exception as e:
                print("[双模策略信号] 扫描失败:", e)
        return

    plan0 = tstate.load_t_plan()
    print(f"监控+模拟盘一体化启动: 持仓{len(state['positions'])}只 "
          f"现金{account.fmt_amt(state['cash'])} 做T计划{len(plan0)}只")
    ai_mode = ("关闭" if not config.DEEPSEEK_ENABLED else
               ("非对称守门(仅拦高抛, 低吸观望放行)" if (config.DEEPSEEK_GATEKEEP
                                            and config.GATEKEEP_SELL_ONLY) else
                ("守门模式(AI观望则不成交)" if config.DEEPSEEK_GATEKEEP else "仅参考")))
    quant_mode = ("多策略投票共振"
                  + (" [观察模式:共振通过不成交]" if config.STRATEGY_DRY_RUN else "")
                  if config.QUANT_ENABLED else "关闭(旧逻辑)")
    strat_mode = ("v3策略(反T编排+网格回补+环境过滤+收盘兜底)" if config.STRAT_V3_EN
                  else "v1区间+量化投票+AI守门")
    if config.STRAT_V3_EN and getattr(config, "V3_ML_EN", False):
        strat_mode += " + SVM日频方向指导(交易日9:00重训, 涨禁反T/跌禁正T与回补)"
    print(f"刷新{config.REFRESH_SECONDS}秒 | 交易时段 工作日9:30-11:30/13:00-15:00 | "
          f"8:45新闻雷达隔夜汇总 | 9:00 SVM日频重训 | 11:31午盘重预测 | "
          f"15:15收盘战报 | 止损模式:{config.STOP_LOSS_MODE} | "
          f"做T股数=当日持仓1/3 | AI(DeepSeek): {ai_mode} | "
          f"量化引擎: {quant_mode}")
    print(f"做T策略: {strat_mode}")

    if DRY_RUN:
        print("── DRY RUN: 单轮干跑, 不下单/不写状态/不推送 ──")
        run_cycle(state, datetime.datetime.now(), dry=True)
        return

    last_snapshot = None
    last_plan_mtime = None
    last_auction_date = None
    last_lunch_date = None
    last_brief_date = None
    last_ml_date = None
    last_succ_date = None
    # 盘中档位重算(2026-12-25): 记录已重算的(日期,时点), 防止同一时点重复触发
    replan_done = set()

    def _replan_times():
        out = []
        for s in getattr(config, "T_REPLAN_TIMES", ()):
            try:
                hh, mm = str(s).split(":")
                out.append(datetime.time(int(hh), int(mm)))
            except Exception:
                pass
        return sorted(out)

    while True:
        now = datetime.datetime.now()
        try:
            tstate.rollover(state, now)
            # 看板新增持仓标记(2026-12-30): 每轮检查并入账, 成功即独立落盘
            _msg = tstate.consume_pos_add(state)
            if _msg:
                print(_msg)
            # 8:45 新闻雷达隔夜汇总(每日一次): 上一交易日收盘以来快讯 ->
            # LLM板块/持仓打分 -> 微信推送 + 存档(供9:00 SVM特征与9:26 t_plan参考)
            if (now.weekday() < 5 and last_brief_date != now.date()
                    and datetime.time(8, 40) <= now.time() < datetime.time(9, 10)):
                try:
                    from ttrade import news_radar
                    news_radar.morning_brief(now, state,
                                             tstate.load_t_plan(), DRY_RUN)
                    last_brief_date = now.date()
                except Exception as e:
                    print("[新闻雷达] 隔夜汇总失败(不影响主流程):", e)
            # 9:00 SVM日频重训(每日一次, 幂等): 3个月日线+隔夜新闻分 -> 今日方向
            # (窗口放宽到9:28: 监控进程若隔夜崩溃, 9:25计划任务重启后仍能补训)
            if (now.weekday() < 5 and last_ml_date != now.date()
                    and datetime.time(9, 0) <= now.time() < datetime.time(9, 28)):
                try:
                    from ttrade import ml_guide
                    ml_guide.train_day(state, tstate.load_t_plan(), now, DRY_RUN)
                    last_ml_date = now.date()
                except Exception as e:
                    print("[ML日预测] 训练失败(不影响主流程):", e)
            # 9:26 集合竞价自动更新 t_plan (每日仅触发一次)
            if (now.weekday() < 5 and last_auction_date != now.date()
                    and datetime.time(9, 25) <= now.time() <= datetime.time(9, 30)):
                try:
                    if getattr(config, "TPLAN_GEN_EN", False):
                        from ttrade import tplan_gen
                        tplan_gen.generate_daily_plan(now=now, dry=DRY_RUN)
                    else:                      # 回退: 仅竞价微调模式
                        from ttrade import auction as au
                        au.auto_update_tplan(now=now, dry=DRY_RUN)
                except Exception as e:
                    print("[t_plan生成] 失败(不影响主流程):", e)
                last_auction_date = now.date()
            # 盘中档位重算(2026-12-25): 竞价锚定后走势偏离 -> 10:30/13:30用当前实时价
            # 重新锚定档位; 只重算价位不改仓位/T量; 进程晚启动只补跑最近一个时点
            if now.weekday() < 5 and getattr(config, "TPLAN_GEN_EN", False):
                _due = [hm for hm in _replan_times()
                        if now.time() >= hm and (now.date(), hm) not in replan_done]
                if _due:
                    for _x in _due[:-1]:
                        replan_done.add((now.date(), _x))
                    replan_done.add((now.date(), _due[-1]))
                    try:
                        from ttrade import tplan_gen
                        tplan_gen.generate_daily_plan(now=now, dry=DRY_RUN,
                                                      intraday=True)
                        print(f"[tplan重算] {now.strftime('%H:%M:%S')} "
                              f"按当前价重锚档位完成")
                    except Exception as e:
                        print("[tplan重算] 失败(不影响主流程):", e)
            # 11:31 午盘重预测(每日一次, 2026-11-23): 上午形态 → 调整下午做T
            # 区间/T量并写回t_plan(下轮run_cycle自动重载); 窗口放宽到13:00前,
            # 进程若11:31未醒(午休重启等), 12:xx仍可补跑(上午bar切片仍可取)
            if (now.weekday() < 5 and last_lunch_date != now.date()
                    and datetime.time(11, 30) < now.time() < datetime.time(13, 0)
                    and getattr(config, "LUNCH_REPREDICT_EN", True)):
                try:
                    from ttrade import lunch
                    lunch.repredict(state, now, DRY_RUN)
                except Exception as e:
                    print("[午盘重预测] 失败(不影响主流程):", e)
                last_lunch_date = now.date()
            # 主线承接判定(公共策略, 每日14:45后一次; 判定龙头是否切换, 结果供两个子系统共用)
            if (now.weekday() < 5 and last_succ_date != now.date()
                    and datetime.time(14, 45) <= now.time() < datetime.time(15, 0)
                    and getattr(config, "SUCC_EN", True)):
                try:
                    import threading
                    from common import succession
                    # 判定要拉行情/查概念, 耗时可到分钟级: 放后台线程, 不阻塞做T监控主循环
                    threading.Thread(target=succession.daily, args=(now,),
                                     kwargs={"dry": DRY_RUN}, daemon=True).start()
                except Exception as e:
                    print("[主线承接] 判定失败(不影响主流程):", e)
                last_succ_date = now.date()
            # 收盘报告: 工作日15:15后触发一次(正常由stop.ps1日跑承担, 此处为监控兜底)
            if now.weekday() < 5 and now.time() >= datetime.time(15, 15) \
                    and state.get("eod_sent") != textparse.today_str(now):
                strategy.do_eod(state, now)
                # 收盘战报后追加: 跨层调用量化策略(v2.2双模次日信号), 失败不影响主流程
                try:
                    adaptive.eod_scan_and_notify(state, tstate.load_t_plan())
                except Exception as e:
                    print("[双模策略信号] 扫描失败:", e)
            if in_window(now):
                # t_plan外部更新检测 -> 推送新计划摘要
                try:
                    plan_mtime = os.path.getmtime(config.T_PLAN_CSV)
                except OSError:
                    plan_mtime = None
                if last_plan_mtime is None:
                    last_plan_mtime = plan_mtime
                elif plan_mtime != last_plan_mtime:
                    last_plan_mtime = plan_mtime
                    notify.send("🔄 做T策略已更新", strategy.format_t_plan(tstate.load_t_plan()))
                run_cycle(state, now)
                # 新闻雷达盘中轮询(2026-11-16): 行情轮询间隙每NEWS_POLL_SEC秒拉一次
                # 快讯, 重大级秒级微信告警(只观察不交易); 失败安全不影响行情主循环
                radar_codes = collect_codes(state, tstate.load_t_plan())
                t_end = time.time() + config.REFRESH_SECONDS
                while time.time() < t_end - 5:
                    time.sleep(min(config.NEWS_POLL_SEC, max(1, t_end - 5 - time.time())))
                    try:
                        from ttrade import news_radar
                        news_radar.poll(datetime.datetime.now(), radar_codes)
                    except Exception as e:
                        print("[新闻雷达] 盘中轮询失败(跳过本轮):", e)
                # 常规快照(默认关闭)
                if config.SNAPSHOT_MINUTES > 0 and (
                        last_snapshot is None or
                        (now - last_snapshot).total_seconds() >= config.SNAPSHOT_MINUTES * 60):
                    tplan = tstate.load_t_plan()
                    notify.send(f"📊 持仓快照 {now.strftime('%H:%M')} (🔴红涨🟢绿跌)",
                                strategy.format_snapshot(quotes.fetch_quotes(
                                    collect_codes(state, tplan))))
                    last_snapshot = now
                time.sleep(5)          # 雷达子循环已等待整轮REFRESH_SECONDS, 只留小间隙
            else:
                # 收盘报告未发出(失败重试中) -> 短睡等待重试; 否则精确睡到下一窗口
                if now.weekday() < 5 and now.time() >= datetime.time(15, 0) \
                        and state.get("eod_sent") != textparse.today_str(now):
                    wait = 300
                else:
                    wait = min(seconds_to_next_window(now), 1800)
                print(f"[{now.strftime('%H:%M:%S')}] 非交易时段, "
                      f"休眠{int(wait)}秒...")
                time.sleep(wait)
        except Exception as e:
            print("异常(将继续重试):", e)
            time.sleep(config.REFRESH_SECONDS)


if __name__ == "__main__":
    main()
