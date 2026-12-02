# -*- coding: utf-8 -*-
"""
市场环境五态引擎(实验壳, 已转正)
====================================
核心状态机已转正至 quant/regime5.py(2026-11-24, 生产引用+回测单一事实源);
本文件保留为薄壳转发, 兼容 bt_quant_v3.py 的 `from lab import regime5`
与 `python lab/regime5.py` 日常查看当前环境态的习惯入口。
开发迭代仍在quant/regime5.py进行, 本壳不再维护独立逻辑。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant.regime5 import (          # noqa: F401,E402 (转发导出)
    OS_R5_TH, OS_BIAS20_TH, REC_UP_DAYS, STAB_TIMEOUT, REC_TIMEOUT,
    REBREAK_TH, SCALP_TRIAL_ALLOC, _CN, _sma,
    regime_at, regime_series, gate_ok_of, scalp_ok_of, gate,
)

if __name__ == "__main__":
    # 日常入口: python lab/regime5.py 查看当前环境态分段
    import subprocess
    import sys
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.exit(subprocess.call([sys.executable,
                              os.path.join(root, "quant", "regime5.py")]))
