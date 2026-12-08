"""图缓存单元测试（M3 / PRD 风险 6）。

**重点测三件事**：

1. **缓存键必须区分构型 / as_of / edge_types / hops** ——
   漏一个就会串构型或答错时效。这是最危险的一类 bug。
2. **写操作必须广播失效** —— 否则"改了文档仍返回旧子图"，
   比没有缓存更糟。
3. **缓存后端故障只降级性能，不影响正确性** ——
   缓存挂了应该变慢，不是变错。
"""

from __future__ import annotations

import datetime as dt

import pytest

from vnokh.adapters.graph_store import InMemoryGraphStore
from vnokh.domain.enums import EdgeType, NodeType
from vnokh.domain.models import GraphEdge, GraphNode
from vnokh.services.cache import (
    CachedGraphStore,
    CacheKey,
    GraphCache,
    InMemoryGraphCache,
)

# ---------- 测试夹具 ----------

def _node(node_id: str, **props) -> GraphNode:
    return GraphNode(
        node_id=node_id,
        node_type=NodeType.PART,
        name=node_id,
        label=node_id,
        props=dict(props),
    )


def _edge(edge_id: str, src: str, dst: str, **kw) -> GraphEdge:
    from vnokh.domain.enums import ExtractionMethod
    from vnokh.domain.models import Provenance

    return GraphEdge(
        edge_id=edge_id,
        src_node=src,
        dst_node=dst,
        relation="APPLIES_TO",
        edge_type=kw.get("edge_type", EdgeType.FACT),
        confidence=kw.get("confidence", 0.9),
        valid_from=kw.get("valid_from", dt.date(2026, 1, 1)),
        provenance=Provenance(
            src_doc_id=kw.get("doc_id", "doc-1"),
            src_version=1,
            chunk_uid=kw.get("chunk_uid", "c-1"),
            extraction_method=ExtractionMethod.RULE,
            confidence=kw.get("confidence", 0.9),
        ),
    )


def _store_with_chain() -> InMemoryGraphStore:
    store = InMemoryGraphStore()
    store.upsert_nodes([_node("n1"), _node("n2"), _node("n3")])
    store.upsert_edges(
        [
            _edge("e1", "n1", "n2"),
            _edge("e2", "n2", "n3"),
        ]
    )
    return store


# ---------- 缓存键 ----------

def test_cache_key_distinguishes_variant() -> None:
    """构型必须进键（AUTO-3）—— 否则 X3 的子图会命中 X5 的缓存。"""
    base = CacheKey(kind="neighbors", seed="n1", hops=2)
    x3 = CacheKey(kind="neighbors", seed="n1", hops=2, variant_id="X3")
    x5 = CacheKey(kind="neighbors", seed="n1", hops=2, variant_id="X5")
    assert base.token() != x3.token()
    assert x3.token() != x5.token()


def test_cache_key_distinguishes_as_of() -> None:
    """时效必须进键（G-RAG-5）—— 否则拿今天的边回答历史问题。"""
    d1 = CacheKey(kind="neighbors", seed="n1", as_of=dt.date(2026, 1, 1))
    d2 = CacheKey(kind="neighbors", seed="n1", as_of=dt.date(2026, 6, 1))
    assert d1.token() != d2.token()


def test_cache_key_distinguishes_hops_and_edge_types() -> None:
    """跳数与边类型过滤必须进键 —— 1 跳与 3 跳不是同一个子图。"""
    h1 = CacheKey(kind="neighbors", seed="n1", hops=1)
    h3 = CacheKey(kind="neighbors", seed="n1", hops=3)
    fact = CacheKey(kind="neighbors", seed="n1", edge_types=(EdgeType.FACT,))
    inf = CacheKey(kind="neighbors", seed="n1", edge_types=(EdgeType.INFERRED,))
    assert h1.token() != h3.token()
    assert fact.token() != inf.token()


def test_cache_key_distinguishes_batch() -> None:
    """批次必须进键（PRD 明确点名）。"""
    b1 = CacheKey(kind="neighbors", seed="n1", batch="B-01")
    b2 = CacheKey(kind="neighbors", seed="n1", batch="B-02")
    assert b1.token() != b2.token()


def test_cache_key_is_stable_and_readable() -> None:
    """同输入 → 同 token（可读，便于排查）。"""
    k = CacheKey(
        kind="neighbors",
        seed="n1",
        hops=2,
        edge_types=(EdgeType.FACT, EdgeType.TEMPORAL),
        variant_id="X5",
        as_of=dt.date(2026, 1, 1),
    )
    assert k.token() == CacheKey(
        kind="neighbors",
        seed="n1",
        hops=2,
        edge_types=(EdgeType.TEMPORAL, EdgeType.FACT),
        variant_id="X5",
        as_of=dt.date(2026, 1, 1),
    ).token()
    assert "X5" in k.token()
    assert "2026-01-01" in k.token()


