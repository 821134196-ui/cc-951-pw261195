"""值域基础。

核心设计：把「字段缺失」建模为独立于 ``None`` 的哨兵 :data:`MISSING`。
文档里没有某个路径 -> ``MISSING``；文档里显式写了 ``null`` -> ``None``。
两者在匹配、排序、索引中始终可区分。
"""

from __future__ import annotations

from typing import Any

#: 字段缺失的唯一哨兵（区别于显式的 JSON null）
MISSING = object()

#: 局部更新（$set/$unset 风格）里表示删除字段的哨兵
DELETE = object()

#: 类型在索引排序中的次序（数字内部仍按数值大小排序）
#: 这是全引擎唯一的跨类型次序事实来源，predicate 的比较操作符也复用它
TYPE_ORDER = (
    "missing",
    "null",
    "bool",
    "number",
    "string",
    "object",
    "array",
)
_TYPE_RANK = {name: i for i, name in enumerate(TYPE_ORDER)}


def type_name(value: Any) -> str:
    """返回本引擎使用的类型名（与 ``$type`` 操作符的取值对应）。"""
    if value is MISSING:
        return "missing"
    if value is None:
        # bool 是 int 的子类，必须先判断 bool
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "unknown"


def get_path(doc: dict, path: str):
    """按点路径取值；任一层不存在则返回 :data:`MISSING`。

    例：``get_path({"a": {"b": 1}}, "a.b") == 1``，
    ``get_path({"a": {}}, "a.b") is MISSING``。
    """
    current: Any = doc
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return MISSING
    return current


def index_key(values: tuple) -> tuple:
    """把一组字段值编码为可在 ``bisect`` 中使用的、全序可比较的元组。

    每个值变成 ``(类型秩, 值)``：同类型再按值比较，不同类型按类型秩比较，
    从而保证 ``None``、字符串、数字、MISSING 之间也有确定次序且不会抛
    ``TypeError``（Python 原生的 ``None < 1`` 会报错）。
    """
    encoded = []
    for v in values:
        if v is MISSING:
            # MISSING 没有可比较的载荷，用 0 占位即可，秩已唯一
            encoded.append((_TYPE_RANK["missing"], 0))
        elif v is None:
            encoded.append((_TYPE_RANK["null"], 0))
        else:
            encoded.append((_TYPE_RANK[type_name(v)], v))
    return tuple(encoded)


def successor_key(values: tuple) -> tuple:
    """返回索引键空间中紧跟在 ``index_key(values)`` 之后的排他边界键。

    用于把「闭上界」转成半开区间的右端点。规则：在最后一个位置取同类型的
    最小后继；若该类型不存在可表达的后继（如字符串、对象），则在该位置放一个
    更高类型秩的最小元素，保证任何真实同类型值都严格小于它。
    """
    encoded = list(index_key(values))
    rank, payload = encoded[-1]
    succ_payload = _type_successor(rank, payload)
    if succ_payload is not _NO_SUCCESSOR:
        encoded[-1] = (rank, succ_payload)
    else:
        # 跳到下一类型秩的最小元素
        next_rank = rank + 1
        encoded[-1] = (next_rank, _min_payload(next_rank))
    return tuple(encoded)


_NO_SUCCESSOR = object()


def _type_successor(rank: int, payload: Any):
    name = TYPE_ORDER[rank]
    if name == "number":
        # 整数 +1；浮点用 inf；bool 视为数字子情形单独处理
        if isinstance(payload, bool):
            return int(payload) + 1
        if isinstance(payload, int):
            return payload + 1
        return float("inf")
    # null/missing/string/object/array 没有可靠的「下一值」，交给类型跳转
    return _NO_SUCCESSOR


def _min_payload(rank: int) -> Any:
    name = TYPE_ORDER[rank] if rank < len(TYPE_ORDER) else "array"
    if name in ("null", "missing"):
        return 0
    if name == "bool":
        return False
    if name == "number":
        return float("-inf")
    if name == "string":
        return ""
    if name == "object":
        return {}
    return []
