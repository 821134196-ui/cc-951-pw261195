#!/usr/bin/env python3
"""部分索引（partial index）端到端演示。

运行：python3 demo.py

内容分五部分：
  1. 数据准备：同一批文档里同时包含「缺字段」与「显式 null」；
  2. 语义验证：MISSING 与 null 在各操作符下可区分；
  3. 建索引：过滤条件如何决定哪些文档被收录；
  4. 计划器：什么时候能用索引（IXSCAN）、什么时候必须全表扫描（COLLSCAN），
     每条查询都用两条执行路径交叉核对，证明用索引不会漏记录；
  5. 跨过滤条件的更新：同一文档在边界两侧来回移动，对照全量结果。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from partial_index import Collection, MISSING, get_path  # noqa: E402


def hr(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


def show_docs(docs, highlight_ids=None):
    highlight_ids = highlight_ids or set()
    for d in docs:
        age = get_path(d, "age")
        age_repr = "<MISSING>" if age is MISSING else repr(age)
        flag = "  <== 关注" if d["_id"] in highlight_ids else ""
        print(f"  _id={d['_id']:<2} age={age_repr:<9} active={d.get('active')!s:<5} "
              f"name={d.get('name')!r}{flag}")


def main() -> None:
    # ------------------------------------------------------------------ #
    # 1. 数据准备
    # ------------------------------------------------------------------ #
    hr("1/5  数据准备：缺字段与显式 null 共存")
    c = Collection("users")
    c.insert_many([
        {"_id": 1, "age": 30, "active": True,  "name": "alice"},
        {"_id": 2, "age": 25, "active": True,  "name": "bob"},
        {"_id": 3, "age": 17, "active": True,  "name": "carol"},   # 年龄不达标
        {"_id": 4, "age": None, "active": True, "name": "dave"},   # 显式 null
        {"_id": 5, "active": True,  "name": "erin"},               # 缺 age 字段
        {"_id": 6, "age": 65, "active": False, "name": "frank"},   # 未激活
        {"_id": 7, "age": 18, "active": True,  "name": "grace"},   # 恰在边界
    ])
    show_docs(c.all_docs(), highlight_ids={4, 5})
    print("\n  文档 4 的 age 是显式 null；文档 5 根本没有 age 字段——")
    print("  二者在存储层是不同的状态。")

    # ------------------------------------------------------------------ #
    # 2. MISSING 与 null 的语义区分
    # ------------------------------------------------------------------ #
    hr("2/5  语义验证：缺字段(MISSING) ≠ 显式 null")
    semantic_queries = [
        ("age == null（只认显式 null）", {"age": None}),
        ("age 字段缺失（$exists:false）", {"age": {"$exists": False}}),
        ("age 字段存在（$exists:true）", {"age": {"$exists": True}}),
        ("age != null（$ne 是 $eq 的严格补集，缺字段也算）", {"age": {"$ne": None}}),
        ("age >= 18（范围操作符对 MISSING/null 一律不取）", {"age": {"$gte": 18}}),
        ("age 类型为 null", {"age": {"$type": ["null"]}}),
        ("age 类型为 missing", {"age": {"$type": ["missing"]}}),
    ]
    for label, q in semantic_queries:
        ids = [d["_id"] for d in c.find(q, use_index=False)]
        print(f"  {label:<48} -> {ids}")

    # ------------------------------------------------------------------ #
    # 3. 建立部分索引
    # ------------------------------------------------------------------ #
    hr("3/5  建立部分索引  active_adults ON (age, name) WHERE age>=18 AND active=true")
    idx = c.create_index(
        "active_adults",
        [("age", 1), ("name", 1)],
        {"age": {"$gte": 18}, "active": True},
    )
    indexed_ids = sorted(doc_id for _, doc_id in idx._entries)
    print(f"  全量文档数      : {len(c.all_docs())}")
    print(f"  索引收录文档数  : {idx.size}")
    print(f"  被收录的 _id    : {indexed_ids}")
    print("  被排除的：3(年龄<18)、4(age=null)、5(缺age)、6(active=false)")
    c.assert_index_invariants()
    print("  [自检] 索引收录集合 == 全量中满足过滤条件的文档，且条目有序、无重复 ✓")

    # ------------------------------------------------------------------ #
    # 4. 计划器：能用索引 vs 必须扫描，双路径交叉核对
    # ------------------------------------------------------------------ #
    hr("4/5  查询计划器：IXSCAN 与 COLLSCAN 的选择，且结果必须一致")
    planner_queries = [
        ("完整过滤条件，且带额外 name 条件",
         {"age": {"$gte": 18}, "active": True, "name": "alice"}),
        ("更紧的年龄区间（蕴含过滤条件）",
         {"age": {"$gte": 21, "$lte": 60}, "active": True}),
        ("等值查询，值在过滤域内",
         {"age": 25, "active": True}),
        ("只保证过滤条件的一部分：有年龄约束，没保证 active",
         {"age": {"$gte": 18}}),
        ("只约束 active，完全没提 age",
         {"active": True}),
        ("补集操作符 $ne：会命中缺字段/过滤域外文档",
         {"age": {"$ne": 25}, "active": True}),
        ("查显式 null：这些文档不在索引里，必须扫描",
         {"age": None, "active": True}),
        ("查缺字段：同样不在索引里，必须扫描",
         {"age": {"$exists": False}}),
        ("自身矛盾的查询（结果为空，用索引也安全）",
         {"age": {"$gte": 30, "$lte": 10}, "active": True}),
        ("$or：两个分支都在过滤域内",
         {"$or": [{"age": 25, "active": True}, {"age": 30, "active": True}]}),
        ("$or：含一个只约束 active 的分支 -> 整体必须扫描",
         {"$or": [{"age": 25, "active": True}, {"active": True}]}),
    ]
    for label, q in planner_queries:
        plan = c.plan(q)
        coll_ids = [d["_id"] for d in c.find(q, use_index=False)]
        if plan["node"] == "IXSCAN":
            idx_ids = [d["_id"] for d in c.find(q, use_index=True)]
            e = c.explain(q)
            agree = "✓ 一致" if coll_ids == idx_ids else "✗ 不一致!"
            print(f"\n  · {label}")
            print(f"    查询   : {q}")
            print(f"    计划   : IXSCAN @ {plan['index']}（{plan['bounds']}）")
            print(f"    扫描量 : 全表 {e['collscan_examined']} 条 -> "
                  f"索引 {e['ixscan_examined']} 条")
            print(f"    结果   : {coll_ids}    {agree}")
            assert coll_ids == idx_ids, "部分索引漏记录！"
        else:
            print(f"\n  · {label}")
            print(f"    查询   : {q}")
            print(f"    计划   : COLLSCAN（{plan['reason']}）")
            print(f"    结果   : {coll_ids}")

    # ------------------------------------------------------------------ #
    # 5. 跨过滤条件的更新：边界两侧往返 + 全量对照
    # ------------------------------------------------------------------ #
    hr("5/5  更新跨越过滤条件：同一文档反复进出索引，对照全量结果")
    target = 8
    c.insert({"_id": target, "age": 10, "active": True, "name": "heidi"})
    print(f"  初始：文档 {target} age=10（过滤域外），不在索引中")
    print(f"  索引收录 _id = {sorted(i for _, i in idx._entries)}\n")

    ladder = [
        (17,  "$set", "仍在域外（<18）"),
        (18,  "$set", "跨入：恰好等于边界，满足 >=18"),
        (40,  "$set", "域内移动（rekey）"),
        (None, "$set", "跨出：age 变成显式 null"),
        (25,  "$set", "重新跨入：null -> 真实值"),
    ]
    for age, _op, note in ladder:
        if age is None:
            action = c.update_one(target, {"$set": {"age": None}})
        else:
            action = c.update_one(target, {"$set": {"age": age}})
        c.assert_index_invariants()
        in_index = target in {i for _, i in idx._entries}
        # 全量口径重新计算「该文档是否理应在索引中」
        should_be = idx.included(c._docs[target])
        print(f"  age={str(age):>4}  动作={action:<9} {note}")
        print(f"         索引内={in_index}  按过滤条件应为={should_be}  "
              f"{'✓' if in_index == should_be else '✗'}")
        assert in_index == should_be

    # 删除字段：从真实值变为 MISSING
    action = c.update_one(target, {"$unset": ["age"]})
    c.assert_index_invariants()
    in_index = target in {i for _, i in idx._entries}
    print(f"  $unset age        动作={action:<9} 跨出：真实值 -> 缺字段(MISSING)")
    print(f"         索引内={in_index}  按过滤条件应为=False  {'✓' if not in_index else '✗'}")
    assert not in_index

    # 最终用一个会走索引的查询和一个必须扫描的查询，对照两条路径的完整结果
    print("\n  最终交叉核对：")
    q_indexed = {"age": {"$gte": 18}, "active": True}
    q_scan = {"active": True}
    for q, kind in ((q_indexed, "走索引"), (q_scan, "全表扫描")):
        coll = [d["_id"] for d in c.find(q, use_index=False)]
        plan = c.plan(q)
        line = f"    {kind} {q} -> {coll}（计划: {plan['node']}）"
        if plan["node"] == "IXSCAN":
            ids = [d["_id"] for d in c.find(q, use_index=True)]
            line += f"  索引路径={ids} {'✓' if ids == coll else '✗'}"
            assert ids == coll
        print(line)

    c.assert_index_invariants()
    print("\n全部断言通过：部分索引在任何更新与查询下都没有漏掉或多出记录。")


if __name__ == "__main__":
    main()
