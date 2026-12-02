# -*- coding: utf-8 -*-
"""市场环境五态引擎 —— 兼容转发壳
核心已迁入公共层 common/market.py(2026-12-02重构: 大盘诊断统一为公共策略),
本壳仅保留旧名字供 bt_quant_v3.py / lab/regime5.py 过渡期引用, 不含任何逻辑。
新代码请直接 from common import market。"""
from common import market  # noqa: E402

OS_R5_TH = market.OS_R5_TH
OS_BIAS20_TH = market.OS_BIAS20_TH
REC_UP_DAYS = market.REC_UP_DAYS
STAB_TIMEOUT = market.STAB_TIMEOUT
REC_TIMEOUT = market.REC_TIMEOUT
REBREAK_TH = market.REBREAK_TH
SCALP_TRIAL_ALLOC = market.SCALP_TRIAL_ALLOC
_CN = market.R5_CN
_sma = market._sma
regime_at = market.regime_at
regime_series = market.regime_series
gate_ok_of = market.regime5_ok
scalp_ok_of = market.regime5_scalp_ok
gate = market.regime5_gate

if __name__ == "__main__":
    import subprocess
    import sys
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.exit(subprocess.call([sys.executable,
                              os.path.join(root, "common", "market.py")]))
