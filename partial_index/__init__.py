"""一个带部分索引（partial index）的迷你文档数据库。

模块划分：
- values:    值域基础 —— MISSING 哨兵、点路径取值、索引键的全序编码
- predicate: 谓词树 —— 解析、文档匹配、查询蕴含过滤条件的可靠判定
- index:     部分索引 —— 有序结构、范围推导、增删改维护
- collection:集合 —— 文档 CRUD、查询计划器（IXSCAN / COLLSCAN）与执行
"""

from .values import MISSING, DELETE, get_path, index_key, type_name
from .predicate import parse, match, entails
from .index import PartialIndex
from .collection import Collection

__all__ = [
    "MISSING",
    "DELETE",
    "get_path",
    "index_key",
    "type_name",
    "parse",
    "match",
    "entails",
    "PartialIndex",
    "Collection",
]
