# -*- coding: utf-8 -*-
"""公共配置(公共系统): 路径/数据目录/行情源/推送/AI/费率/颜色 + 跨系统共用常量

本模块只 import os, 不依赖任何本地模块(无循环依赖)。
T 子系统配置 = config_ttrade.py (from config_common import * + T 专属常量)
量化子系统配置 = config_quant.py (from config_common import * + 量化专属常量)
调用侧统一写 `import config_common as config` / `import config_ttrade as config` /
`import config_quant as config`, 引用写法(config.XXX)与拆分前完全一致。
"""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ---------------- 文件路径 ----------------
# 根目录只放公共文件(代码/启停脚本/监控日志/真实持仓快照); 各系统的数据各自入库
DATA_DIR = os.path.join(BASE_DIR, "data")
TT_DATA_DIR = os.path.join(DATA_DIR, "ttrade")   # 每日做T模拟盘数据目录
QT_DATA_DIR = os.path.join(DATA_DIR, "quant")    # 量化独立账户数据目录
REPORT_DIR = os.path.join(BASE_DIR, "report")    # 看板HTML统一目录(dashboard_*.html)
DASH_SINCE = "2026-10-08"   # 看板默认展示窗口起点(用户约定: 不做特殊说明就从10.8起, 不追溯太久)
for _d in (TT_DATA_DIR, QT_DATA_DIR, REPORT_DIR):
    os.makedirs(_d, exist_ok=True)

CSV_PATH = os.path.join(BASE_DIR, "mystock_test.csv")   # 唯一母表(用户按截图维护, 系统只读)
TT_HOLDINGS_CSV = os.path.join(TT_DATA_DIR, "holdings.csv")   # T 子系统持仓(由母表一键分发)
QT_HOLDINGS_CSV = os.path.join(QT_DATA_DIR, "holdings.csv")   # 量化子系统持仓(由母表一键分发)
T_PLAN_CSV = os.path.join(TT_DATA_DIR, "t_plan.csv")   # 做T计划(每轮重读, 9:25 tplan_gen自动生成, 手工修改当日即时生效)
T_PLAN_LEGACY_CSV = None    # 旧外部计划文件路径(仅首次种子导入票池用); None=无种子,
                            # 个性化路径在 config_local.py 配置
STATE_PATH = os.path.join(TT_DATA_DIR, "sim_state.json")   # 做T模拟盘状态
TRADES_CSV = os.path.join(TT_DATA_DIR, "sim_trades.csv")   # 做T成交流水(CSV表格)
TRADES_LOG = os.path.join(TT_DATA_DIR, "trades.log")       # 做T成交日志(含每日收盘T盈亏记录)
LOG_OUT = os.path.join(BASE_DIR, "monitor.log")            # 监控进程日志(公共)
LOG_ERR = os.path.join(BASE_DIR, "monitor_err.log")
CACHE_DIR = os.path.join(BASE_DIR, "data", "cache", "bt_tmp")
# 运行期缓存(板块指数日K/1分钟K等), 可随时删除重建; 个性化路径在 config_local.py 配置

# ---------------- 跨系统共用常量 ----------------
LOT_MIN = 100               # A股最小交易单位
ETF_CODE_MAP = {"ZZ1000": "159633"}   # 持仓文件里代码为"--"的品种对应的真实ETF代码
                                      # (ZZ1000 = 易方达中证1000ETF)
REGIME_INDEX_ALIAS = "999999" # 项目内上证指数别名(裸000001撞平安银行, 绝不能进个股集合)

