# -*- coding: utf-8 -*-
"""扫描宇宙(逐字迁自quant/picker._select_v3前半, 2026-12-02): 全市场行业板 -> 成分股候选
取数降级链在 common/quotes.fetch_board_list / fetch_board_members 内:
东财行业板(按涨幅榜取95个, 每板成交额前15只) -> 失败/为空时ifind兜底(成交额前300按同花顺行业分组)
本插件只负责"扫哪些票", 不做任何过滤打分(那是pick插件的事)"""
import time

import config_quant as config
from common import quotes
from core.strategy import Action, Strategy
from quant import picker
from quant.strategies import REGISTRY

_no_permission = picker._no_permission

N_BOARDS, PER_BOARD = 95, 15        # 行业板个数 / 每板成分股数(与原_select_v3写死值一致)


def scan_boards(skip, deadline):
    """行业板 -> 去重成分股候选; skip=剔除计数dict(原地累加)
    返回 {"boards": 行业板list或None, "cands": 候选list, "note": 失败说明或None}"""
    boards = None
    for _retry in range(3):                     # 板块列表间歇性失败/空返回, 重试3次
        try:
            bs = quotes.fetch_board_list("industry", n=N_BOARDS)
            if bs:
                boards = bs
                break
            err = "行业板块列表为空"
        except Exception as e:
            err = str(e)
        if _retry == 2:
            return {"boards": None, "cands": [], "note": f"行业板块列表获取失败: {err}"}
        time.sleep(2)
    cands, seen = [], set()
    for b in boards:
        if time.time() > deadline:
            print("[选股] 行业板成分扫描超时, 提前结束")
            break
        try:
            members = quotes.fetch_board_members(b["bk"], n=PER_BOARD)
        except Exception as e:
            print(f"[选股] 成分股获取失败 {b['bk']} {b['name']}: {e}")
            continue
        for mb in members:
            if mb["code"] in seen:
                continue
            seen.add(mb["code"])
            if _no_permission(mb["code"]):
                skip[config.PICK_EXCLUDE_NAME] += 1
                continue
            cands.append({**mb, "board_bk": b["bk"], "board_name": b["name"],
                          "board_kind": "industry", "board_kind_cn": "行业",
                          "board_mom": 0.0})   # v3无板块动量概念(兼容展示字段)
    return {"boards": boards, "cands": cands, "note": None}


@REGISTRY.register
class Universe(Strategy):
    name, label, order = "universe", "扫描宇宙(行业板->成分股)", 15

    def evaluate(self, ctx):
        """只扫描不落账: 报告当前可得多少行业板/多少只候选"""
        u = scan_boards({config.PICK_EXCLUDE_NAME: 0},
                        time.time() + config.PICK_V3_TIMEOUT)
        if u["boards"] is None:
            return [Action("UNIVERSE", note=u["note"], ok=False)]
        bks = {}
        for c in u["cands"]:
            bks[c["board_bk"]] = bks.get(c["board_bk"], 0) + 1
        return [Action("UNIVERSE", ok=True,
                       note=f"{len(u['boards'])}个行业板, 去重候选{len(u['cands'])}只; "
                            f"来源: {sorted(bks)[0].split(':')[0] if bks else '-'}")]

    def execute(self, ctx, actions):
        pass        # 扫描结果由pick插件在建仓/入池时实时获取
