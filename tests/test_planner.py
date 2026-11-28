"""计划器测试：什么时候能用部分索引、什么时候必须全表扫描。

贯穿原则：计划器说能用索引时，索引路径与全表路径的结果必须逐文档一致。
"""

import unittest

from partial_index import Collection
from partial_index.predicate import parse, entails


class EntailmentTest(unittest.TestCase):
    """直接针对蕴含判定的单元测试。过滤条件固定为 age >= 18。"""

    def check(self, query, expected, flt=None):
        flt = flt or {"age": {"$gte": 18}}
        self.assertIs(entails(parse(query), parse(flt)), expected, query)

    def test_exact_filter(self):
        self.check({"age": {"$gte": 18}}, True)

    def test_tighter_range_uses_index(self):
        self.check({"age": {"$gte": 21}}, True)
        self.check({"age": {"$gt": 18}}, True)
        self.check({"age": {"$gt": 1000}}, True)   # 空结果也安全
        self.check({"age": {"$gte": 18, "$lte": 30}}, True)
        # 同边界的严格条件蕴含非严格条件
        self.check({"age": {"$gt": 18, "$gte": 18}}, True)
        # 不做依赖整数域假设的跨边界推断：17.5 这类浮点会是反例，保守扫描
        self.check({"age": {"$gt": 17}}, False)

    def test_looser_range_must_scan(self):
        self.check({"age": {"$gte": 10}}, False)   # 会捞到 10~17 的文档
        self.check({"age": {"$gt": 5}}, False)
        self.check({"age": {"$lte": 30}}, False)
        self.check({}, False)

    def test_equality_uses_index(self):
        # 值在过滤域内：等值查询的结果全在索引里
        self.check({"age": 25}, True)
        # 值在过滤域外：这些文档真实存在但不在索引中，必须全表扫描，否则漏记录
        self.check({"age": 5}, False)
        # null 不满足 $gte（缺失/null 被排除在索引外），同理必须扫描
        self.check({"age": None}, False)
        # 跨类型按类型秩排序：字符串排在数字之后，"abc" >= 18 成立，在过滤域内
        self.check({"age": "abc"}, True)

    def test_in_nin(self):
        self.check({"age": {"$in": [25, 30]}}, True)
        self.check({"age": {"$in": [5, 25]}}, False)   # 含过滤域外的值
        self.check({"age": {"$nin": [25]}}, False)     # 补集，过滤域外的也会命中
        self.check({"age": {"$in": []}}, True)         # 空集合 = 查询自身矛盾，空结果安全
        self.check({"age": {"$in": [5]}}, False)       # 只有过滤域外的值：必须扫描

    def test_ne_must_scan(self):
        # $ne 的命中集合包含缺字段/过滤域外文档，不能用部分索引
        self.check({"age": {"$ne": 25}}, False)

    def test_exists_and_type(self):
        self.check({"age": {"$exists": True}}, False)   # 存在但可能 < 18
        # 缺字段的文档真实存在且不满足过滤条件，查询能命中它们 -> 必须扫描
        self.check({"age": {"$exists": False}}, False)
        self.check({"age": {"$type": ["number"]}}, False)
        # 字符串按类型秩排在数字之后，字符串值确实满足 age >= 18 -> 在过滤域内
        self.check({"age": {"$type": ["string"]}}, True)
        # 显式 null 不可能 >= 18，但 null 文档真实存在 -> 必须扫描
        self.check({"age": {"$type": ["null"]}}, False)

    def test_conjunction_with_unrelated_field(self):
        # 多出来的条件不影响蕴含，仍然能用索引
        self.check({"age": {"$gte": 21}, "active": True}, True)
        self.check({"active": True}, False)

    def test_compound_filter(self):
        flt = {"age": {"$gte": 18}, "active": True}
        # 查询只保证过滤条件的一部分 -> 必须扫描
        self.assertIs(entails(parse({"age": {"$gte": 21}}), parse(flt)), False)
        # 两部分都被保证 -> 能用
        self.assertIs(
            entails(
                parse({"age": {"$gte": 21}, "active": True}),
                parse(flt),
            ),
            True,
        )
        # active=False 与过滤的 active=True 冲突：active=False 的文档真实存在
        # 且不在索引中，查询能命中它们 -> 必须扫描，不能当成空结果
        self.assertIs(
            entails(
                parse({"age": {"$gte": 21}, "active": False}),
                parse(flt),
            ),
            False,
        )

    def test_or_branches(self):
        flt = {"age": {"$gte": 18}}
        self.assertIs(
            entails(parse({"$or": [{"age": 25}, {"age": 30}]}), parse(flt)), True
        )
        # 第二个分支只约束 active，其命中集合含过滤域外文档 -> 整个 Or 必须扫描
        self.assertIs(
            entails(parse({"$or": [{"age": 25}, {"active": True}]}), parse(flt)),
            False,
        )
        # 某个分支自身矛盾不影响其余分支的判定（空分支天然蕴含过滤）
        self.assertIs(
            entails(
                parse({"$or": [{"age": {"$gte": 30, "$lte": 10}}, {"age": 25}]}),
                parse(flt),
            ),
            True,
        )

    def test_contradiction_entails_anything(self):
        # 查询自身矛盾 => 结果为空，空集合是任何集合的子集，用索引必然正确
        q = parse({"age": {"$gte": 30, "$lte": 10}})
        self.assertIs(entails(q, parse({"age": {"$gte": 18}})), True)
        self.assertIs(entails(q, parse({"active": True})), True)

    def test_unsat_eq_and_exists_false(self):
        q = parse({"age": {"$eq": 5, "$exists": False}})
        self.assertIs(entails(q, parse({"age": {"$gte": 18}})), True)


class PlannerEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.c = Collection()
        self.c.insert_many([
            {"_id": 1, "age": 30, "active": True, "name": "alice"},
            {"_id": 2, "age": 25, "active": True, "name": "bob"},
            {"_id": 3, "age": 17, "active": True, "name": "carol"},
            {"_id": 4, "age": None, "active": True, "name": "dave"},
            {"_id": 5, "active": True, "name": "erin"},     # 缺 age
            {"_id": 6, "age": 65, "active": False, "name": "frank"},
        ])
        self.c.create_index(
            "active_adults",
            [("age", 1), ("name", 1)],
            {"age": {"$gte": 18}, "active": True},
        )

    def assertBothPathsAgree(self, query):
        coll = self.c.find(query, use_index=False)
        plan = self.c.plan(query)
        if plan["node"] == "IXSCAN":
            idx = self.c.find(query, use_index=True)
            self.assertEqual(
                [d["_id"] for d in coll], [d["_id"] for d in idx], query
            )
        return coll, plan

    def test_index_contains_only_filtered_docs(self):
        self.assertEqual(
            sorted(doc_id for _, doc_id in self.c.indexes["active_adults"]._entries),
            [1, 2],
        )

    def test_full_predicate_uses_index(self):
        result, plan = self.assertBothPathsAgree(
            {"age": {"$gte": 18}, "active": True}
        )
        self.assertEqual(plan["node"], "IXSCAN")
        self.assertEqual([d["_id"] for d in result], [1, 2])
        e = self.c.explain({"age": {"$gte": 18}, "active": True})
        self.assertLess(e["ixscan_examined"], e["collscan_examined"])

    def test_partial_filter_guarantee_scans(self):
        # 查询只保证了 age 一侧，没保证 active -> 必须扫描
        result, plan = self.assertBothPathsAgree({"age": {"$gte": 18}})
        self.assertEqual(plan["node"], "COLLSCAN")
        self.assertEqual([d["_id"] for d in result], [1, 2, 6])

    def test_range_index_scan(self):
        result, plan = self.assertBothPathsAgree(
            {"age": {"$gte": 20, "$lte": 60}, "active": True}
        )
        self.assertEqual(plan["node"], "IXSCAN")
        self.assertEqual([d["_id"] for d in result], [1, 2])

    def test_eq_null_and_missing_are_not_in_index_results(self):
        result, plan = self.assertBothPathsAgree(
            {"$or": [{"age": None}, {"age": {"$exists": False}}]}
        )
        self.assertEqual([d["_id"] for d in result], [4, 5])

    def test_contradictory_query(self):
        result, plan = self.assertBothPathsAgree(
            {"age": {"$gte": 100}, "active": True}
        )
        self.assertEqual(result, [])
        self.assertEqual(plan["node"], "IXSCAN")

    def test_unrelated_query_scans(self):
        result, plan = self.assertBothPathsAgree({"active": True})
        self.assertEqual(plan["node"], "COLLSCAN")
        self.assertEqual([d["_id"] for d in result], [1, 2, 3, 4, 5])

    def test_index_rejects_other_partial_index(self):
        # 再加一个过滤条件不同的索引，查询只能匹配其中一个
        self.c.create_index("seniors", [("age", 1)], {"age": {"$gte": 60}})
        plan = self.c.plan({"age": {"$gte": 70}})
        self.assertEqual(plan["node"], "IXSCAN")
        self.assertEqual(plan["index"], "seniors")
        self.assertIn("active_adults", dict(plan["rejected_indexes"]))
        self.assertBothPathsAgree({"age": {"$gte": 70}})


if __name__ == "__main__":
    unittest.main()