# ---------------- 个性化配置(持仓/账户相关的中性默认, 用户在 config_local.py 覆盖) ----------------
# 仓库不带任何个人持仓/资金/凭证; 参照 config_local_template.py 建 config_local.py
T_EXCLUDE_CODES = set()     # T模拟盘剔除名单(不入持仓/不入估值/不做T)
QT_EXCLUDE_CODES = set()    # 量化账本剔除名单(不入持仓/不入估值/不参与信号)
BT_CAPITAL = 1000000.0      # 回测期初资金锚点(跨日对比需稳定基准, 按个人账户口径配置)
BT_EXCLUDE_CODES = set()    # 量化池回测的抛弃标的名单
LAB_BASE_CASH = 0.0         # lab 盘前实验基准现金
LAB_BASE_POS = {}           # lab 盘前实验基准持股 {code: 股数}
LAB_BASE_COST = {}          # lab 盘前实验基准成本 {code: 成本价}
IFIND_SKILL_DIR = None      # 同花顺iFinD技能脚本目录(common/ifind.py外呼用; None=ifind停用, 各兜底自动跳过)
IFIND_TIMEOUT = 90          # ifind单次请求超时秒
IFIND_MIN_INTERVAL = 1.5    # ifind相邻请求最小间隔秒(免费版限流严格, 实测连续请求即429)
IFIND_UNIVERSE_TOPN = 300   # ifind兜底扫描宇宙: A股成交额排名前N(ifind单次最多返回100名, 按100分页)
IFIND_UNIVERSE_PER_BK = 15  # ifind兜底扫描宇宙: 每个同花顺一级行业取成交额前N只

# ---------------- 大盘诊断(公共策略, common/market.py) ----------------
REGIME_BAD_PCT = -1.5       # 指数≤-1.5% -> ttrade低吸一票否决(高抛/止损不受限)
REGIME_BAD_VWAP_PCT = -0.8  # 或(≤-0.8%且跌破指数分时均线VWAP)
REGIME_GOOD_PCT = 0.8       # ≥+0.8%且站上分时均线 -> ttrade买方向阈值降REGIME_BONUS

# ---------------- 市场主线判定(公共策略, common/theme.py; 2026-12-03) ----------------
# 思路: 行业板块+概念板块的日序列由成分股日K自建(成交额合计 + 等权涨幅指数),
#       按 5/20/60日涨幅排名 + 成交额占比变化 四维打分, 每日排名; 连续数日居前才认定为主线。
#       持续性按"大方向"(THEME_GROUPS)统计: 同一方向下的细分板块会轮动, 但大方向持续居前。
# 注意: 以下阈值为首版经验值, 无回测依据, 仅用"2026年6-7月科技 / 2026年11-12月华为昇腾"两例校准。
THEME_EN = True              # 总开关: 收盘后计算主线并落盘(data/common/theme.json), 日报展示
THEME_PICK_EN = False        # 主线确认后, 量化选股在过门槛候选中优先主线内标的(极端沉底规则不变;
                             # 置False或主线未确认时选股与接入前完全一致)
                             # 2026-12-07 暂关: 成分股按概念名匹配过宽(623只里含茅台/伊利/多家银行/ST),
                             # 且同日多次计算得三套不同前三(成交额口径不统一) -> 关到 P0 修好再开
THEME_W = {"m5": 0.15, "m20": 0.35, "m60": 0.25, "amt": 0.25}   # 综合分权重(各项为截面分位0~1)
THEME_TOP_N = 3              # 每日综合分前N名记为"当日居前"
THEME_CONFIRM_DAYS = 5       # 持续性确认窗口(交易日)
THEME_CONFIRM_HITS = 3       # 窗口内至少居前N次(且当日必须居前)才认定为主线
THEME_MIN_SHARE = 0.01       # 成交额占比下限(板块近20日成交额/跟踪股票池总成交额): 剔除小题材
THEME_MIN_R20 = 0.08         # 板块20日涨幅下限(等权指数): 主线必须是有强度的上涨方向(弱市微涨不算)
THEME_IFIND_CONCEPT_N = 200  # 跟踪的概念板数上限(成交额榜个股所属概念按个股成交额汇总取前N, 且成员>=5只)
THEME_STALE_DAYS = 5         # 判定文件超过N个自然日未刷新 -> 视为未确认(选股回到原行为)
THEME_TIMEOUT = 420          # 单次判定耗时上限(秒), 超时用已取到的部分板块出结果
# 大方向归类(展示用"主线属于哪条大主线"): 板块名含任一关键词即归入
THEME_GROUPS = {
    "科技": ("电子", "半导体", "芯片", "封装", "通信", "光纤", "计算机", "软件", "算力", "东数西算",
           "光模块", "光学", "CPO", "存储", "PCB", "LED", "显示", "面板", "消费电子", "华为", "昇腾",
           "鲲鹏", "鸿蒙", "欧拉", "海思", "人工智能", "AI", "机器人", "数据中心", "服务器", "液冷",
           "云计算", "信创", "国产", "操作系统", "物联网", "5G", "6G", "量子", "传媒", "游戏", "光刻",
           "无人驾驶", "智能驾驶", "数据", "数字", "虚拟现实", "智慧城市", "工业互联网", "网络安全",
           "信息安全", "区块链", "百度", "阿里", "腾讯", "字节", "互联网", "智能"),
    "大消费": ("食品", "饮料", "白酒", "家电", "纺织", "服装", "商贸", "旅游", "酒店", "餐饮",
             "养殖", "农牧", "美容", "电商", "零售", "免税", "家居"),
    "医药": ("医药", "医疗", "生物", "制药", "中药", "创新药", "CRO", "器械"),
    "新能源": ("电池", "光伏", "风电", "储能", "新能源", "锂电", "氢能", "电网", "充电"),
    "周期资源": ("有色", "黄金", "煤炭", "钢铁", "化工", "石油", "矿业", "稀土", "建材", "航运"),
    "金融地产": ("银行", "证券", "保险", "多元金融", "地产", "房地产"),
    "军工": ("军工", "航天", "航空", "兵器", "船舶", "国防"),
    "高端制造": ("机械", "设备", "工程", "汽车", "电力设备", "自动化", "机床"),
}

