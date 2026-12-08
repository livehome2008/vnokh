"""四路并行召回 + RRF 融合单元测试（FR-6）。"""

from __future__ import annotations

import time

from vnokh.domain.enums import AuthorityRank
from vnokh.domain.models import RetrievalHit
from vnokh.services.retrieval import (
    GRAPH_TIMEOUT_MS,
    HybridRecallConfig,
    HybridRetriever,
    merge_by_authority,
)


def hit(chunk_uid: str, source: str = "vector", score: float = 1.0, rank=None) -> RetrievalHit:
    return RetrievalHit(
        chunk_uid=chunk_uid,
        doc_id="doc-1",
        version=1,
        score=score,
        source=source,
        text=f"text {chunk_uid}",
        authority_rank=rank,
    )


def make_retriever(**overrides) -> HybridRetriever:
    defaults = dict(
        graph_recall=lambda s, a: [],
        vector_recall=lambda q: [],
        bm25_recall=lambda q: [],
        sql_recall=lambda q: [],
    )
    defaults.update(overrides)
    return HybridRetriever(**defaults)


# ---------- 并行扇出 ----------
async def test_all_four_sources_are_called() -> None:
    calls: list[str] = []

    def tracker(name):
        def fn(*args):
            calls.append(name)
            return []
        return fn

    r = make_retriever(
        graph_recall=tracker("graph"),
        vector_recall=tracker("vector"),
        bm25_recall=tracker("bm25"),
        sql_recall=tracker("sql"),
    )
    await r.recall("q", seed_node_ids=["n1"])
    assert set(calls) == {"graph", "vector", "bm25", "sql"}


async def test_per_source_counts_are_reported() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit("c1"), hit("c2")],
        bm25_recall=lambda q: [hit("c3")],
    )
    result = await r.recall("q")
    assert result.per_source["vector"] == 2
    assert result.per_source["bm25"] == 1
    assert result.per_source["graph"] == 0


# ---------- RRF 融合 ----------
async def test_rrf_scores_multi_source_hits_higher() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit("c1", "vector")],
        bm25_recall=lambda q: [hit("c1", "bm25")],
        sql_recall=lambda q: [hit("c2", "sql")],
    )
    result = await r.recall("q")
    assert result.hits[0].chunk_uid == "c1"
    assert result.hits[0].score > result.hits[1].score


async def test_rrf_deduplicates_by_chunk_uid() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit("c1", "vector")],
        bm25_recall=lambda q: [hit("c1", "bm25")],
    )
    result = await r.recall("q")
    assert len(result.hits) == 1


async def test_top_k_is_respected() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit(f"c{i}") for i in range(50)],
        config=HybridRecallConfig(top_k=5),
    )
    result = await r.recall("q")
    assert len(result.hits) == 5


async def test_min_score_filters_weak_hits() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit("c1")],
        config=HybridRecallConfig(min_score=10.0),
    )
    result = await r.recall("q")
    assert result.hits == []


# ---------- 代表性命中选取（效力优先） ----------
async def test_representative_prefers_highest_authority_rank() -> None:
    r = make_retriever(
        vector_recall=lambda q: [hit("c1", "vector", rank=AuthorityRank.EXPERIENCE)],
        bm25_recall=lambda q: [hit("c1", "bm25", rank=AuthorityRank.LAW)],
    )
    result = await r.recall("q")
    assert result.hits[0].authority_rank is AuthorityRank.LAW


async def test_representative_prefers_hit_with_provenance() -> None:
    from vnokh.domain.models import Provenance

    with_prov = hit("c1", "vector")
    with_prov.provenance = Provenance(
        src_doc_id="d", src_version=1, chunk_uid="c1", extraction_method="llm", confidence=0.9
    )
    without_prov = hit("c1", "bm25")
    r = make_retriever(
        vector_recall=lambda q: [without_prov],
        bm25_recall=lambda q: [with_prov],
    )
    result = await r.recall("q")
    assert result.hits[0].provenance is not None


# ---------- 图路超时熔断（NFR-1） ----------
async def test_graph_timeout_degrades_with_notice() -> None:
    def slow(seed_ids, as_of):
        time.sleep(GRAPH_TIMEOUT_MS / 1000 + 0.3)
        return [hit("c-graph", "graph")]

    r = make_retriever(graph_recall=slow, vector_recall=lambda q: [hit("c1")])
    result = await r.recall("q", seed_node_ids=["n1"])
    assert result.degraded is True
    assert "降级" in (result.degrade_reason or "")
    assert result.hits  # 纯向量链路仍然有结果


async def test_graph_failure_degrades() -> None:
    def boom(seed_ids, as_of):
        raise RuntimeError("neo4j down")

    r = make_retriever(graph_recall=boom, vector_recall=lambda q: [hit("c1")])
    result = await r.recall("q", seed_node_ids=["n1"])
    assert result.degraded is True
    assert result.hits


async def test_no_seed_nodes_skips_graph_lane() -> None:
    called = []

    def graph(seed_ids, as_of):
        called.append(1)
        return []

    r = make_retriever(graph_recall=graph)
    result = await r.recall("q")
    assert called == []
    assert result.degraded is False


# ---------- 单路异常不影响整体 ----------
async def test_vector_failure_does_not_break_other_lanes() -> None:
    def boom(q):
        raise RuntimeError("vector down")

    r = make_retriever(vector_recall=boom, bm25_recall=lambda q: [hit("c1", "bm25")])
    result = await r.recall("q")
    assert result.hits
    assert result.hits[0].chunk_uid == "c1"


# ---------- 效力归并 ----------
def test_merge_by_authority_sorts_highest_first() -> None:
    hits = [
        hit("c1", rank=AuthorityRank.EXPERIENCE),
        hit("c2", rank=AuthorityRank.LAW),
        hit("c3", rank=AuthorityRank.OEM_REPAIR_MANUAL),
    ]
    merged = merge_by_authority(hits)
    assert [h.chunk_uid for h in merged] == ["c2", "c3", "c1"]


def test_merge_by_authority_handles_none_rank() -> None:
    hits = [hit("c1"), hit("c2", rank=AuthorityRank.LAW)]
    merged = merge_by_authority(hits)
    assert merged[0].chunk_uid == "c2"


# ---------- 延迟可观测 ----------
async def test_latencies_are_reported() -> None:
    r = make_retriever(vector_recall=lambda q: [hit("c1")])
    result = await r.recall("q")
    assert set(result.latencies) == {"graph", "vector", "bm25", "sql"}
    assert result.latencies["vector"] >= 0
