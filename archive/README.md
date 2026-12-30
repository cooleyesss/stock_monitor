# 旧策略归档（v2.5 / v3 / v4 / v5）

2026-12-25 起 quant 子系统统一升级为 **v6**，以下旧版本代码保留但**不再使用**。

## 版本沿革

| 版本 | 核心内容 | 状态 |
|---|---|---|
| v2.5 | 趋势站上/超跌双模买入 + MA10 趋势破位退出 | 已归档（仅 PICK_V6_EN=False 回退路径可达） |
| v3 | 机构路线：行业板成分股宇宙 + 趋势内回调门槛 + 四因子截面打分 + 吊灯止损 + MA20 门控 | 已归档 |
| v4 | v3 管线 + 量比因子（五因子） | 已归档 |
| v5 | v4 + 行业分位 brank（六因子）+ 信息层（价位/当日情况/入仓时机） | 已归档 |
| **v6** | **v5 全部内核 + 选股宇宙升级为细分概念（交叉股按近 5 日跟随强度唯一归属）** | **当前生效** |

## v6 相对 v5 的唯一实质变化

只有选股宇宙（`quant/strategies/universe.py::scan_concepts`）：

- v5：东财行业板 95 个 × 每板成交额前 15（约 665 只候选）
- v6：东财概念板块（剔除 30 类宽泛概念）× 每概念成交额前 15 → 交叉股按近 5 日相关性唯一归属（约 2250 只候选）

门槛、六因子打分、吊灯止损（2.0×ATR14）、阶梯止盈止损、五态门控、调仓规则、潜龙战法全部零改动。

回测对照（30 万本金，2026-01-05 ~ 2026-12-18，无未来函数）：

| 宇宙 | 累计收益 | MDD |
|---|---|---|
| 行业板（v5 口径） | -8.01% | -28.63% |
| 细分概念（v6 口径） | +47.66% | -24.85% |

## 常量重命名映射（v5 → v6）

| v5 | v6 |
|---|---|
| PICK_V3_EN / PICK_V3_MOM_* / PICK_V3_BIAS_MAX / PICK_V3_R5_MAX / PICK_V3_R20_MAX | PICK_V6_* |
| PICK_V3_W / PICK_V3_EXIT / PICK_V3_CHAND_K / PICK_V3_CHAND_N | PICK_V6_* |
| PICK_V3_GATE_MA / PICK_V3_GATE_REGIME5 / PICK_V3_TIMEOUT | PICK_V6_* |
| PICK_HOT_V3_SCORE | PICK_HOT_V6_SCORE |
| PICK_V5_EN | PICK_V6_INFO_EN |
| PICK_V5_SCORE_EN | PICK_V6_SCORE_EN |
| PICK_V5_W | PICK_V6_SCORE_W |
| PICK_V5_RES_N1 / RES_N2 / SUP_N / PULL_BIAS | PICK_V6_RES_N1 / RES_N2 / SUP_N / PULL_BIAS |
| PICK_V5_BRANK_MIN_MEMBERS | PICK_V6_BRANK_MIN_MEMBERS |

数值全部零改动，仅标识符改名。

## 回退方式（三种，按粒度从大到小）

1. **宇宙回退**：`config_quant.py` 里 `UNIV_MODE = "industry"` → 立即回到 v5 的行业板宇宙，其余参数不变
2. **内核回退**：`PICK_V6_EN = False` → 回到 v2.5 旧版内核（趋势/超跌双模 + MA10 退出）
3. **整仓回退**：用 git 回滚到 v6 升级前的 commit；`config_quant_v5_snapshot.py` 与 `report_v5_snapshot.py` 是本目录保存的 v5 时点源码快照，可直接对照

## 归档文件

- `config_quant_v5_snapshot.py`：v5 时点 `config_quant.py` 全文快照
- `report_v5_snapshot.py`：v5 时点 `quant/report.py` 全文快照

旧版本实现代码仍保留在原位置（插件内的 v2.5 分支、历史沿革注释），标注【已归档·v6不再使用】，未做物理搬迁，避免 import 链路断裂。