# ---------------- 涨停题材标签(公共层 common/theme_tag.py; 2026-12-24) ----------------
# 行业口径(东财hybk)按主营业务唯一归类, 会把同一条产业链切成多个行业(如机器人被拆成
# 通用设备/汽车零部), 导致"最强行业"看不出真实主线 -> 补一套题材口径并列展示:
# 取同花顺涨停池的"涨停原因"标签按家数聚合。仅做展示命名, 不参与选股与自动决策(信息层)。
THEME_TAG_EN = True              # 总开关: False 时主线脉络只展示行业口径
THEME_TAG_TOPN = 3               # 卡片展示的题材标签个数
THEME_TAG_MIN_N = 2              # 标签最少涨停家数(1家多为个股自身事件, 不算题材)
THEME_TAG_TTL = 120              # 盘中题材明细回源最小间隔(秒), 期内读本地数据仓
THEME_TAG_BOARD_EN = True        # 补关联概念板块涨幅(东财板块目录+批量报价; 取不到只显示家数)
# 族内核心股观察名单(弹窗"未上板核心"用): 族名 -> {6位代码: 细分归属}
THEME_TAG_CORE = {
    "机器人": {
        "300124": "伺服系统/变频器", "688017": "谐波减速器", "002050": "热管理/机电执行器",
        "601689": "执行器/底盘", "603728": "步进电机/空心杯", "002896": "精密减速器",
        "300100": "丝杠/关节总成", "300718": "关节轴承/自润滑", "003021": "微型驱动/灵巧手",
        "601100": "电动缸/丝杠", "603667": "丝杠/轴承", "300580": "丝杠/精密件",
        "300953": "丝杠/电机铁芯",
    },
}
# 细分赛道分组(弹窗折叠区): (组名, 关键词) 按序匹配, 命中即归该组, 全不命中归"其他"
THEME_TAG_SEGMENT = [
    ("减速器/传动", ["减速器", "减速机", "传动", "齿轮"]),
    ("丝杠", ["丝杠", "丝杆"]),
    ("传感器/灵巧手", ["传感器", "电子皮肤", "灵巧手", "编码器"]),
    ("关节模组/结构件", ["关节模组", "结构件", "外覆盖件", "轴承", "壳体", "铸件", "粉末冶金"]),
    ("伺服/驱动/热管理", ["伺服", "线性驱动", "热管理", "电机"]),
]
THEME_TAG_OFFBOARD_TOP = 6        # 未上板核心展示只数
THEME_TAG_SEG_TOP = 6             # 细分赛道每组展示只数
# 噪声标签(公司事件/财务/统计类, 非产业题材): 标签命中任一关键词即剔除
THEME_TAG_DROP = (
    "季报", "中报", "年报", "业绩", "净利润", "预增", "预亏", "扭亏", "营收",
    "回购", "增持", "减持", "股权", "重组", "并购", "收购", "定增", "转债", "质押",
    "解禁", "分红", "送转", "举牌", "参股", "更名", "撤销", "风险警示", "退市", "摘帽", "ST",
    "新股", "次新", "上市", "核准", "注册", "中标", "订单", "合同", "签约", "协议",
    "涨价", "扩产", "投产", "产能", "出海", "海外", "出口", "国资", "央企", "国企", "混改",
    "字辈", "涨停", "连板", "首板", "超跌", "破净", "人气", "市值管理", "调入", "样本",
)
# 产业链族(展示"跨行业聚集"): 涨停原因标签含任一关键词即归入该族, 可跨多个行业统计
THEME_TAG_FAMILY = {
    "机器人": ("机器人", "减速器", "丝杠", "丝杆", "关节模组", "灵巧手", "伺服", "谐波",
             "RV减速", "电子皮肤", "具身智能", "宇树"),
    "算力/AI": ("算力", "液冷", "光模块", "CPO", "服务器", "人工智能", "AI", "数据中心",
              "铜连接", "交换机", "光通信", "存储"),
    "半导体": ("半导体", "芯片", "光刻", "封装", "晶圆", "EDA", "碳化硅", "第三代半导体", "IGBT"),
    "固态电池": ("固态电池", "电解质", "锂电", "电解液", "电池"),
    "低空经济": ("低空经济", "eVTOL", "无人机", "飞行汽车"),
    "军工": ("军工", "航天", "航空", "导弹", "卫星", "海洋工程", "国防"),
}
# 细分赛道分组按产业链族分别配置(2026-12-29): 弹窗"细分赛道分布"只使用当日最强族对应的词表,
# 未配置的族不显示该区块, 避免拿机器人词表给算力股硬分出"其他"大杂烩。
# 组顺序即匹配优先级, 一只票只归第一个命中组, 全不命中归"其他"。
THEME_TAG_SEGMENT_BY_FAMILY = {
    "机器人": THEME_TAG_SEGMENT,
    "算力/AI": [
        ("网络安全/数据安全", ["网络安全", "数据安全", "信息安全", "AI安全", "安全网关",
                          "密码", "信创", "安防"]),
        ("算力硬件/芯片", ["CPO", "光模块", "硅光", "光通信", "交换机", "液冷", "服务器",
                       "数据中心", "算力", "CPU", "GPU", "芯片", "封装基板", "封测",
                       "存储", "铜连接", "超节点"]),
        ("AI应用/软件", ["AI应用", "人工智能", "大模型", "智能体", "AIGC", "AI软件",
                     "AI运维", "AI视频", "数据要素", "知识服务", "AI哨兵", "AI专网"]),
    ],
}

