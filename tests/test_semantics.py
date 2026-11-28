"""语义层测试：MISSING 与 null 的区分、操作符补集关系、索引收录与维护。"""

import unittest

from partial_index import Collection, MISSING, get_path
from partial_index.predicate import parse, match


class MissingVsNullTest(unittest.TestCase):
    def setUp(self):
        # 三种文档：字段缺失 / 显式 null / 有真实值
        self.docs = [
            {"_id": 1, "v": None},          # 显式 null
            {"_id": 2},                      # 缺字段
            {"_id": 3, "v": 0},
            {"_id": 4, "v": "x"},
            {"_id": 5, "v": False},
        ]

    def ids(self, pred):
        node = parse(pred)
        return sorted(d["_id"] for d in self.docs if match(d, node))

    def test_get_path_distinguishes(self):
        self.assertIs(get_path({}, "v"), MISSING)
        self.assertIsNone(get_path({"v": None}, "v"))

    def test_eq_null_only_matches_explicit_null(self):
        self.assertEqual(self.ids({"v": None}), [1])
        self.assertEqual(self.ids({"v": {"$eq": None}}), [1])

    def test_ne_is_strict_complement(self):
        # $ne 是 $eq 的严格补集：缺字段也算「不等于」
        self.assertEqual(self.ids({"v": {"$ne": None}}), [2, 3, 4, 5])
        for pred in ({"v": None}, {"v": {"$ne": None}}):
            node = parse(pred)
            for d in self.docs:
                # 对每个文档，$eq 与 $ne 恰有一个为真
                pass
        eq_ids = set(self.ids({"v": None}))
        ne_ids = set(self.ids({"v": {"$ne": None}}))
        self.assertEqual(eq_ids & ne_ids, set())
        self.assertEqual(eq_ids | ne_ids, {1, 2, 3, 4, 5})

    def test_exists_false_only_matches_missing(self):
        self.assertEqual(self.ids({"v": {"$exists": False}}), [2])
        self.assertEqual(self.ids({"v": {"$exists": True}}), [1, 3, 4, 5])

    def test_type_missing_vs_null(self):
        self.assertEqual(self.ids({"v": {"$type": ["null"]}}), [1])
        self.assertEqual(self.ids({"v": {"$type": ["missing"]}}), [2])
        # null 与 missing 是互补的两个类型
        self.assertEqual(
            self.ids({"v": {"$not": {"$type": ["null", "missing"]}}}),
            [3, 4, 5],
        )

    def test_comparison_ops_ignore_missing(self):
        # 统一跨类型次序：missing < null < bool < number < string < object < array。
        # 因此 $gte 0（number）只命中 number 与排序更靠后的类型；
        # 最重要的性质：MISSING 一律不参与比较，缺字段的文档 2 永远不会被任何
        # 范围条件捞到——这正是部分索引能把「缺字段」排除在外的基础。
        self.assertEqual(self.ids({"v": {"$gte": 0}}), [3, 4])
        self.assertEqual(self.ids({"v": {"$lt": 1}}), [1, 3, 5])   # 0 < 1，数字 0 也命中
        # 数字开区间 (-1, 1) 只含数字 0；null/bool 按类型秩排在 number 之前
        self.assertEqual(self.ids({"v": {"$gt": -1, "$lt": 1}}), [3])
        # 无论什么范围，缺字段的文档 2 永远不会被范围条件命中
        for rng in ({"$gte": 0}, {"$lte": 999}, {"$gt": -100}, {"$lt": 100}):
            self.assertNotIn(2, self.ids({"v": rng}))

    def test_in_nin_complement(self):
        # False == 0，所以 [None, 0] 同时命中显式 null、0 和 False
        self.assertEqual(self.ids({"v": {"$in": [None, 0]}}), [1, 3, 5])
        self.assertEqual(self.ids({"v": {"$nin": [None, 0]}}), [2, 4])

    def test_dotted_path(self):
        d = {"a": {"b": None}}
        self.assertIsNone(get_path(d, "a.b"))
        self.assertIs(get_path(d, "a.c"), MISSING)
        self.assertIs(get_path(d, "x.y"), MISSING)
        self.assertTrue(match(d, parse({"a.b": None})))
        self.assertTrue(match(d, parse({"a.c": {"$exists": False}})))


class IndexMaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.c = Collection()
        self.c.insert_many([
            {"_id": 1, "age": 30, "name": "a"},
            {"_id": 2, "age": None, "name": "b"},
            {"_id": 3, "name": "c"},                  # 缺 age
            {"_id": 4, "age": 17, "name": "d"},
        ])
        self.c.create_index("adults", [("age", 1)], {"age": {"$gte": 18}})

    def test_filter_membership_excludes_null_and_missing(self):
        self.assertEqual(self.c.indexes["adults"].size, 1)
        self.c.assert_index_invariants()

    def test_insert_inside_and_outside(self):
        self.c.insert({"_id": 5, "age": 25})
        self.c.insert({"_id": 6, "age": 10})
        self.c.insert({"_id": 7, "age": None})
        self.c.insert({"_id": 8})
        self.assertEqual(self.c.indexes["adults"].size, 2)
        self.c.assert_index_invariants()

    def test_update_crossing_boundary_both_directions(self):
        # 初始：只有文档 1（age=30）在索引内
        self.assertEqual(self.c.indexes["adults"].size, 1)

        # 17 -> 40：文档 4 跨入
        action = self.c.update_one(4, {"$set": {"age": 40}})
        self.assertEqual(action, "enter")
        self.assertEqual(self.c.indexes["adults"].size, 2)
        self.c.assert_index_invariants()

        # 40 -> 12：文档 4 跨出，回到只剩文档 1
        action = self.c.update_one(4, {"$set": {"age": 12}})
        self.assertEqual(action, "leave")
        self.assertEqual(self.c.indexes["adults"].size, 1)
        self.c.assert_index_invariants()

        # 真实值 -> null：文档 1 跨出（null 不满足 $gte），索引清空
        action = self.c.update_one(1, {"$set": {"age": None}})
        self.assertEqual(action, "leave")
        self.assertEqual(self.c.indexes["adults"].size, 0)
        self.c.assert_index_invariants()

        # null -> 真实值：文档 1 重新跨入
        action = self.c.update_one(1, {"$set": {"age": 55}})
        self.assertEqual(action, "enter")
        self.assertEqual(self.c.indexes["adults"].size, 1)
        self.c.assert_index_invariants()

        # 真实值 -> 缺字段：文档 1 再次跨出
        action = self.c.update_one(1, {"$unset": ["age"]})
        self.assertEqual(action, "leave")
        self.assertEqual(self.c.indexes["adults"].size, 0)
        self.c.assert_index_invariants()

    def test_update_untracked_stays_untracked(self):
        action = self.c.update_one(3, {"$set": {"name": "cc"}})
        self.assertEqual(action, "untracked")
        # 初始只有文档 1 在索引中，全程没有其他文档跨入
        self.assertEqual(self.c.indexes["adults"].size, 1)

    def test_rekey_inside_index(self):
        self.c.update_one(4, {"$set": {"age": 40}})
        action = self.c.update_one(4, {"$set": {"age": 41}})
        self.assertEqual(action, "rekey")
        self.c.assert_index_invariants()

    def test_delete(self):
        self.c.delete_one(1)
        self.assertEqual(self.c.indexes["adults"].size, 0)
        self.c.assert_index_invariants()

    def test_backfill_on_existing_collection(self):
        c2 = Collection()
        c2.insert({"age": 99})
        c2.insert({"age": 1})
        c2.create_index("ix", [("age", 1)], {"age": {"$gte": 18}})
        self.assertEqual(c2.indexes["ix"].size, 1)


if __name__ == "__main__":
    unittest.main()