# ---------- 内存后端 ----------

def test_in_memory_cache_roundtrip() -> None:
    cache = InMemoryGraphCache()
    cache.set("k", {"a": 1}, ttl_seconds=60)
    assert cache.get("k") == {"a": 1}


def test_in_memory_cache_expires() -> None:
    """TTL 兜底 —— 失效广播丢失时陈旧数据不会无限期存在。"""
    cache = InMemoryGraphCache()
    cache.set("k", "v", ttl_seconds=-1)
    assert cache.get("k") is None


def test_in_memory_cache_evicts_lru() -> None:
    """LRU 上限 —— 缓存是加速器不是存储，不能吃光内存。"""
    cache = InMemoryGraphCache(max_entries=2)
    cache.set("a", 1, ttl_seconds=60)
    cache.set("b", 2, ttl_seconds=60)
    cache.get("a")  # a 变最近使用
    cache.set("c", 3, ttl_seconds=60)
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3


def test_in_memory_cache_delete_prefix() -> None:
    cache = InMemoryGraphCache()
    cache.set("pre:a", 1, ttl_seconds=60)
    cache.set("pre:b", 2, ttl_seconds=60)
    cache.set("other", 3, ttl_seconds=60)
    assert cache.delete_prefix("pre:") == 2
    assert cache.get("other") == 3


def test_in_memory_cache_is_thread_safe() -> None:
    """并发读写不崩（FastAPI 线程池里跑）。"""
    import threading

    cache = InMemoryGraphCache()
    errors: list[Exception] = []

    def worker() -> None:
        try:
            for i in range(200):
                cache.set(f"k{i}", i, ttl_seconds=60)
                cache.get(f"k{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors


# ---------- GraphCache 语义层 ----------

def test_graph_cache_counts_hits_and_misses() -> None:
    cache = GraphCache(backend=InMemoryGraphCache())
    key = CacheKey(kind="neighbors", seed="n1")
    cache.set_edges(key, [_edge("e1", "n1", "n2")])
    assert cache.get_edges(key) is not None
    assert cache.stats.hits == 1
    assert cache.get_edges(CacheKey(kind="neighbors", seed="nX")) is None
    assert cache.stats.misses == 1


def test_graph_cache_survives_backend_failure() -> None:
    """缓存后端故障 → 降级为 miss（性能降级，不是正确性故障）。"""

    class BrokenBackend:
        def get(self, key):
            raise RuntimeError("redis down")

        def set(self, key, value, *, ttl_seconds):
            raise RuntimeError("redis down")

        def delete_prefix(self, prefix):
            raise RuntimeError("redis down")

    cache = GraphCache(backend=BrokenBackend())
    key = CacheKey(kind="neighbors", seed="n1")
    assert cache.get_edges(key) is None
    cache.set_edges(key, [_edge("e1", "n1", "n2")])
    assert cache.stats.errors >= 2
    assert cache.get_edges(key) is None


def test_graph_cache_invalidate_kind_only_touches_that_kind() -> None:
    cache = GraphCache(backend=InMemoryGraphCache())
    neighbors = CacheKey(kind="neighbors", seed="n1")
    path = CacheKey(kind="path", seed="n1->n2")
    cache.set_edges(neighbors, [_edge("e1", "n1", "n2")])
    cache.invalidate_kind("neighbors")
    assert cache.get_edges(neighbors) is None
    # path 类的条目不受 neighbors 失效影响
    assert cache.get_path(path) is None  # 未写入过 → 仍是 miss
    assert cache.stats.hits == 0


def test_graph_cache_invalidate_all() -> None:
    cache = GraphCache(backend=InMemoryGraphCache())
    key = CacheKey(kind="neighbors", seed="n1")
    cache.set_edges(key, [_edge("e1", "n1", "n2")])
    cache.invalidate_all()
    assert cache.get_edges(key) is None


# ---------- CachedGraphStore ----------

def test_cache_key_distinguishes_limit() -> None:
    """``limit`` 必须进键 —— 否则被截断的子图会污染后续查询。"""
    small = CacheKey(kind="neighbors", seed="n1", limit=10)
    large = CacheKey(kind="neighbors", seed="n1", limit=100)
    assert small.token() != large.token()


def test_cached_store_respects_limit_per_key() -> None:
    """不同 ``limit`` → 不同条目 → 条数不被串。"""
    inner = _store_with_chain()
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)
    small = store.neighbors("n1", hops=2, limit=1)
    large = store.neighbors("n1", hops=2, limit=100)
    assert len(small) == 1
    assert len(large) == 2


