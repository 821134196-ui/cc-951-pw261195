"""文档集合：存储、查询计划器、两条执行路径与索引维护。

计划器的判断只有一条安全准则：

* 查询谓词 **蕴含** 某个部分索引的过滤条件（``predicate.entails``），
  才能走该索引（IXSCAN）；否则索引里可能缺文档，必须全表扫描（COLLSCAN）。

IXSCAN 与 COLLSCAN 是两条独立的执行路径：
COLLSCAN 逐文档跑完整谓词；IXSCAN 先按宽松键范围取候选，再对候选跑
**同一个完整谓词**做残余过滤。这样即便范围推导放宽，也不会返回错结果。
"""

from __future__ import annotations

from typing import Any

from . import predicate as P
from .index import PartialIndex
from .values import DELETE


class Collection:
    def __init__(self, name: str = "docs"):
        self.name = name
        # doc_id -> 文档（插入时自动补 _id）
        self._docs: dict[Any, dict] = {}
        self._seq = 0
        self.indexes: dict[str, PartialIndex] = {}

    # ------------------------------------------------------------------ #
    # 索引管理
    # ------------------------------------------------------------------ #
    def create_index(self, name: str, keys, filter_pred: dict) -> PartialIndex:
        idx = PartialIndex(name, list(keys), filter_pred)
        # 对存量文档回填
        for doc_id, doc in self._docs.items():
            idx.add(doc_id, doc)
        self.indexes[name] = idx
        return idx

    def rebuild_index(self, name: str):
        """重建索引，供自检对照。"""
        idx = self.indexes[name]
        fresh = PartialIndex(name, list(zip(idx.key_paths, [1] * len(idx.key_paths))),
                             idx.filter_raw)
        for doc_id, doc in self._docs.items():
            fresh.add(doc_id, doc)
        idx._entries = fresh._entries

    # ------------------------------------------------------------------ #
    # 写操作
    # ------------------------------------------------------------------ #
    def insert(self, doc: dict):
        if "_id" in doc:
            doc_id = doc["_id"]
            if doc_id in self._docs:
                raise ValueError(f"重复 _id: {doc_id!r}")
        else:
            self._seq += 1
            doc_id = self._seq
            doc = {"_id": doc_id, **doc}
        self._docs[doc_id] = doc
        for idx in self.indexes.values():
            idx.add(doc_id, doc)
        return doc_id

    def insert_many(self, docs):
        return [self.insert(dict(d)) for d in docs]

    def delete_one(self, doc_id) -> bool:
        doc = self._docs.pop(doc_id, None)
        if doc is None:
            return False
        for idx in self.indexes.values():
            idx.remove(doc_id, doc)
        return True

    def update_one(self, doc_id, patch: dict) -> str | None:
        """局部更新。

        patch 形如 ``{"$set": {...}, "$unset": [...]}``；
        值为 :data:`DELETE` 哨兵也表示删除字段。返回主索引动作摘要。
        """
        old_doc = self._docs.get(doc_id)
        if old_doc is None:
            return None
        new_doc = _apply_patch(old_doc, patch)
        self._docs[doc_id] = new_doc
        actions = {
            idx.update(doc_id, old_doc, new_doc) for idx in self.indexes.values()
        }
        if "enter" in actions:
            return "enter"
        if "leave" in actions:
            return "leave"
        if "rekey" in actions:
            return "rekey"
        if "untracked" in actions and len(actions) == 1:
            return "untracked"
        return "stay"

    def replace_one(self, doc_id, new_doc: dict) -> bool:
        """整文档替换（保留 _id）。"""
        if doc_id not in self._docs:
            return False
        old_doc = self._docs[doc_id]
        new_doc = {"_id": doc_id, **new_doc}
        self._docs[doc_id] = new_doc
        for idx in self.indexes.values():
            idx.update(doc_id, old_doc, new_doc)
        return True

    # ------------------------------------------------------------------ #
    # 查询与计划器
    # ------------------------------------------------------------------ #
    def plan(self, query_pred: dict) -> dict:
        query = P.parse(query_pred)
        candidates = []
        for idx in self.indexes.values():
            if not P.entails(query, idx.filter):
                continue
            bounds = idx.derive_bounds(query)
            candidates.append((idx, bounds))

        if not candidates:
            return {
                "node": "COLLSCAN",
                "reason": "没有任何部分索引的过滤条件被查询蕴含，索引可能缺文档",
                "query": query,
            }

        idx, bounds = candidates[0]
        rejected = [
            (i.name, i.explain_bounds(i.derive_bounds(query)))
            for i in self.indexes.values()
            if not P.entails(query, i.filter)
        ]
        return {
            "node": "IXSCAN",
            "index": idx.name,
            "index_filter": idx.filter_raw,
            "bounds": idx.explain_bounds(bounds),
            "bounds_raw": bounds,
            "rejected_indexes": rejected,
            "query": query,
        }

    def find(self, query_pred: dict | None = None, *, use_index: bool | None = None):
        """执行查询，返回匹配文档列表（按 _id 排序，便于对照）。

        use_index:
          None   —— 计划器自行决定；
          True   —— 强制走计划器选中的索引（无可用索引时报错）；
          False  —— 强制全表扫描。
        """
        query = P.parse(query_pred)
        docs, examined = self._run(query, use_index)
        return sorted(docs, key=lambda d: d["_id"])

    def explain(self, query_pred: dict) -> dict:
        """返回计划 + 两条路径的实际工作量统计。"""
        query = P.parse(query_pred)
        plan = self.plan(query_pred)
        _, coll_examined = self._run(query, use_index=False)
        if plan["node"] == "IXSCAN":
            _, idx_examined = self._run(query, use_index=True)
        else:
            idx_examined = None
        return {
            **plan,
            "docs_total": len(self._docs),
            "collscan_examined": coll_examined,
            "ixscan_examined": idx_examined,
        }

    def _run(self, query: P.Node, use_index: bool | None):
        examined = 0
        if use_index is True:
            idx = self._pick_index(query)
            if idx is None:
                raise RuntimeError("没有可用的部分索引，无法强制 IXSCAN")
            bounds = idx.derive_bounds(query)
            out = []
            for doc_id in idx.scan(bounds):
                examined += 1
                doc = self._docs[doc_id]
                if P.match(doc, query):  # 残余谓词：完整条件再过滤一遍
                    out.append(doc)
            return out, examined

        out = []
        for doc in self._docs.values():
            examined += 1
            if P.match(doc, query):
                out.append(doc)
        return out, examined

    def _pick_index(self, query: P.Node):
        for idx in self.indexes.values():
            if P.entails(query, idx.filter):
                return idx
        return None

    # ------------------------------------------------------------------ #
    # 一致性自检
    # ------------------------------------------------------------------ #
    def assert_index_invariants(self):
        """校验所有索引的收录集合与有序结构，供测试与演示调用。"""
        for idx in self.indexes.values():
            expected = {
                doc_id
                for doc_id, doc in self._docs.items()
                if idx.included(doc)
            }
            actual = {doc_id for _, doc_id in idx._entries}
            assert actual == expected, (
                f"索引 {idx.name} 收录集合不一致: "
                f"缺失={expected - actual}, 多余={actual - expected}"
            )
            keys = [e[0] for e in idx._entries]
            assert keys == sorted(keys), f"索引 {idx.name} 条目未保持有序"
            assert len(actual) == len(idx._entries), f"索引 {idx.name} 存在重复条目"

    def cross_check(self, query_pred: dict):
        """同一条查询分别走全表与索引，结果必须完全一致。"""
        coll_result = self.find(query_pred, use_index=False)
        plan = self.plan(query_pred)
        if plan["node"] == "IXSCAN":
            idx_result = self.find(query_pred, use_index=True)
            assert [d["_id"] for d in coll_result] == [
                d["_id"] for d in idx_result
            ], "IXSCAN 与 COLLSCAN 结果不一致——索引漏记录了！"
        return coll_result, plan

    def all_docs(self):
        return sorted(self._docs.values(), key=lambda d: d["_id"])


# --------------------------------------------------------------------------- #
# 局部更新
# --------------------------------------------------------------------------- #
def _apply_patch(doc: dict, patch: dict) -> dict:
    """应用 ``{"$set": {...}, "$unset": [...]}`` 风格的局部更新。

    支持点路径；路径中间层缺失时自动补嵌套对象；值为 :data:`DELETE`
    哨兵等同于 unset。_id 受保护，不可修改。
    """
    new_doc = _deep_copy(doc)
    for path, value in patch.get("$set", {}).items():
        if path == "_id":
            continue
        if value is DELETE:
            _unset_path(new_doc, path)
        else:
            _set_path(new_doc, path, value)
    for path in patch.get("$unset", []):
        if path != "_id":
            _unset_path(new_doc, path)
    return new_doc


def _set_path(doc: dict, path: str, value):
    parts = path.split(".")
    cur = doc
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _unset_path(doc: dict, path: str):
    parts = path.split(".")
    cur = doc
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            return
        cur = cur[p]
    cur.pop(parts[-1], None)


def _deep_copy(value):
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value