# ---------------- 主线承接判定(公共策略, common/succession.py; 2026-12-07) ----------------
# 回答"旧龙是否衰竭、谁在领涨承接、新龙头和中军是谁": 每个交易日14:45调用一次(quant与ttrade共用)。
# 不扫描全市场个股: 只用东财涨停池/炸板池/跌停池(自带行业) + 行业板块当日涨跌幅。
#   旧龙 = 市场连板最高的涨停股; 衰竭 = 断板且走弱(龙头), 且其行业无涨停/下跌/净涨停<=0(板块);
#   衰竭当日或次日找领涨板块(行业涨幅靠前、涨停家数与净涨停达标), 龙头=板块内连板最高,
#   中军=板块内成交额最大的其他涨停股; 两者进承接池跟踪 SUCC_TRACK_DAYS 个交易日。
# 注意: 以下为经验初值。回测(lab/tools/succession_bt.py, 2025-12~2026-12, 行业归属用新浪行业近似):
#   一年约70次切换; 新龙头入池日收盘买入 次日+3.9%/胜65%, 3日-1.1%, 5日-0.6%; 中军 次日+2.1%/胜63%, 5日-0.0%。
#   即只有次日有优势, 持有5日不占优(全部涨停股基线: 次日+1.8%, 5日-0.5%)。
SUCC_EN = True                # 总开关
SUCC_TIME = "14:45"           # 每日判定时点(尾盘, 当日涨停已基本定型)
SUCC_LEADER_MIN_LB = 3        # 旧龙: 连板高度达到此值才算"龙头", 否则只跟踪不出切换信号
SUCC_OLD_WEAK_PCT = -0.02     # 龙头衰竭: 断板日跌幅达到此值(或炸板/跌停); 断板但仍上涨的不算衰竭
SUCC_SEC_WEAK_PCT = -0.005    # 板块衰竭: 旧龙所在行业当日涨幅<=此值(或该行业当日无涨停/净涨停<=0)
SUCC_WAIT_DAYS = 1            # 旧龙衰竭当日没找到领涨板块时, 再看N个交易日
SUCC_LEAD_PCT = 0.01          # 领涨板块: 行业当日涨幅下限
SUCC_LEAD_MIN_ZT = 3          # 板块强: 行业当日涨停家数下限
SUCC_LEAD_N = 3               # 展示的领涨板块数
SUCC_MID_MIN_AMT = 5e8        # 中军: 成交额下限(元)
SUCC_TRACK_DAYS = 5           # 入池后持续监测的交易日数
SUCC_MAX_ZB = 3               # 实盘: 涨停股当日炸板次数上限(超过不算涨停)
SUCC_STALE_DAYS = 5           # 判定文件超过N个自然日未更新 -> 旧龙作废, 重新建立

