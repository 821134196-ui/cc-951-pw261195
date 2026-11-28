"""谓词树：解析、文档匹配、查询对过滤条件的「蕴含」判定。

支持的操作符（字段级）：
``$eq $ne $gt $gte $lt $lte $in $nin $exists $type $not``

关键语义（与 MongoDB 的历史混合语义不同，这里刻意做成严格可区分的）：

* 字段 **缺失（MISSING）** 与字段 **显式为 null** 是两个不同的值；
* ``$eq: null`` 只匹配显式 null，不匹配缺字段；
* ``$ne: v`` 是 ``$eq: v`` 的严格补集，因此缺字段也满足 ``$ne``；
* ``$exists: false`` 只匹配缺字段，显式 null 不满足；
* 大小比较类操作符对 MISSING 一律为假（缺失不参与排序）。

``entails(query, filter)`` 是计划器的安全闸门：只有当它能**证明**
「所有满足 query 的文档都满足 filter」时才返回 True；证明不了就 False，
调用方必须回退全表扫描。宁可少用索引，绝不漏掉记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .values import MISSING, TYPE_ORDER, get_path, type_name

# 蕴含判定中认为「字段必然存在」的操作符
_PRESENCE_OPS = frozenset({"$eq", "$gt", "$gte", "$lt", "$lte", "$in", "$type"})
# 反向操作符映射，用于 $not 归一化
_NEGATED_OP = {
    "$eq": "$ne",
    "$ne": "$eq",
    "$gt": "$lte",
    "$gte": "$lt",
    "$lt": "$gte",
    "$lte": "$gt",
    "$in": "$nin",
    "$nin": "$in",
    "$type": "$ntype",
    "$ntype": "$type",
}


# --------------------------------------------------------------------------- #
# 谓词树节点
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class And:
    children: tuple["Node", ...] = ()


@dataclass(frozen=True)
class Or:
    children: tuple["Node", ...]


@dataclass(frozen=True)
class Atom:
    path: str
    op: str          # $eq / $ne / ... / $ntype（$ntype 为 $not+$type 的内部形式）
    operand: Any


Node = And | Or | Atom


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def parse(pred: dict | None) -> Node:
    """把字典形式的查询条件解析成谓词树；空条件是恒真（And 为空）。"""
    if not pred:
        return And(())

    # 顶层只含单个 $and/$or 时直接返回其结构，避免无意义的 And 包裹
    if len(pred) == 1 and "$and" in pred:
        children: list[Node] = []
        for sub in pred["$and"]:
            node = parse(sub)
            if isinstance(node, And):
                children.extend(node.children)
            else:
                children.append(node)
        return And(tuple(children))
    if len(pred) == 1 and "$or" in pred:
        return Or(tuple(parse(sub) for sub in pred["$or"]))

    children = []
    for key, spec in pred.items():
        if key == "$and":
            for sub in spec:
                node = parse(sub)
                # 扁平化嵌套 And
                if isinstance(node, And):
                    children.extend(node.children)
                else:
                    children.append(node)
        elif key == "$or":
            children.append(Or(tuple(parse(sub) for sub in spec)))
        else:
            children.append(_parse_field(key, spec))
    return And(tuple(children))


def _parse_field(path: str, spec: Any) -> Node:
    if not isinstance(spec, dict) or not all(
        k.startswith("$") for k in spec
    ):
        # 裸值等价于 $eq
        return Atom(path, "$eq", spec)

    atoms: list[Node] = []
    for op, operand in spec.items():
        if op == "$not":
            # {path: {$not: <字段条件>}} -> 对解析结果取反后归一化
            atoms.append(_negate(_parse_field(path, operand)))
        elif op == "$exists":
            atoms.append(Atom(path, "$exists", bool(operand)))
        elif op == "$type":
            types = operand if isinstance(operand, list) else [operand]
            atoms.append(Atom(path, "$type", list(types)))
        else:
            atoms.append(Atom(path, op, operand))
    if len(atoms) == 1:
        return atoms[0]
    return And(tuple(atoms))


def _negate(node: Node) -> Node:
    if isinstance(node, Atom):
        if node.op == "$exists":
            return Atom(node.path, "$exists", not node.operand)
        return Atom(node.path, _NEGATED_OP[node.op], node.operand)
    if isinstance(node, And):
        return Or(tuple(_negate(c) for c in node.children))
    return And(tuple(_negate(c) for c in node.children))


# --------------------------------------------------------------------------- #
# 匹配
# --------------------------------------------------------------------------- #
def match(doc: dict, node: Node) -> bool:
    """文档是否满足谓词树。"""
    if isinstance(node, And):
        return all(match(doc, c) for c in node.children)
    if isinstance(node, Or):
        return any(match(doc, c) for c in node.children)

    value = get_path(doc, node.path)
    op, operand = node.op, node.operand

    if op == "$eq":
        return value is not MISSING and value == operand
    if op == "$ne":
        # $eq 的严格补集：缺字段也算「不等于」
        return value is MISSING or value != operand
    if op in ("$gt", "$gte", "$lt", "$lte"):
        if value is MISSING:
            return False
        cmp = _cmp(value, operand)
        return {
            "$gt": cmp > 0,
            "$gte": cmp >= 0,
            "$lt": cmp < 0,
            "$lte": cmp <= 0,
        }[op]
    if op == "$in":
        return value is not MISSING and value in operand
    if op == "$nin":
        return value is MISSING or value not in operand
    if op == "$exists":
        return (value is not MISSING) if operand else (value is MISSING)
    if op == "$type":
        return type_name(value) in operand
    if op == "$ntype":
        return type_name(value) not in operand
    raise ValueError(f"未知操作符: {op}")


def _cmp(a: Any, b: Any) -> int:
    """跨类型的确定性比较：先按统一类型秩，同类型再按值。

    类型次序与 :mod:`partial_index.values` 的索引键编码完全一致，
    保证比较操作符的语义和索引排序不会出现分歧。
    """
    ta, tb = type_name(a), type_name(b)
    if ta != tb:
        ra, rb = TYPE_ORDER.index(ta), TYPE_ORDER.index(tb)
        return -1 if ra < rb else 1
    if a == b:
        return 0
    return -1 if a < b else 1


# --------------------------------------------------------------------------- #
# 蕴含判定（计划器的安全闸门）
# --------------------------------------------------------------------------- #
def entails(query: Node, flt: Node) -> bool:
    """query 是否蕴含 flt，即 ∀doc: match(doc, query) ⇒ match(doc, flt)。

    只做可靠（sound）的单向证明：返回 True 必须有依据，拿不准返回 False。
    """
    # 恒真过滤条件
    if isinstance(flt, And) and not flt.children:
        return True

    if isinstance(query, And):
        if isinstance(flt, And):
            return all(entails(query, c) for c in flt.children)
        if isinstance(flt, Or):
            # 合取能证明任一析取支，即证明整个 Or
            return any(entails(query, c) for c in flt.children)
        return _entails_atom(_flatten_atoms(query), flt)

    if isinstance(query, Or):
        # query 的每个非矛盾分支都得单独蕴含 flt；自身矛盾的分支结果为空，
        # 空集天然蕴含 flt，直接跳过
        return all(
            _is_unsat(_flatten_atoms(branch)) or entails(branch, flt)
            for branch in query.children
        )

    if isinstance(flt, Or):
        # query 是单个 Atom：能证明 flt 的任一析取支即可
        return any(entails(query, c) for c in flt.children)
    return _entails_atom([query], flt)


def _flatten_atoms(node: Node) -> list[Atom]:
    if isinstance(node, Atom):
        return [node]
    if isinstance(node, And):
        out: list[Atom] = []
        for c in node.children:
            out.extend(_flatten_atoms(c))
        return out
    # 顶层 Or 不做合取分析
    return []

def _entails_atom(q_atoms: list[Atom], target: Atom) -> bool:
    # 1) 前提自身矛盾 -> 空集蕴含一切
    if _is_unsat(q_atoms):
        return True

    by_path: dict[str, list[Atom]] = {}
    for a in q_atoms:
        by_path.setdefault(a.path, []).append(a)
    same = by_path.get(target.path, [])

    # 2) 存在性目标
    if target.op == "$exists":
        if target.operand:
            return any(
                a.op in _PRESENCE_OPS or (a.op == "$exists" and a.operand)
                for a in same
            )
        return any(a.op == "$exists" and not a.operand for a in same)

    # 3) 已知确定值（同路径的单个 $eq 或单个 $in）：
    #    查询命中的值被钉死在有限集合里，逐一验证目标在每个值上都成立。
    #    注意：值落在过滤域外（如 age=5 对 age>=18）会得到 False —— 这是对的，
    #    因为这些文档真实存在但不在索引中，走索引必然漏记录。
    eqs = [a for a in same if a.op == "$eq"]
    ins = [a for a in same if a.op == "$in"]
    pinned: list[Any] | None = None
    if len(eqs) == 1:
        pinned = [eqs[0].operand]
    elif not eqs and len(ins) == 1:
        pinned = list(ins[0].operand)
    if pinned is not None:
        if all(_atom_holds_on_value(target, v) for v in pinned):
            return True
        # 钉死的值不能全部满足目标；若查询自身矛盾（无任何可行值）则空集蕴含一切
        if _is_unsat(q_atoms):
            return True
        return False

    # 4) 结构性推导（仅同路径，全部为可靠的充分条件）
    for a in same:
        if _structurally_entails(a, target):
            return True
    return False


def _structurally_entails(q: Atom, target: Atom) -> bool:
    if q.path != target.path:
        return False
    op, t_op = q.op, target.op

    if t_op == "$ne":
        return op == "$ne" and q.operand == target.operand

    if op in ("$gt", "$gte") and t_op in ("$gt", "$gte"):
        # x > q0 ⇒ x > t0 当 q0 >= t0；x >= q0 ⇒ x >= t0 当 q0 >= t0
        return _cmp(q.operand, target.operand) >= 0
    if op in ("$lt", "$lte") and t_op in ("$lt", "$lte"):
        return _cmp(q.operand, target.operand) <= 0

    # 同一边界的严格条件蕴含相应的非严格条件：x > v ⇒ x >= v。
    # 不做「$gt 17 ⇒ $gte 18」这类依赖整数域假设的跨边界推断，
    # 因为浮点 17.5 会成为反例；拿不准就保守返回 False 走全表扫描。
    if op == "$gt" and t_op == "$gte":
        return _cmp(q.operand, target.operand) >= 0
    if op == "$lt" and t_op == "$lte":
        return _cmp(q.operand, target.operand) <= 0

    if op == "$in" and t_op == "$in":
        return set(q.operand).issubset(set(target.operand))
    if op == "$nin" and t_op == "$nin":
        # x ∉ Q ⇒ x ∉ T  当 T ⊆ Q
        return set(target.operand).issubset(set(q.operand))
    if op == "$type" and t_op == "$type":
        return set(q.operand).issubset(set(target.operand))
    if op == "$ntype" and t_op == "$ntype":
        return set(target.operand).issubset(set(q.operand))

    # $type: T 蕴含同路径的范围条件 —— 当 T 中每个类型的最小值都满足该范围。
    # 这与索引键的跨类型次序一致：整类排在边界类型之前则全部不满足，
    # 排在之后则全部满足；同类型则无法保证，保守返回 False。
    if op == "$type" and t_op in ("$gt", "$gte", "$lt", "$lte"):
        boundary_type = type_name(target.operand)
        boundary_rank = TYPE_ORDER.index(boundary_type)
        for t in q.operand:
            rank = TYPE_ORDER.index(t)
            if t_op in ("$gt", "$gte"):
                if rank <= boundary_rank:
                    return False
            else:
                if rank >= boundary_rank:
                    return False
        return True
    return False


def _atom_holds_on_value(atom: Atom, value: Any) -> bool:
    """判断具体值（含 :data:`MISSING`）是否满足单字段原子。

    与 :func:`match` 保持同一套语义，这里不构造临时文档，直接处理，
    以保证缺字段场景（value 为 MISSING）也能正确求值。
    """
    if value is MISSING:
        if atom.op == "$ne" or atom.op == "$nin":
            return True
        if atom.op == "$exists":
            return not atom.operand
        if atom.op == "$type":
            return "missing" in atom.operand
        if atom.op == "$ntype":
            return "missing" not in atom.operand
        return False  # $eq/$gt/$in 等对缺失均为假

    if atom.op == "$eq":
        return value == atom.operand
    if atom.op == "$ne":
        return value != atom.operand
    if atom.op in ("$gt", "$gte", "$lt", "$lte"):
        cmp = _cmp(value, atom.operand)
        return {
            "$gt": cmp > 0,
            "$gte": cmp >= 0,
            "$lt": cmp < 0,
            "$lte": cmp <= 0,
        }[atom.op]
    if atom.op == "$in":
        return value in atom.operand
    if atom.op == "$nin":
        return value not in atom.operand
    if atom.op == "$exists":
        return bool(atom.operand)
    if atom.op == "$type":
        return type_name(value) in atom.operand
    if atom.op == "$ntype":
        return type_name(value) not in atom.operand
    raise ValueError(f"未知操作符: {atom.op}")


# --------------------------------------------------------------------------- #
# 合取矛盾检测：发现不了没关系（只是少用索引），判错才会漏记录
# --------------------------------------------------------------------------- #
def _is_unsat(atoms: list[Atom]) -> bool:
    by_path: dict[str, list[Atom]] = {}
    for a in atoms:
        by_path.setdefault(a.path, []).append(a)

    for path, group in by_path.items():
        # 同时要求存在与缺失
        forces_present = any(
            a.op in _PRESENCE_OPS or (a.op == "$exists" and a.operand) for a in group
        )
        forces_absent = any(a.op == "$exists" and not a.operand for a in group)
        if forces_present and forces_absent:
            return True

        # 多个不同的等值
        eq_values = {a.operand for a in group if a.op == "$eq"}
        if len(eq_values) > 1:
            return True

        # 等值与任何同路径约束冲突
        for a in group:
            if a.op == "$eq":
                continue
            for eq_atom in (x for x in group if x.op == "$eq"):
                if not _atom_holds_on_value(a, eq_atom.operand):
                    return True

        # 范围互相矛盾：取下界最大值与上界最小值比较
        lowers = [
            (a.operand, a.op == "$gt")
            for a in group
            if a.op in ("$gt", "$gte")
        ]
        uppers = [
            (a.operand, a.op == "$lt")
            for a in group
            if a.op in ("$lt", "$lte")
        ]
        if lowers and uppers:
            lo, lo_strict = max(lowers, key=lambda t: _rank_key(t[0]))
            hi, hi_strict = min(uppers, key=lambda t: _rank_key(t[0]))
            if type_name(lo) != type_name(hi):
                # 跨类型边界：按类型秩即可判断是否矛盾
                if TYPE_ORDER.index(type_name(lo)) >= TYPE_ORDER.index(
                    type_name(hi)
                ):
                    return True
            else:
                c = _cmp(lo, hi)
                if c > 0 or (c == 0 and (lo_strict or hi_strict)):
                    return True

        # $in 列表为空，或多个 $in 交集为空
        in_lists = [set(a.operand) for a in group if a.op == "$in"]
        if any(len(s) == 0 for s in in_lists):
            return True
        if len(in_lists) > 1:
            inter = set.intersection(*in_lists)
            if not inter:
                return True

        # $nin 与 $in 互斥检查（in 集合被 nin 完全排除即矛盾）
        nin_vals: set = set()
        for a in group:
            if a.op == "$nin":
                nin_vals.update(a.operand)
        for s in in_lists:
            if s and s.issubset(nin_vals):
                return True
    return False


def _rank_key(v: Any):
    return (type_name(v), v)
