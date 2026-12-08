"""图缓存层（M3 规模化 · PRD 风险 6 / 性能策略「缓存热点子图」）。

**要解决的问题**：图查询延迟在大规模下超标（PRD 风险 6）。
子图/社区/邻域查询在真实场景里**重复度极高** —— 同一批热点节点
（爆款件号、常见故障码）会被反复查询，而图遍历在百万级节点下
是纯 CPU 消耗。缓存是唯一能在不加重算的前提下压延迟的手段。

**为什么缓存键必须含构型与 as_of（PRD 明确点名）**：

    > 「缓存未命中（键是否含构型/批次/as_of）」

这是本模块最关键的设计约束。键**必须**包含：

- ``variant_id`` —— 构型作用域（AUTO-3）。不同构型的子图内容不同，
  混用会得出"X5 的参数适用于 X3"这种**危险**的串构型结论。
- ``as_of`` —— 时效（G-RAG-5）。同一条边在不同日期的有效性不同，
  拿今天的缓存回答"去年 3 月的维修记录"就是**答案错误**。
- ``edge_types`` —— 边类型过滤。带 ``fact`` 过滤与不带的结果不同。
- ``hops`` —— 跳数。1 跳与 3 跳的子图不是同一个东西。

**反模式（本模块刻意规避的）**：

1. **缓存权限判定结果** —— 权限随主体变化。缓存"某边可见"会导致
   A 用户的结果被 B 用户读到。本模块**只缓存图数据，不缓存权限结论**。
2. **缓存答案** —— 答案涉及 LLM 生成、权限、效力裁决、危险判定，
   任何一环变化都会让缓存答案失效。图缓存只缓存**图数据层**。
3. **缓存键省略 ``as_of``** —— 上面已述，这是最危险的一类。

**失效策略**：图数据变更时（文档改版置失效边、增量重建、
社区重建）主动广播失效，避免"改了文档但查询还返回旧子图"。

**降级语义**：缓存后端不可用 → **直连图库**（fail-open on cache,
fail-closed on data）。缓存只影响性能，不影响正确性 —— 缓存故障
不该让查询失败；但图库不可用仍然要失败。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from vnokh.domain.enums import EdgeType
from vnokh.domain.models import GraphEdge, GraphNode, GraphPath

#: 默认 TTL（秒）—— 子图变化频率低于文档本身，但边会置失效，
#: 保留一个短 TTL 作为"失效广播丢失"时的兜底。
DEFAULT_TTL_SECONDS = 300.0

#: 默认最大条目数（内存形态的 LRU 上限）
DEFAULT_MAX_ENTRIES = 2048

#: 会被缓存的查询种类（失效广播按此枚举）
CACHE_KINDS = ("neighbors", "path", "communities", "nodes")


@runtime_checkable
class CacheBackend(Protocol):
    """图缓存后端端口（NFR-8 双态：进程内 ↔ Redis）。

    端口只暴露"按键取 / 按键存 / 按前缀删"三个动作 ——
    缓存语义是实现细节（LRU / TTL / 分布式锁），
    让它泄漏到协议层会导致换实现时调用方全要改。

    **原子性不是硬要求**（与 :class:`RateLimitBackend` 不同）：
    缓存允许"取不到"（miss），允许重建期间短暂不一致。
    真正不可丢的是**失效广播** —— 所以 ``delete_prefix`` 必须是
    "把该前缀下的所有键删掉"，不能只删一个键。
    """

    def get(self, key: str) -> Any | None:
        """按键取值；miss 返回 ``None``。"""
        ...

    def set(self, key: str, value: Any, *, ttl_seconds: float) -> None:
        """写值并设 TTL。"""
        ...

    def delete_prefix(self, prefix: str) -> int:
        """删除某前缀下的**所有**键，返回删除条数。"""
        ...


@dataclass(frozen=True)
class CacheKey:
    """图缓存键。

    **所有影响结果的维度都必须进键** —— 少一个就可能答错。
    """

    kind: str
    """查询种类（``neighbors`` / ``path`` / ``communities`` / ``nodes``）。"""

    seed: str
    """种子标识（节点 id / 路径两端 / 空串）。"""

    hops: int = 1
    """跳数上限（G-RAG-3）。"""

    edge_types: tuple[EdgeType, ...] = ()
    """边类型过滤（``reasoning.allowed_edge_types``）。"""

    variant_id: str | None = None
    """构型作用域（AUTO-3）—— **必含**，否则会串构型。"""

    as_of: dt.date | None = None
    """时效（G-RAG-5）—— **必含**，否则会拿今天的边回答历史问题。"""

    batch: str | None = None
    """批次（PRD 明确点名）—— 批次内子图可能不同。"""

    limit: int | None = None
    """结果条数上限。

    **必须进键**：底层 ``neighbors`` 按 ``limit`` 截断，
    先用 ``limit=10`` 查过再缓存，后来的 ``limit=100`` 会拿到被截断的 10 条 ——
    缓存返回的**条数不对**，调用方以为拿到了完整子图。
    """

    def token(self) -> str:
        """规范化 token（可读 + 稳定）。"""
        types = ",".join(sorted(et.value for et in self.edge_types))
        return "|".join(
            [
                self.kind,
                self.seed,
                f"h{self.hops}",
                f"et:{types}" if types else "et:*",
                f"v:{self.variant_id or '*'}",
                f"as:{self.as_of.isoformat() if self.as_of else '*'}",
                f"b:{self.batch or '*'}",
                f"l:{self.limit if self.limit is not None else '*'}",
            ]
        )


@dataclass
class CacheStats:
    """缓存命中统计。

    ``invalidations`` 计的是**被删除的条目数**；
    广播次数（无论删掉了几个）由 ``broadcasts`` 计。
    两者分开是因为"广播了但缓存本来就是空的"是常态
    （本地形态下缓存条目往往尚未建立）。
    """

    hits: int = 0
    misses: int = 0
    invalidations: int = 0
    stores: int = 0
    errors: int = 0
    broadcasts: int = 0

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return round(self.hits / total, 4) if total else 0.0


class InMemoryGraphCache:
    """进程内图缓存（LRU + TTL）。

    **为什么 TTL 与 LRU 都要**：

    - TTL —— 兜底。失效广播可能丢失（进程重启、Redis 抖动），
      TTL 保证陈旧数据不会无限期存在。
    - LRU —— 内存上限。缓存是**加速器不是存储**，不能吃光内存。
      淘汰最久未用的条目而不是报错。

    **线程安全**：``RLock`` 保护内部字典 —— 图查询在 FastAPI
    的线程池里跑，多线程并发读写同一个缓存是常态。
    """

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._entries: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self._stats = CacheStats()

    # ---------- 后端协议 ----------
    def get(self, key: str) -> Any | None:
        now = dt.datetime.now(dt.UTC).timestamp()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return value

    def set(self, key: str, value: Any, *, ttl_seconds: float) -> None:
        now = dt.datetime.now(dt.UTC).timestamp()
        with self._lock:
            self._entries[key] = (now + ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [k for k in self._entries if k.startswith(prefix)]
            for k in keys:
                self._entries.pop(k, None)
            return len(keys)

    # ---------- 观测 ----------
    @property
    def stats(self) -> CacheStats:
        """后端自身的统计（``GraphCache`` 层另有语义层计数）。"""
        with self._lock:
            return CacheStats(**self._stats.__dict__)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


@dataclass
class GraphCache:
    """图缓存服务 —— 键生成 + 存取 + 失效广播。

    **只缓存图数据层**（子图 / 路径 / 社区 / 节点），不缓存：
    - 权限判定结果（随主体变化）
    - LLM 生成的答案
    - 出口网关结论
    """

    #: 后端端口实现（进程内 / Redis）
    backend: CacheBackend
    #: 默认 TTL（秒）
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    #: 统计
    stats: CacheStats = field(default_factory=CacheStats)
    #: 统计回调（``fn(stats)``）—— 用于把命中/未命中上报到指标系统
    on_stats: Any | None = None

    def key_for(self, key: CacheKey) -> str:
        """生成缓存键（**不含**后端命名空间前缀）。

        前缀由后端自己加（Redis 适配器加 ``vnokh:cache:``）——
        命名空间是后端实现细节，不该泄漏进协议层，
        否则失效广播的 ``delete_prefix`` 在两种后端上语义会不一致。
        """
        digest = hashlib.sha256(key.token().encode("utf-8")).hexdigest()[:16]
        return f"{key.kind}:{digest}"

    # ---------- 子图 ----------
    def get_edges(self, key: CacheKey) -> list[GraphEdge] | None:
        """取子图边；miss 返回 ``None``。"""
        raw = self._safe_get(self.key_for(key))
        if raw is None:
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return [GraphEdge.model_validate(item) for item in raw]

    def set_edges(self, key: CacheKey, edges: list[GraphEdge]) -> None:
        """写子图边。"""
        payload = [e.model_dump(mode="json") for e in edges]
        self._safe_set(self.key_for(key), payload)

    # ---------- 路径 ----------
    def get_path(self, key: CacheKey) -> GraphPath | None:
        """取路径；miss（或找不到路径）返回 ``None``。"""
        raw = self._safe_get(self.key_for(key))
        if raw is None:
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return GraphPath.model_validate(raw)

    def set_path(self, key: CacheKey, path: GraphPath) -> None:
        """写路径。"""
        self._safe_set(self.key_for(key), path.model_dump(mode="json"))

    # ---------- 节点 ----------
    def get_nodes(self, key: CacheKey) -> list[GraphNode] | None:
        """取节点集合；miss 返回 ``None``。"""
        raw = self._safe_get(self.key_for(key))
        if raw is None:
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return [GraphNode.model_validate(item) for item in raw]

    def set_nodes(self, key: CacheKey, nodes: list[GraphNode]) -> None:
        """写节点集合。"""
        payload = [n.model_dump(mode="json") for n in nodes]
        self._safe_set(self.key_for(key), payload)

    # ---------- 失效广播 ----------
    def invalidate_kind(self, kind: str) -> int:
        """按查询种类失效（``neighbors`` / ``path`` / ...）。

        这是**保守失效** —— 一次文档改版会让所有子图缓存作废。
        保守是对的：宁可多失效几次，也不能返回含已失效边的子图。
        """
        prefix = f"{kind}:"
        return self._safe_delete_prefix(prefix)

    def invalidate_doc(self, doc_id: str) -> int:
        """按文档失效。

        **诚实说明**：缓存键里带 ``seed``（节点 id），但**不带 doc_id**
        —— 子图可能跨文档（A→B→C 三跳里 B 属于别的文档）。
        精确按 doc 失效做不到，因此退化为"失效图类缓存"。

        保守做法是安全的：文档改版是低频操作，多失效一次的成本
        远低于"返回含已失效边的陈旧子图"的风险。
        """
        total = 0
        for kind in ("neighbors", "path"):
            total += self.invalidate_kind(kind)
        return total

    def invalidate_all(self) -> int:
        """失效全部图缓存（社区重建 / 手动运维）。"""
        total = 0
        for kind in CACHE_KINDS:
            total += self.invalidate_kind(kind)
        return total

    # ---------- 后端容错 ----------
    def _safe_get(self, key: str) -> Any | None:
        try:
            return self.backend.get(key)
        except Exception:  # noqa: BLE001 —— 缓存故障只降级性能，不影响正确性
            self.stats.errors += 1
            self._notify()
            return None

    def _safe_set(self, key: str, value: Any) -> None:
        try:
            self.backend.set(key, value, ttl_seconds=self.ttl_seconds)
            self.stats.stores += 1
        except Exception:  # noqa: BLE001
            self.stats.errors += 1
        self._notify()

    def _safe_delete_prefix(self, prefix: str) -> int:
        self.stats.broadcasts += 1
        try:
            n = self.backend.delete_prefix(prefix)
            self.stats.invalidations += n
        except Exception:  # noqa: BLE001
            self.stats.errors += 1
            n = 0
        self._notify()
        return n

    def _notify(self) -> None:
        """把统计推给观察者（指标上报）。观察者异常不影响缓存。"""
        if self.on_stats is None:
            return
        try:
            self.on_stats(self.stats)
        except Exception:  # noqa: BLE001
            pass


class CachedGraphStore:
    """带缓存的图库视图 —— 图查询走缓存，写操作直连并广播失效。

    **这是接入点**：把 :class:`~vnokh.ports.protocols.GraphStore` 端口
    包装成缓存视图，业务代码不用改一行。

    **写操作必须广播失效** —— 否则"改了文档但查询还返回旧子图"，
    这比没有缓存更糟（没有缓存只是慢）。
    """

    def __init__(self, inner, cache: GraphCache) -> None:
        self._inner = inner
        self._cache = cache

    @property
    def inner(self):
        """底层图库（写操作与失效广播用）。"""
        return self._inner

    @property
    def cache(self) -> GraphCache:
        return self._cache

    # ---------- 读（走缓存） ----------
    def neighbors(
        self,
        node_id: str,
        *,
        hops: int = 1,
        edge_types=None,
        as_of: dt.date | None = None,
        limit: int = 100,
        variant_id: str | None = None,
        batch: str | None = None,
    ) -> list[GraphEdge]:
        """有界邻域扩展（带缓存）。

        缓存键含 ``hops`` / ``edge_types`` / ``variant_id`` / ``as_of`` /
        ``batch`` / ``limit`` —— 任何一项不同都会得到不同的子图。
        """
        key = CacheKey(
            kind="neighbors",
            seed=node_id,
            hops=hops,
            edge_types=tuple(edge_types or ()),
            variant_id=variant_id,
            as_of=as_of,
            batch=batch,
            limit=limit,
        )
        cached = self._cache.get_edges(key)
        if cached is not None:
            return cached
        edges = self._inner.neighbors(
            node_id,
            hops=hops,
            edge_types=edge_types,
            as_of=as_of,
            limit=limit,
        )
        self._cache.set_edges(key, edges)
        return edges

    def find_path(
        self,
        src: str,
        dst: str,
        *,
        max_hops: int = 3,
        as_of: dt.date | None = None,
        allowed_edge_types=None,
        variant_id: str | None = None,
    ) -> GraphPath | None:
        """BFS 最短路径（带缓存）。

        缓存键含 ``max_hops`` / ``edge_types`` / ``as_of`` / ``variant_id`` ——
        任一项不同都会得到不同的路径。
        """
        key = CacheKey(
            kind="path",
            seed=f"{src}->{dst}",
            hops=max_hops,
            edge_types=tuple(allowed_edge_types or ()),
            as_of=as_of,
            variant_id=variant_id,
        )
        cached = self._cache.get_path(key)
        if cached is not None:
            return cached
        path = self._inner.find_path(
            src,
            dst,
            max_hops=max_hops,
            as_of=as_of,
            allowed_edge_types=allowed_edge_types,
        )
        if path is not None:
            self._cache.set_path(key, path)
        return path

    def get_nodes(self, node_ids) -> list[GraphNode]:
        """批量取节点（**不走缓存** —— 节点详情带权限判定，逐个查更准）。

        节点本身会被边缓存间接覆盖；单独缓存节点收益低、
        失效复杂度高，不做。
        """
        return self._inner.get_nodes(node_ids)

    def get_node(self, node_id: str) -> GraphNode | None:
        return self._inner.get_node(node_id)

    def incident_edges(self, node_id: str) -> list[GraphEdge]:
        return self._inner.incident_edges(node_id)

    def all_edges(self) -> list[GraphEdge]:
        return self._inner.all_edges()

    def all_nodes(self) -> list[GraphNode]:
        return self._inner.all_nodes()

    def search_by_label(self, label, key: str, value: str) -> list[GraphNode]:
        return self._inner.search_by_label(label, key, value)

    def communities(self) -> list[dict]:
        return self._inner.communities()

    def health(self) -> bool:
        return self._inner.health()

    def snapshot(self, path) -> None:
        self._inner.snapshot(path)

    # ---------- 写（直连 + 广播失效） ----------
    def upsert_nodes(self, nodes) -> None:
        self._inner.upsert_nodes(nodes)
        self._cache.invalidate_all()

    def upsert_edges(self, edges) -> None:
        self._inner.upsert_edges(edges)
        self._cache.invalidate_all()

    def set_communities(self, communities: list[dict]) -> None:
        self._inner.set_communities(communities)
        self._cache.invalidate_kind("communities")


__all__ = [
    "CACHE_KINDS",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TTL_SECONDS",
    "CacheBackend",
    "CacheKey",
    "CacheStats",
    "CachedGraphStore",
    "GraphCache",
    "InMemoryGraphCache",
]
