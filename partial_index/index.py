"""部分索引：只收录满足过滤条件的文档，并按键路径有序组织。

设计要点：

* 底层是 ``(索引键, 文档id)`` 的有序列表，用 :mod:`bisect` 做范围定位；
* 索引键经 :func:`partial_index.values.index_key` 全序编码，MISSING、null、
  数字、字符串等都有确定次序；
* ``derive_bounds`` 只负责把查询**下推成宽松的键范围**，范围边界上的严格性
  （如 ``$gt`` 是否含等号）交给执行阶段的残余谓词（residual）再过滤，
  因此范围推导永远不会漏文档；
* 更新文档时按「旧文档是否在索引 / 新文档是否在索引」四象限维护，
  跨越过滤条件边界的更新会触发索引条目的移入或移出。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from typing import Any

from . import predicate as P
from .values import get_path, index_key, successor_key

#: 上界开放位置的正无穷哨兵。所有真实载荷（含字符串、对象）按类型秩都排在
#: number 类型的 inf 之前或同类型更小，因此它在每个类型秩内都充当最大值。
_POS_INF = float("inf")

#: 可下推成索引键范围的操作符
_RANGE_OPS = frozenset({"$eq", "$gt", "$gte", "$lt", "$lte", "$in"})


def _value_pieces(atoms: list):
    """把同一路径上的原子条件压成一维区间/点列表。

    返回约定与 ``derive_bounds`` 内层一致：
      * ``None`` —— 该路径没有可下推的条件（保持不约束）；
      * ``[]``   —— 条件互相矛盾，该位置不可能有值；
      * 其他     —— ``(lo, lo_inclusive, hi, hi_inclusive)`` 列表，
        lo/hi 为 None 表示该侧开放。

    严格不等号（$gt/$lt）的严格性通过 inclusive 标志保留；但即便如此，
    执行阶段仍会再跑一次完整残余谓词，区间只会多取、不会少取。
    """
    usable = [a for a in atoms if a.op in _RANGE_OPS]
    if not usable:
        return None

    points: set | None = None
    lo: Any = None
    lo_inc = True
    hi: Any = None
    hi_inc = True

    for a in usable:
        if a.op == "$eq":
            points = {a.operand} if points is None else points & {a.operand}
        elif a.op == "$in":
            pts = set(a.operand)
            points = pts if points is None else points & pts
        elif a.op == "$gt":
            if lo is None or P._rank_key(a.operand) > P._rank_key(lo):
                lo, lo_inc = a.operand, False
            elif P._rank_key(a.operand) == P._rank_key(lo):
                lo_inc = lo_inc and False
        elif a.op == "$gte":
            if lo is None or P._rank_key(a.operand) > P._rank_key(lo):
                lo, lo_inc = a.operand, True
        elif a.op == "$lt":
            if hi is None or P._rank_key(a.operand) < P._rank_key(hi):
                hi, hi_inc = a.operand, False
            elif P._rank_key(a.operand) == P._rank_key(hi):
                hi_inc = hi_inc and False
        else:  # $lte
            if hi is None or P._rank_key(a.operand) < P._rank_key(hi):
                hi, hi_inc = a.operand, True

    def in_range(v) -> bool:
        if lo is not None:
            c = P._cmp(v, lo)
            if c < 0 or (c == 0 and not lo_inc):
                return False
        if hi is not None:
            c = P._cmp(v, hi)
            if c > 0 or (c == 0 and not hi_inc):
                return False
        return True

    if points is not None:
        kept = [v for v in points if in_range(v)]
        return [(v, True, v, True) for v in sorted(kept, key=P._rank_key)] if kept else []

    if lo is not None and hi is not None and P._cmp(lo, hi) > 0:
        return []
    return [(lo, lo_inc, hi, hi_inc)]


class PartialIndex:
    def __init__(self, name: str, keys: list[tuple[str, int]], filter_pred: dict):
        self.name = name
        # 教学实现只支持升序复合键；keys 形如 [("age", 1), ("name", 1)]
        self.key_paths: tuple[str, ...] = tuple(path for path, _ in keys)
        self.filter: P.Node = P.parse(filter_pred)
        self.filter_raw: dict = dict(filter_pred)
        # 元素为 (index_key(...), doc_id)，整体有序
        self._entries: list[tuple[tuple, Any]] = []

    # ------------------------------------------------------------------ #
    # 收录判定与键构造
    # ------------------------------------------------------------------ #
    def included(self, doc: dict) -> bool:
        return P.match(doc, self.filter)

    def _make_key(self, doc: dict) -> tuple:
        return index_key(tuple(get_path(doc, p) for p in self.key_paths))

    @property
    def size(self) -> int:
        return len(self._entries)

    # ------------------------------------------------------------------ #
    # 维护：增 / 删 / 改
    # ------------------------------------------------------------------ #
    def add(self, doc_id: Any, doc: dict) -> bool:
        if not self.included(doc):
            return False
        entry = (self._make_key(doc), doc_id)
        pos = bisect_left(self._entries, entry)
        self._entries.insert(pos, entry)
        return True

    def remove(self, doc_id: Any, doc: dict) -> bool:
        if not self.included(doc):
            return False
        entry = (self._make_key(doc), doc_id)
        pos = bisect_left(self._entries, entry)
        # 防御性校验：键与 id 同时相等才删除
        if pos < len(self._entries) and self._entries[pos] == entry:
            del self._entries[pos]
            return True
        return False

    def update(self, doc_id: Any, old_doc: dict, new_doc: dict) -> str:
        """处理一次文档更新，返回索引层面发生的动作。"""
        old_in = self.included(old_doc)
        new_in = self.included(new_doc)
        if old_in and not new_in:
            self.remove(doc_id, old_doc)
            return "leave"      # 跨出过滤条件：移出索引
        if not old_in and new_in:
            self.add(doc_id, new_doc)
            return "enter"      # 跨入过滤条件：移入索引
        if old_in and new_in:
            old_key = self._make_key(old_doc)
            new_key = self._make_key(new_doc)
            if old_key != new_key:
                self.remove(doc_id, old_doc)
                self.add(doc_id, new_doc)
                return "rekey"
            return "stay"
        return "untracked"      # 前后都不在索引中

    # ------------------------------------------------------------------ #
    # 范围推导与扫描
    # ------------------------------------------------------------------ #
    def derive_bounds(self, query: P.Node):
        """把查询谓词推导为索引键区间列表。

        返回：
          * ``None``  —— 无法限制，需扫整个索引；
          * ``[]``    —— 可证明无候选（矛盾条件）；
          * 其他列表  —— 若干 ``(lo_key, hi_key)``，hi 为排他边界。
        """
        if isinstance(query, P.Or):
            intervals: list[tuple] = []
            for branch in query.children:
                part = self._and_bounds(branch)
                if part is None:
                    return None
                intervals.extend(part)
            return intervals
        return self._and_bounds(query)

    def _and_bounds(self, node: P.Node):
        atoms = P._flatten_atoms(node)
        if not atoms:
            # 含顶层 Or 或无法分析：保守地扫整个索引
            return None

        # intervals 中每个元素是「各已约束键位置上的 piece 序列」
        intervals: list[tuple] = [()]
        constrained = 0
        for path in self.key_paths:
            pieces = _value_pieces([a for a in atoms if a.path == path])
            if pieces is None:
                break  # 首个无约束的前缀位置之后的字段无法用于索引
            constrained += 1
            if pieces == []:
                return []  # 该位置可证明无值
            intervals = [iv + (piece,) for iv in intervals for piece in pieces]

        if constrained == 0:
            return None  # 先导键都没有约束，索引只能全扫
        return [self._pieces_to_bounds(iv) for iv in intervals]

    @staticmethod
    def _pieces_to_bounds(pieces: tuple):
        """把逐位置 piece 序列转成一对半开索引键 (lo_key, hi_key)。

        每个 piece 为 ``(lo, lo_inclusive, hi, hi_inclusive)``。

        * 下界取连续非空（lo 非 None）前缀；遇到开放下界即停（前缀包含）。
          严格下界（$gt）放宽为同值闭边界，多取的边界条目由残余谓词剔除。
        * 上界铺满所有已约束位置：开放位置填 inf 哨兵；闭合位置（$lte/$eq）
          用 :func:`successor_key` 取排他后继；开放严格上界（$lt）直接用该值。
        """
        # 下界：连续非空前缀
        lo_vals: list[Any] = []
        for lo, _lo_inc, _hi, _hi_inc in pieces:
            if lo is None:
                break
            lo_vals.append(lo)
        lo_key = index_key(tuple(lo_vals)) if lo_vals else None

        # 上界：先构造「到达上界值」的完整长度键
        hi_vals: list[Any] = []
        last_closed_idx = -1
        for i, (_lo, _lo_inc, hi, hi_inc) in enumerate(pieces):
            if hi is None:
                hi_vals.append(_POS_INF)
            else:
                hi_vals.append(hi)
                if hi_inc:
                    last_closed_idx = i
        base_hi = index_key(tuple(hi_vals))
        if last_closed_idx >= 0:
            # 在最后一个闭合位置取后继，其后的开放位置不再需要（前缀截断）
            prefix = tuple(hi_vals[: last_closed_idx + 1])
            hi_key = successor_key(prefix)
        else:
            hi_key = base_hi
        return lo_key, hi_key

    def scan(self, bounds):
        """按推导区间生成候选文档 id；残余谓词由调用方负责。"""
        if bounds is None:
            for _, doc_id in self._entries:
                yield doc_id
            return

        seen: set = set()
        nkeys = len(self.key_paths)
        for lo_key, hi_key in bounds:
            start = (
                0
                if lo_key is None
                else bisect_left(self._entries, lo_key, key=lambda e: e[0])
            )
            # hi_key 长度可能短于完整索引键（前缀上界），用公共前缀比较；
            # 其中的 inf 哨兵保证开放位置不会提前截断
            end = self._upper_bound(hi_key, nkeys)
            for _, doc_id in self._entries[start:end]:
                if doc_id not in seen:
                    seen.add(doc_id)
                    yield doc_id

    def _upper_bound(self, hi_key: tuple, nkeys: int) -> int:
        """求首个索引键不落在 hi_key 前缀范围内的位置。"""
        lo, hi = 0, len(self._entries)
        while lo < hi:
            mid = (lo + hi) // 2
            k = self._entries[mid][0]
            # 取与 hi_key 等长的前缀比较；inf 哨兵天然大于任何真实值
            prefix = k[: len(hi_key)]
            if prefix < hi_key:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def explain_bounds(self, bounds) -> str:
        if bounds is None:
            return f"FULL_SCAN({self.name})"
        if not bounds:
            return f"EMPTY({self.name})"
        return f"{len(bounds)} range(s) on {self.name}"