# ---------------- 交易费用 ----------------
FEE_COMMISSION = 0.00025      # 佣金 万2.5
FEE_COMMISSION_MIN = 5.0      # 佣金最低5元
FEE_TRANSFER = 0.00001        # 过户费 十万分之一(双向, 仅股票)
FEE_STAMP_SELL = 0.0005       # 印花税 万5(仅卖出, 仅股票; ETF全免只收佣金)

# ---------------- 国金QMT(迅投)接入 ----------------
# 只读接入: 行情(xtdata) + 持仓/资金/成交(xttrader), 不下单。
# 需要: ①QMT客户端常驻登录并开启"极简模式/xtquant服务" ②下面填资金账号
QMT_ENABLED = os.environ.get("QMT_ENABLED", "1") == "1"
QMT_CLIENT_DIR = os.environ.get("QMT_CLIENT_DIR", r"D:\国金QMT交易端模拟")
QMT_USERDATA_DIR = os.environ.get(
    "QMT_USERDATA_DIR", os.path.join(QMT_CLIENT_DIR, "userdata_mini"))
QMT_ACCOUNT_ID = os.environ.get("QMT_ACCOUNT_ID", "")  # 资金账号; 留空=只做行情不查账户
QMT_SESSION_ID = int(os.environ.get("QMT_SESSION_ID", "20261215"))
QMT_QUOTE_PRIORITY = True     # 实时行情QMT优先(未连接/失败自动降级东财->新浪)
QMT_STATUS_TTL = 10.0         # QMT连接状态判断缓存秒数(避免行情热路径反复探测)
QUOTE_MAX_AGE_SEC = 120       # 行情时效上限(秒): 旧快照兜底/执行端仅接受距今<=该值的有效行情

# ---------------- 微信推送(PushPlus) ----------------
PUSHPLUS_TOKEN = ""         # PushPlus 推送令牌(个性化, 在 config_local.py 配置; 留空=不推送)

# ---------------- DeepSeek AI守门 ----------------
DEEPSEEK_ENABLED = True
DEEPSEEK_GATEKEEP = True     # True=AI建议观望则不成交 / False=AI意见仅附在推送里
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_API_KEY = ""        # DeepSeek API Key(个性化, 在 config_local.py 配置; 留空=自动禁用AI)
DEEPSEEK_MODEL = "deepseek-chat"
DEEPSEEK_TIMEOUT = 30        # 超时/失败按原策略执行(不因AI故障漏单); 止损不走AI(纪律优先)

