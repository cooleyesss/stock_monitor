# -*- coding: utf-8 -*-
"""个性化配置模板: 复制为 config_local.py 后按需填写(该文件不入库, 已在 .gitignore)
config_common.py 末尾会自动加载 config_local.py 覆盖默认值;
所有键均有中性默认(见 config_common.py "个性化配置"节), 缺失不影响程序运行:
  - PUSHPLUS_TOKEN 空 -> 微信推送静默失败打印
  - DEEPSEEK_API_KEY 空 -> 自动禁用 AI 守门(信号照常, 不调AI)
  - 其余按需覆盖
注意: 本文件内不要再 from config_common import *, 只写要覆盖的赋值"""

# ---- 微信推送 / AI守门凭证(必配才有推送与AI) ----
PUSHPLUS_TOKEN = ""             # PushPlus 官网获取的推送令牌

# 日报推送形态(2026-12-09 新增, 默认True=推完整文字版)
#   False -> 只推"日报已生成"摘要(日期/关键盈亏/看板文件名), 正文仍全量生成并归档
# QUANT_PUSH_TEXT = False       # 量化子系统日报
# TT_PUSH_TEXT = False          # 日内T子系统收盘日报
DEEPSEEK_API_KEY = ""           # DeepSeek 平台 API Key

# ---- 本机路径(按需覆盖) ----
# CACHE_DIR = r"D:\你的缓存目录"                    # 运行期缓存, 默认项目内 data/cache/bt_tmp
# T_PLAN_LEGACY_CSV = r"D:\t_plan.csv"             # 旧外部t_plan种子文件, 默认None(无种子)
# IFIND_SKILL_DIR = r"C:\...\skills\ifind-finance-data-x.y.z"   # 同花顺iFinD技能脚本目录(含scripts/call-node.js)
#                                                  # 默认None=ifind停用: 盘前预取跳过, 东财板块接口故障时不做兜底

# ---- 选股宇宙来源(默认见 config_quant.py "选股宇宙来源"节) ----
# UNIV_MODE = "concept"          # concept=细分概念成分股(东财概念,剔除宽泛概念,
#                                #   交叉股按近5日跟随强度唯一归属, 每概念成交额前N只)
#                                # industry=原v3行业板成分股(95板x每板前15), 一行切回
# CONCEPT_PER_BOARD = 15         # 每概念取成交额前N只
# CONCEPT_N_MAX = 400            # 概念板块列表最多取N个
# PICK_V6_TIMEOUT = 3000         # 扫描容错上限(秒), concept宇宙候选约2250只

# ---- 剔除名单(按你实际持仓品种配置) ----
# T_EXCLUDE_CODES = set()        # T模拟盘剔除: 不入持仓/不入估值/不做T
# QT_EXCLUDE_CODES = set()       # 量化账本剔除: 不入持仓/不入估值/不参与信号

# ---- 回测资金锚点(按你的账户口径配置) ----
# BT_CAPITAL = 1000000.0         # 回测期初资金
# BT_EXCLUDE_CODES = set()       # 量化池回测的抛弃标的

# ---- lab 盘前实验基准(仅 lab/tools/intraday_gap_test.py 使用) ----
# LAB_BASE_CASH = 0.0
# LAB_BASE_POS = {}              # {code: 股数}
# LAB_BASE_COST = {}             # {code: 成本价}

# ---- 主线脉络·题材口径(默认见 config_common.py "涨停题材标签"节) ----
# 行业口径按主营业务唯一归类, 会把同一条产业链切成多个行业; 题材口径用涨停原因标签补充命名。
# THEME_TAG_EN = True            # 总开关(False=只展示行业口径)
# THEME_TAG_TOPN = 3             # 卡片展示的题材标签个数
# THEME_TAG_DROP = (...)         # 噪声标签关键词(公司事件/财务/统计类), 按需增删
# THEME_TAG_FAMILY = {...}       # 产业链族 -> 关键词元组, 用于"跨行业聚集"统计
