"""随机对照测试（property-based 风格，固定随机种子可复现）。

两类不变量在每轮随机写操作后都检查：

1. **收录不变量**：索引中的文档集合 == 全量中满足过滤条件的文档集合，
   且条目保持有序、无重复（含跨过滤条件边界的更新）；
2. **计划健全性（soundness）**：凡计划器选择 IXSCAN 的查询，
   索引路径与全表扫描路径的结果必须完全一致。
   同时用穷举验证 ``entails`` 的判定与真实匹配结果不矛盾。
"""

import random
import unittest

from partial_index import Collection
from partial_index.predicate import entails, parse, match

RNG = random.Random(20261128)

VALUES = [None, 10, 18, 25, 40, "x", True, False]
PATHS = ["age", "active", "name"]


def random_doc(doc_id: int) -> dict:
    doc = {"_id": doc_id}
    for path in PATHS:
        roll = RNG.random()
        if roll < 0.35:
            continue  # 缺字段
        if path == "age":
            if roll < 0.5:
                doc[path] = RNG.choice([None, 5, 17, 18, 25, 60, 70])
            else:
                doc[path] = RNG.choice([18, 25, 40, 65])
        elif path == "active":
            doc[path] = RNG.choice([True, False])
        else:
            doc[path] = RNG.choice(["a", "b", "c"])
    return doc


def random_query() -> dict:
    pred: dict = {}
    for path in PATHS:
        if RNG.random() < 0.6:
            kind = RNG.choice(
                ["eq", "ne", "range", "in", "exists", "type", "eqnull"]
            )
            if kind == "eq":
                pred[path] = RNG.choice(VALUES)
            elif kind == "eqnull":
                pred[path] = None
            elif kind == "ne":
                pred[path] = {"$ne": RNG.choice(VALUES)}
            elif kind == "range":
                lo = RNG.choice([5, 18, 25, 40])
                hi = RNG.choice([17, 30, 60, 80])
                pred[path] = {RNG.choice(["$gte", "$gt"]): lo,
                              RNG.choice(["$lte", "$lt"]): hi}
            elif kind == "in":
                pred[path] = {"$in": RNG.sample(VALUES, RNG.randint(0, 3))}
            elif kind == "exists":
                pred[path] = {"$exists": RNG.choice([True, False])}
            else:
                pred[path] = {"$type": [RNG.choice(["null", "number",
                                                    "string", "bool", "missing"])]}
    if RNG.random() < 0.25:
        return {"$or": [pred, {PATHS[RNG.randrange(3)]: RNG.choice(VALUES)}]}
    return pred


class FuzzInvariantTest(unittest.TestCase):
    def test_random_workload(self):
        c = Collection()
        c.create_index(
            "active_adults",
            [("age", 1), ("name", 1)],
            {"age": {"$gte": 18}, "active": True},
        )
        c.create_index("aged", [("age", 1)], {"age": {"$gte": 18}})

        next_id = 1
        for round_no in range(400):
            action = RNG.choice(["insert", "update", "delete", "query", "query"])
            if action == "insert" or not c._docs:
                c.insert(random_doc(next_id))
                next_id += 1
            elif action == "delete":
                doc_id = RNG.choice(list(c._docs))
                c.delete_one(doc_id)
            elif action == "update":
                doc_id = RNG.choice(list(c._docs))
                patch: dict = {"$set": {}, "$unset": []}
                for path in PATHS:
                    r = RNG.random()
                    if r < 0.25:
                        patch["$unset"].append(path)
                    elif r < 0.7:
                        patch["$set"][path] = RNG.choice(
                            [None, 5, 17, 18, 25, 65, True, False, "z"]
                        )
                c.update_one(doc_id, patch)
            else:
                q = random_query()
                coll_result = c.find(q, use_index=False)
                plan = c.plan(q)
                if plan["node"] == "IXSCAN":
                    idx_result = c.find(q, use_index=True)
                    self.assertEqual(
                        [d["_id"] for d in coll_result],
                        [d["_id"] for d in idx_result],
                        f"第 {round_no} 轮查询 {q} 索引漏记录",
                    )

            c.assert_index_invariants()

    def test_entailment_soundness_by_enumeration(self):
        """对一批固定文档穷举所有查询候选，验证 entails 与真实集合包含关系一致。"""
        universe = [
            {"_id": 1, "age": 17, "active": True},
            {"_id": 2, "age": 18, "active": True},
            {"_id": 3, "age": None, "active": True},
            {"_id": 4, "active": True},               # 缺 age
            {"_id": 5, "age": 25, "active": False},
            {"_id": 6, "age": 60, "active": True},
            {"_id": 7, "age": "x", "active": True},
        ]
        flt = parse({"age": {"$gte": 18}, "active": True})
        flt_set = {d["_id"] for d in universe if match(d, flt)}

        query_templates = [
            {},
            {"age": {"$gte": 18}},
            {"age": {"$gte": 21}},
            {"age": {"$gte": 10}},
            {"age": 25},
            {"age": None},
            {"age": {"$exists": False}},
            {"age": {"$exists": True}},
            {"age": {"$ne": 25}},
            {"age": {"$in": [18, 60]}},
            {"age": {"$in": [17, 18]}},
            {"age": {"$type": ["number"]}},
            {"age": {"$type": ["string"]}},
            {"active": True},
            {"active": False},
            {"age": {"$gte": 18}, "active": True},
            {"age": {"$gte": 18}, "active": False},
            {"$or": [{"age": 25}, {"age": 60}]},
            {"$or": [{"age": 25}, {"active": False}]},
            {"age": {"$gte": 30, "$lte": 10}},
        ]
        for template in query_templates:
            q = parse(template)
            q_set = {d["_id"] for d in universe if match(d, q)}
            if entails(q, flt):
                # 蕴含成立 => 查询命中集合必须是过滤集合的子集
                self.assertTrue(
                    q_set.issubset(flt_set),
                    f"误判蕴含（会漏记录）: {template} "
                    f"q_set={q_set - flt_set} 在过滤集合外",
                )

    def test_crossing_update_never_loses_records(self):
        """同一条文档反复跨越过滤条件边界，查询结果始终与全表一致。"""
        c = Collection()
        c.create_index("ix", [("age", 1)], {"age": {"$gte": 18}})
        c.insert({"_id": 1, "age": 10})
        c.insert({"_id": 2, "age": 20})
        c.insert({"_id": 3, "age": None})
        c.insert({"_id": 4})

        ladder = [5, 17, 18, 40, None, 25, 17, 65, 18, 17]
        for age in ladder:
            if age is None:
                c.update_one(1, {"$set": {"age": None}})
            else:
                c.update_one(1, {"$set": {"age": age}})
            c.assert_index_invariants()
            # 用 $ne 这种必然走全表的查询与索引查询对照
            for q in ({"age": {"$gte": 18}}, {"age": {"$gte": 0}}):
                coll = c.find(q, use_index=False)
                if c.plan(q)["node"] == "IXSCAN":
                    idx = c.find(q, use_index=True)
                    self.assertEqual(
                        [d["_id"] for d in coll], [d["_id"] for d in idx]
                    )

        # 最终把 age 整个删掉：缺字段必须被移出索引
        c.update_one(1, {"$unset": ["age"]})
        c.assert_index_invariants()
        self.assertNotIn(1, {i for _, i in c.indexes["ix"]._entries})


if __name__ == "__main__":
    unittest.main()
