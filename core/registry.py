# -*- coding: utf-8 -*-
"""策略注册表(公共决策核): 每个子系统一个Registry实例, 插件模块用@register装饰即完成登记
用法:
    REGISTRY = Registry("ttrade")
    @REGISTRY.register
    class SpikeSell(Strategy): ...
    REGISTRY.all() -> 按注册顺序的插件实例列表; REGISTRY.get("spike_sell") -> 单个实例"""


class Registry:
    def __init__(self, subsystem):
        self.subsystem = subsystem
        self._items = {}

    def register(self, cls):
        """类装饰器: 实例化并按name登记(重名视为覆盖, 便于实验替换)"""
        inst = cls()
        if not inst.name:
            inst.name = cls.__name__.lower()
        self._items[inst.name] = inst
        return cls

    def get(self, name):
        if name not in self._items:
            raise KeyError(f"{self.subsystem}无此策略: {name} "
                           f"(可用: {', '.join(self._items)})")
        return self._items[name]

    def all(self):
        return list(self._items.values())

    def names(self):
        return list(self._items)
