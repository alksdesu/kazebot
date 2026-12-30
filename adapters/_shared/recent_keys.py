"""短窗口去重、只留最近几项的小表和按会话分桶的缓存。"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, Generic, Hashable, TypeVar

Key = TypeVar("Key", bound=Hashable)
Value = TypeVar("Value")


class RecentKeys(Generic[Key]):
    """记最近见过的键。过了窗口的同一个键当成新的：平台的消息号、文件号迟早会复用。"""

    def __init__(self, *, window_sec: float, max_items: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = float(window_sec)
        self._max_items = max(1, int(max_items))
        self._clock = clock
        self._seen: "OrderedDict[Key, float]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._seen)

    def first(self, key: Key) -> bool:
        """这个键是不是窗口内第一次出现；第一次的同时记下它。"""
        now = self._clock()
        seen_at = self._seen.get(key)
        if seen_at is not None and now - seen_at <= self._window:
            return False
        self._seen[key] = now
        self._seen.move_to_end(key)
        while len(self._seen) > self._max_items:
            self._seen.popitem(last=False)
        return True


class Remembered(Generic[Value]):
    """只留最近 capacity 项的小表。"""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._items: "OrderedDict[str, Value]" = OrderedDict()

    def __contains__(self, key: object) -> bool:
        return key in self._items

    def get(self, key: str) -> Value | None:
        return self._items.get(key)

    def put(self, key: str, value: Value) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._capacity:
            self._items.popitem(last=False)

    def discard(self, key: str) -> None:
        self._items.pop(key, None)


class BucketMap(OrderedDict):
    """按会话分桶的进程内缓存：写入即刷新为最新，桶数超上限时淘汰最久未写入的会话。"""

    def __init__(self, factory: Callable[[], Any], max_keys: int) -> None:
        super().__init__()
        self._factory = factory
        self._max_keys = max_keys

    def __missing__(self, key: Any) -> Any:
        value = self._factory()
        self[key] = value
        return value

    def touch(self, key: Any) -> None:
        # 桶可能因写入前提前 return 而没被创建，move_to_end 对不存在的键会抛 KeyError。
        if key not in self:
            return
        self.move_to_end(key)
        while len(self) > self._max_keys:
            self.popitem(last=False)