# ---------------- 技术指标(15分钟K线, 做T参考) ----------------
KLINE_KLT = 15               # K线周期(分钟)
KLINE_LMT = 120              # 拉取K线根数(15分钟线约7.5交易日, 保证MACD/RSI稳定)
IND_CACHE_SEC = 300          # 指标缓存秒数
RSI_PERIOD = 14              # RSI标准周期
RSI_FAST = 6                 # RSI短线周期(做T更敏感)
RSI_OVERBOUGHT = 70          # RSI超买阈值(高抛参考)
RSI_OVERSOLD = 30            # RSI超卖阈值(低吸参考)

# ---------------- 1分钟K线数据层 ----------------
K1_KLT = 1                    # 1分钟K线(决策数据源: VWAP/布林/RSI6/动量)
K1_LMT = 1200                 # 拉取根数(约5交易日)
K1_CACHE_SEC = 120            # 缓存秒(5分钟对动量票延迟过大: 冲高回落3-5分钟内完成)

# ---------------- K线磁盘缓存(公共行情层) ----------------
PICK_CACHE_SEC = 21600      # 共享日K磁盘缓存有效期(秒, 6小时)
# 日K长期缓存池(2026-10-21): 个股/指数/板块日K统一落盘, 二次调用只拉缺失区间(增量)
# 每次请求都先查缓存, 命中直接返回; 未命中/过期才请求东财(失败回退腾讯), 显著降低接口调用量
KLINE_CACHE_EN = True       # 总开关(仅作用于日K klt=101; 分钟K仍走实时拉取, 避免做T信号延迟)
KLINE_CACHE_DAYS = 280      # 保留天数(自然日, 约190个交易日: 覆盖MA60+40日动量+预热
                            # +v3多因子m120跳段动量需131根日K, 2026-11-04由180天扩容)
KLINE_CACHE_BARS = 200      # 空缓存首次拉取根数(足够填满280天窗口)
KLINE_CACHE_TTL = 1800      # 盘中新鲜期(秒): 期内复用不请求; 收盘后拿到当日完整K线即锁定至次日
KLINE_CACHE_DIR = os.path.join(BASE_DIR, "data", "cache", "kline180")
# 缓存池目录(每标的独立文件, 便于增量读写)
# 2026-11-05修复: 原先挂在 CACHE_DIR(_bt_tmp 临时目录)下, 临时目录清理后缓存丢失,
# 导致每次 EOD 全量重拉日K(腾讯源限速下单次日跑可达30分钟+); 现落到 data\cache 持久化

# ---------------- 颜色(A股惯例: 红涨绿跌) ----------------
# 2026-11-23 日报视觉V2: 纯红/纯绿柔化为现代色板, 灰改中灰(白底H5页可读)
C_RED = "#e8463a"
C_GREEN = "#1dc981"
C_ORANGE = "#ff8c00"
C_GRAY = "#8a8f99"   # 中灰: 平盘/备注(pushplus H5页为白底, 浅灰看不清)

# ---------------- 日报视觉V2(2026-11-23) ----------------
# True: pushplus推送用新版分节条/财报式表格/KPI资产卡(样式块注入每段)
# False: 一键回滚旧版(蓝左条标题+全边框深表头表格)
PUSH_STYLE_V2 = True

# 日报是否推送完整文字版(2026-12-09 用户要求: 默认仍推完整版, 个性化在 config_local 关掉)
# False = 只推一条"日报已生成"摘要(日期/关键盈亏/看板文件名), 正文仍全量生成并归档看板
QUANT_PUSH_TEXT = True      # 量化子系统日报
TT_PUSH_TEXT = True         # 日内T子系统收盘日报

