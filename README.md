# 文档数据库的部分索引（Partial Index）

一个从零实现的迷你内存文档数据库，核心是**部分索引**：只有满足过滤条件
（filter predicate）的文档才会进入索引。项目刻意把三件事讲清楚：

1. **缺字段与显式 `null` 可区分**——「字段不存在」是独立于 `null` 的值 `MISSING`；
2. **计划器什么时候能用索引、什么时候必须全表扫描**——由可靠的「查询蕴含过滤
   条件」判定决定，拿不准就扫描；
3. **更新跨越过滤条件边界时索引正确维护**，并用双执行路径交叉核对，保证计划器
   不会因为用了索引而漏掉任何记录。

## 运行

```bash
python3 demo.py                       # 端到端演示（推荐先看这个）
python3 -m unittest discover -s tests # 38 个单元/属性测试
```

无第三方依赖，仅用标准库（Python 3.10+，开发环境为 3.11）。

## 目录结构

```
partial_index/
  values.py      # MISSING/DELETE 哨兵、点路径取值、索引键全序编码、后继键
  predicate.py   # 谓词树：解析、文档匹配、entails 蕴含判定、矛盾检测
  index.py       # PartialIndex：有序条目、范围推导、增删改维护
  collection.py  # Collection：CRUD、计划器、IXSCAN/COLLSCAN 两条执行路径
tests/
  test_semantics.py  # MISSING vs null、操作符补集、索引维护
  test_planner.py    # 蕴含判定边界、端到端计划与双路径一致性
  test_fuzz.py       # 400 轮随机写 + 随机查询的不变量/健全性测试
demo.py             # 五段式端到端演示
```

## 1. 缺字段（MISSING）与显式 null 的区分

`MISSING` 是一个独立哨兵，与 Python 的 `None`（即 JSON `null`）永远不相等：

| 操作 | 显式 `null` | 字段缺失 MISSING |
|---|---|---|
| `{field: null}` / `$eq: null` | 命中 | 不命中 |
| `$exists: false` | 不命中 | 命中 |
| `$ne: v`（`$eq` 的严格补集） | 取决于 v | **命中** |
| `$gt/$gte/$lt/$lte` | 按跨类型次序比较 | 一律不命中 |
| `$type: "null"` / `"missing"` | 前者命中 | 后者命中 |

跨类型比较与索引排序共用同一份类型次序（`values.TYPE_ORDER`）：

```
missing < null < bool < number < string < object < array
```

同类型再按值排序，因此比较操作符的语义和索引键顺序不会产生分歧。

## 2. 计划器：能用索引 vs 必须扫描

部分索引只收录满足过滤条件 F 的文档。对查询 Q，只有当

```
∀ doc:  match(doc, Q) ⇒ match(doc, F)      （Q 蕴含 F，entails(Q, F)）
```

成立时，Q 的所有答案才都在索引里，才能走 `IXSCAN`；否则索引里可能缺文档，
必须 `COLLSCAN`。`predicate.entails` 是一个**可靠（sound）但保守**的证明器：

- 返回 `True` 必有依据（等值钉死、范围收紧、`$in` 子集、`$type` 蕴含、合取/析取
  结构规则、查询自身矛盾导致的空结果）；
- 证明不了一律返回 `False`。宁可多扫描，绝不漏记录。

典型判定（过滤条件 `age >= 18`）：

| 查询 | 计划 | 原因 |
|---|---|---|
| `age >= 21, active=true` | IXSCAN | 更紧的范围，且完整保证了 F 的每一项 |
| `age = 25`（值在域内） | IXSCAN | 等值结果全在 F 内 |
| `age >= 18`（F 还要求 active） | **COLLSCAN** | 只保证了过滤条件的一部分 |
| `active = true` | **COLLSCAN** | 完全没约束 age |
| `age != 25` | **COLLSCAN** | 补集会命中缺字段/域外文档 |
| `age = null` / `$exists:false` | **COLLSCAN** | 这些文档真实存在但不在索引中 |
| `age >= 30 且 age <= 10` | IXSCAN | 查询自身矛盾，结果为空，用索引安全 |

注意一个易混点：查询与过滤「合起来矛盾」（如 `age=5` 对 `age>=18`）**不等于**
查询自身矛盾——5 岁的文档真实存在，只是不在索引里，这种情况必须扫描，否则索引
路径会返回空而漏掉它们。只有**查询自身**矛盾（答案集为空）才安全地蕴含任意 F。

IXSCAN 内部仍会对候选文档再跑一次**完整查询谓词**（残余过滤），所以索引的键范围
推导只负责「缩小候选」，放宽边界只会多读、不会读错。

## 3. 跨越过滤条件的更新

`PartialIndex.update` 按「旧文档是否在索引 / 新文档是否在索引」分四种动作维护：

| 旧 \ 新 | 在索引 | 不在索引 |
|---|---|---|
| **在索引** | `stay` / `rekey`（键变了就重排） | `leave`（移出） |
| **不在索引** | `enter`（移入） | `untracked` |

真实值 → `null`、真实值 → 缺字段（`$unset`）都会触发 `leave`；反向更新触发
`enter`。每次写操作后 `assert_index_invariants()` 都会校验：

```
索引收录集合 == 全量文档中满足过滤条件的集合，且条目有序、无重复
```

`cross_check` 则对同一条查询分别走全表与索引，断言两条路径返回的 `_id` 序列完全
一致。fuzz 测试在数百轮随机增删改和随机查询下持续验证这两个不变量。

## 支持的操作符

字段级：`$eq $ne $gt $gte $lt $lte $in $nin $exists $type $not`
逻辑级：`$and $or`；更新：`$set`（含点路径）、`$unset`、整文档 `replace_one`。