def test_cached_store_serves_second_query_from_cache() -> None:
    """第二次查询不再打底层图库。"""
    inner = _store_with_chain()
    calls = {"n": 0}
    original = inner.neighbors

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    inner.neighbors = counting  # type: ignore[method-assign]
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)

    a = store.neighbors("n1", hops=2)
    b = store.neighbors("n1", hops=2)
    assert len(a) == len(b) == 2
    assert calls["n"] == 1  # 第二次命中缓存


def test_cached_store_different_variant_is_a_different_entry() -> None:
    """构型不同 → 不同缓存条目（不能串构型）。"""
    inner = _store_with_chain()
    calls = {"n": 0}
    original = inner.neighbors

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    inner.neighbors = counting  # type: ignore[method-assign]
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)

    store.neighbors("n1", hops=2, variant_id="X3")
    store.neighbors("n1", hops=2, variant_id="X5")
    assert calls["n"] == 2


def test_cached_store_as_of_is_part_of_key() -> None:
    """as_of 不同 → 不同条目（时效不能混）。"""
    inner = _store_with_chain()
    calls = {"n": 0}
    original = inner.neighbors

    def counting(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    inner.neighbors = counting  # type: ignore[method-assign]
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)

    store.neighbors("n1", hops=2, as_of=dt.date(2026, 1, 1))
    store.neighbors("n1", hops=2, as_of=dt.date(2026, 6, 1))
    assert calls["n"] == 2


def test_cached_store_write_broadcasts_invalidation() -> None:
    """写操作必须广播失效 —— 否则改了文档仍返回旧子图。"""
    inner = _store_with_chain()
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)

    store.neighbors("n1", hops=2)
    assert cache.get_edges(CacheKey(kind="neighbors", seed="n1", hops=2, limit=100)) is not None

    store.upsert_edges([_edge("e3", "n1", "n3")])
    assert cache.get_edges(CacheKey(kind="neighbors", seed="n1", hops=2, limit=100)) is None


def test_cached_store_write_updates_inner() -> None:
    inner = _store_with_chain()
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)
    store.upsert_nodes([_node("n9")])
    assert inner.get_node("n9") is not None
    store.upsert_edges([_edge("e9", "n1", "n9")])
    assert any(e.edge_id == "e9" for e in inner.all_edges())


def test_cached_store_path_is_cached() -> None:
    inner = _store_with_chain()
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)

    p1 = store.find_path("n1", "n3", max_hops=3)
    assert p1 is not None
    p2 = store.find_path("n1", "n3", max_hops=3)
    assert p2 is not None
    assert p2.nodes == p1.nodes


def test_cached_store_delegates_reads() -> None:
    inner = _store_with_chain()
    cache = GraphCache(backend=InMemoryGraphCache())
    store = CachedGraphStore(inner, cache)
    assert store.get_node("n1") is not None
    assert len(store.all_nodes()) == 3
    assert len(store.all_edges()) == 2
    assert store.health() is True
    assert len(store.incident_edges("n1")) == 1


# ---------- 装配层 ----------

def test_assembly_exposes_graph_cache_provider() -> None:
    """装配层读 ``graph_cache.provider``（未实现的 provider 启动即失败）。"""
    from vnokh.config import AppConfig
    from vnokh.services.assembly import (
        IMPLEMENTED_PROVIDERS,
        ProviderDispatcher,
        build_graph_cache_backend,
    )

    assert "graph_cache" in IMPLEMENTED_PROVIDERS
    assert {"memory", "redis"} <= IMPLEMENTED_PROVIDERS["graph_cache"]

    config = AppConfig(profile="local", raw={"graph_cache": {"provider": "memory"}})
    dispatcher = ProviderDispatcher(config)
    assert dispatcher.resolve("graph_cache").resolved == "memory"
    backend = build_graph_cache_backend(config, "memory")
    assert isinstance(backend, InMemoryGraphCache)


def test_assembly_rejects_unknown_graph_cache_provider() -> None:
    from vnokh.config import AppConfig, ConfigError
    from vnokh.services.assembly import ProviderDispatcher

    config = AppConfig(profile="local", raw={"graph_cache": {"provider": "memcached"}})
    with pytest.raises(ConfigError):
        ProviderDispatcher(config).resolve("graph_cache")


def test_redis_graph_cache_requires_url() -> None:
    from vnokh.config import AppConfig, ConfigError
    from vnokh.services.assembly import build_graph_cache_backend

    config = AppConfig(profile="local", raw={"graph_cache": {"provider": "redis"}})
    with pytest.raises(ConfigError):
        build_graph_cache_backend(config, "redis")