# ---------------- 东财行情多节点 ----------------
QUOTE_HOSTS = [
    "https://push2.eastmoney.com",
    "https://33.push2.eastmoney.com",
    "http://push2.eastmoney.com",
]
KLINE_HOSTS = [
    "https://push2his.eastmoney.com",
    "https://33.push2his.eastmoney.com",
    "http://push2his.eastmoney.com",
]
KLINE_MIN_INTERVAL = 0.2    # 相邻K线请求最小间隔(秒): 防被东财限流(实测无间隔连发会拒连)
KLINE_RETRY = 4             # 同一节点重试次数(实测push2his节点会在"拒连/放行"间翻转, 单次必失败)
KLINE_RETRY_SLEEP = 1.5     # 重试间隔(秒)
# 腾讯K线回退源(东财push2his间歇拒连时启用; 实测稳定可用, 日K为前复权qfq与东财fqt=1口径一致)
# 注: web.ifzq.gtimg.cn 已被腾讯WAF拦截(501), 改用同接口的 ifzq.gtimg.cn 主机
TX_KLINE_HOST = "https://ifzq.gtimg.cn"   # 日K: /appstock/app/fqkline/get
TX_KLINE_HOSTS = [                        # 日K多节点轮询(2026-11-04: 主站被WAF 501时
    TX_KLINE_HOST,                        # 依次降级; 两个备用节点实测与主站同构)
    "https://proxy.finance.qq.com/ifzqgtimg",
    "https://web.ifzq.gtimg.cn",
]
TX_MKLINE_HOST = "https://ifzq.gtimg.cn"      # 分钟K: /appstock/app/kline/mkline
# 新浪财经第三级兜底(2026-11-19: 东财+腾讯同时故障时启用)
# K线: json_v2端点(日K不复权/量为股÷100转手, 分钟K自带额); 实时: hq.sinajs.cn批量(必须带Referer头)
SINA_KLINE_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
SINA_HQ_HOST = "https://hq.sinajs.cn"         # 实时: /list=sh600036,sz000001(GBK编码)
SINA_HQ_BATCH = 60                            # 实时批量每请求标的数上限(防URL过长)
# baostock 第四级兜底(2026-12-08): 收盘后日K/5/15/30/60分钟K完整, 指数覆盖全, 无盘中形成bar
# 日线默认不复权(baostock adjustflag=3 即qfq前复权与东财fqt=1口径一致)
# 代码映射: 东财 code -> "sh.xxxxxx"/"sz.xxxxxx"/"bj.xxxxxx"; 指数 999999 -> sh.000001, 90.BKxxxx baostock无对应
BAOSTOCK_ADJUST = "3"                          # 3=前复权(qfq)与东财fqt=1/腾讯fqkline口径对齐; 1后复权 2不复权
EM_FAIL_BREAK = 3           # 东财K线连续失败N次 -> 本进程内熔断, 直接走腾讯(避免每次白等6秒)
EM_DOWN_SEC = 900           # 熔断静默秒数(到期后再探一次东财; 探测只给1轮, 失败立即续熔断)
TX_FAIL_BREAK = 1           # 腾讯K线全节点失败N次 -> 本进程内熔断(全节点501属WAF封禁, 重试无意义)
TX_DOWN_SEC = 900           # 腾讯熔断静默秒数(期间直接走新浪; 到期后再探一次, 失败立即续熔断)
SINA_FAIL_BREAK = 1         # 新浪K线全节点失败N次 -> 熔断(TLS/代理故障时重试同价失败)
SINA_DOWN_SEC = 900         # 新浪熔断秒数(期间直接走baostock)
BS_FAIL_BREAK = 1           # baostock登录/取数失败N次 -> 熔断
BS_DOWN_SEC = 60            # baostock熔断秒数(官方服务偶尔维护, 静默1分钟再探)
GLOBAL_FAIL_WINDOW_SEC = 180  # 所有K线源连续失败累计超过此秒数且期间无任何成功, 直接报错终止
# 板块/全市场列表(clist)节点: 实测仅 http 协议可用(https 被拒 RemoteDisconnected)
CLIST_HOSTS = [
    "http://push2.eastmoney.com",
    "http://33.push2.eastmoney.com",
]

# ---------------- 个性化配置加载(不入库, 用户自行建 config_local.py) ----------------
# 覆盖任意上方配置: token/key/机器路径/剔除名单/回测资金/lab基准等, 参照 config_local_template.py
# 注意: config_local.py 内不要再 from config_common import *, 只写要覆盖的赋值
try:
    from config_local import *          # noqa: F401,F403
    _HAS_LOCAL = True
except ImportError:
    _HAS_LOCAL = False
if not DEEPSEEK_API_KEY:
    DEEPSEEK_ENABLED = False    # 无Key自动禁用AI守门(调用侧按开关跳过, 空Key请求只会失败)
