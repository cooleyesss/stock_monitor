# -*- coding: utf-8 -*-
"""策略插件基类(公共决策核): quant与ttrade所有策略插件的统一接口
=========================================================================
一个策略插件 = 一个可单独调用的独立策略, 只做两件事:
  evaluate(ctx)  -> list[Action]   只判断: 读上下文, 给出动作意向, 绝不写账本
  execute(ctx, actions)            统一经account落账(两个子系统各自经自己的account模块)
ctx为单次判定周期的上下文: 行情/持仓/大盘诊断/日期/dry标志等输入对插件只读,
插件之间需要传递的中间量写ctx.shared(如急拉标记供反T开腿读取)。
子系统的编排器按固定顺序依次 run() 各插件; run_strategy.py 可单独运行任一插件(只打印Action不落账)。"""


class Action:
    """动作意向(纯数据): kind=动作种类(各子系统自定义, 如 SELL/BUY/ALERT/NOTE)
    side=BUY/SELL/None, qty股, price元, note=人话说明, extra=插件附加字段"""

    def __init__(self, kind, side=None, qty=None, price=None, note="", **extra):
        self.kind, self.side, self.qty = kind, side, qty
        self.price, self.note, self.extra = price, note, dict(extra)

    def to_dict(self):
        d = {"kind": self.kind, "side": self.side, "qty": self.qty,
             "price": self.price, "note": self.note}
        d.update(self.extra)
        return d

    def __repr__(self):
        px = f"@{self.price:.3f}" if isinstance(self.price, (int, float)) else ""
        q = f"{self.qty}股" if self.qty else ""
        return f"<{self.kind} {self.side or ''} {q}{px} {self.note}>".strip()


class Strategy:
    """插件基类; 子类至少给出name并实现evaluate"""
    name = ""            # 唯一名(注册表键, run_strategy.py用它调用)
    label = ""           # 中文名(清单展示用)
    order = 100          # 编排顺序(小的先问)
    needs = ()           # 前置插件名(仅供清单/校验展示, 顺序由编排器保证)

    def enabled(self, ctx):
        """是否参与本轮(读各自config开关); 默认参与"""
        return True

    def evaluate(self, ctx):
        """只判断不写账; 返回list[Action]"""
        return []

    def execute(self, ctx, actions):
        """按动作落账; 默认不落账(纯观察类插件/执行已并入其他插件)"""

    def run(self, ctx):
        """编排器入口: 开启则 评估->执行; 返回给出的动作列表"""
        if not self.enabled(ctx):
            return []
        acts = self.evaluate(ctx)
        if acts:
            self.execute(ctx, acts)
        return acts
