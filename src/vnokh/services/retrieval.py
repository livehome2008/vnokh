"""四路并行召回 + RRF 融合 + 效力归并（FR-6）。

四路并行：
1. 图子图召回（实体链接 → 邻域扩展）
2. 向量召回
3. BM25（码值/件号精确路）
4. 结构化 SQL/图查询（模板化，只读）

融合：RRF（Reciprocal Rank Fusion）+ 去重 + 效力归并 + 阈值过滤。
并行扇出取最慢；图检索 300ms 超时熔断 → 降级纯向量链路并标注"关联查询降级"。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from vnokh.domain.enums import EdgeType
from vnokh.domain.models import RetrievalHit
from vnokh.ports.protocols import Reranker

#: RRF 平滑常数（标准取值 60）
RRF_K = 60
#: 图检索超时熔断（NFR-1：300ms）
GRAPH_TIMEOUT_MS = 300
#: 融合后保留数量
DEFAULT_TOP_K = 20

#: 可单跑对比的召回源（FR-10 召回测试台）
_SINGLE_SOURCES: tuple[str, ...] = ("graph", "vector", "bm25", "sql")


def _accepts_variant_id(fn: Callable) -> bool:
    """探测图谱召回回调是否接受第 3 个参数 ``variant_id``。

    **为什么需要探测**：图缓存键必须含构型（AUTO-3），但回调签名
    从两参扩到三参是**破坏性变更** —— 既有集成方（测试、外部脚本）
    仍写两参。硬传三参会 ``TypeError`` 把整个图召回降级掉，
    反而丢掉了应有的命中。

    探测用 ``inspect.signature``；签名不可读（部分 C 扩展）时
    保守假设**不**接受（走两参路径）。
    """
    import inspect

    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    # 有 **kwargs 或足够的位置参数 → 接受
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 3


@dataclass
class RecallResult:
    """召回结果。"""

    hits: list[RetrievalHit] = field(default_factory=list)
    #: 各路命中数（可观测性）
    per_source: dict[str, int] = field(default_factory=dict)
    #: 是否降级（图谱不可用/超时）
    degraded: bool = False
    degrade_reason: str | None = None
    #: 各路耗时（ms）
    latencies: dict[str, float] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.hits)


@dataclass
class HybridRecallConfig:
    top_k: int = DEFAULT_TOP_K
    #: 融合前的单路保留数
    per_source_k: int = 50
    #: 最低融合得分
    min_score: float = 0.0
    #: 检索时间点（G-RAG-5）
    as_of: dt.date | None = None
    #: 参与融合的边型
    allowed_edge_types: tuple[EdgeType, ...] = (
        EdgeType.FACT,
        EdgeType.TEMPORAL,
        EdgeType.INFERRED,
    )


class HybridRetriever:
    """图 + 向量 + BM25 + SQL 四路并行召回器。

    **重排（TA-8）**：融合后可选地过一道 reranker。
    重排器是**可选**的（``reranker=None`` 时跳过）——
    RRF 融合本身已按"多路一致"给了加权，重排主要提升的是"单路强相关"的精度。
    重排**失败不阻断**：降级为保留 RRF 顺序，并在结果里标注降级 ——
    重排是精度优化，不该让它把召回变成硬失败。
    """

    def __init__(
        self,
        *,
        graph_recall: Callable[[Sequence[str], dt.date | None, str | None], list[RetrievalHit]],
        vector_recall: Callable[[str], list[RetrievalHit]],
        bm25_recall: Callable[[str], list[RetrievalHit]],
        sql_recall: Callable[[str], list[RetrievalHit]],
        config: HybridRecallConfig | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        self._graph = graph_recall
        self._vector = vector_recall
        self._bm25 = bm25_recall
        self._sql = sql_recall
        self._config = config or HybridRecallConfig()
        self._reranker = reranker
        #: 图谱召回回调是否接受 ``variant_id``（第 3 个位置参数）。
        #: 兼容**两参**回调（既有测试与外部集成写法）——
        #: 构型作用域靠变体过滤层兜底，但缓存键会退化（见 ``recall``）。
        self._graph_takes_variant = _accepts_variant_id(graph_recall)

    @property
    def config(self) -> HybridRecallConfig:
        return self._config

    async def recall(
        self,
        query: str,
        *,
        seed_node_ids: Sequence[str] = (),
        variant_id: str | None = None,
    ) -> RecallResult:
        """并行扇出，取最慢（PRD 6.4 时序图）。

        ``variant_id`` 会传给图谱召回 —— 图缓存键必须含构型（AUTO-3），
        否则 X3 的子图会命中 X5 的缓存。
        """
        cfg = self._config
        results = await asyncio.gather(
            self._run_graph(seed_node_ids, cfg.as_of, variant_id),
            self._run_vector(query),
            self._run_bm25(query),
            self._run_sql(query),
            return_exceptions=True,
        )

        source_names = ("graph", "vector", "bm25", "sql")
        per_source: dict[str, int] = {}
        latencies: dict[str, float] = {}
        all_hits: list[RetrievalHit] = []
        degraded = False
        degrade_reason: str | None = None

        for name, result in zip(source_names, results, strict=True):
            if isinstance(result, BaseException):
                latencies[name] = 0.0
                if name == "graph":
                    degraded = True
                    degrade_reason = f"图谱召回失败：{type(result).__name__}"
                continue
            hits, elapsed_ms, was_degraded, reason = result
            latencies[name] = elapsed_ms
            per_source[name] = len(hits)
            all_hits.extend(hits)
            if was_degraded:
                degraded = True
                degrade_reason = degrade_reason or reason

        fused = self._rrf_fuse(all_hits, cfg.per_source_k, cfg.min_score)[: cfg.top_k]
        fused, rerank_degraded = self._rerank(query, fused)
        if rerank_degraded:
            degraded = True
            degrade_reason = degrade_reason or "重排降级（保留 RRF 融合顺序）"
        return RecallResult(
            hits=fused,
            per_source=per_source,
            degraded=degraded,
            degrade_reason=degrade_reason,
            latencies=latencies,
        )

    # ---------- 重排 ----------
    def _rerank(
        self, query: str, hits: list[RetrievalHit]
    ) -> tuple[list[RetrievalHit], bool]:
        """过一道 reranker；失败则保留原顺序并标注降级。

        **为什么降级而不是抛错**：重排是精度优化，不是正确性依赖。
        重排服务挂了应该让用户拿到"稍微差一点的答案"，
        而不是"整个查询失败"。
        """
        if self._reranker is None or not hits:
            return hits, False
        try:
            order = self._reranker.rerank(query, [h.text or "" for h in hits], top_k=len(hits))
        except Exception:
            return hits, True
        if not order:
            return hits, True
        try:
            reranked = [hits[i] for i in order if 0 <= i < len(hits)]
        except (IndexError, TypeError):
            return hits, True
        # 重排可能漏掉部分候选 —— 补回尾部，保持召回集合不缩水
        seen = {id(h) for h in reranked}
        for h in hits:
            if id(h) not in seen:
                reranked.append(h)
        return reranked, False

    # ---------- 各路执行 ----------
    async def _run_graph(
        self,
        seed_node_ids: Sequence[str],
        as_of: dt.date | None,
        variant_id: str | None = None,
    ) -> tuple[list[RetrievalHit], float, bool, str | None]:
        if not seed_node_ids:
            return [], 0.0, False, None
        start = time.perf_counter()
        try:
            if self._graph_takes_variant:
                hits = await asyncio.wait_for(
                    asyncio.to_thread(self._graph, seed_node_ids, as_of, variant_id),
                    timeout=GRAPH_TIMEOUT_MS / 1000,
                )
            else:
                hits = await asyncio.wait_for(
                    asyncio.to_thread(self._graph, seed_node_ids, as_of),
                    timeout=GRAPH_TIMEOUT_MS / 1000,
                )
        except TimeoutError:
            elapsed = (time.perf_counter() - start) * 1000
            return [], elapsed, True, "关联查询降级（图检索超时熔断）"
        except Exception:
            elapsed = (time.perf_counter() - start) * 1000
            return [], elapsed, True, "关联查询降级（图谱服务不可用）"
        elapsed = (time.perf_counter() - start) * 1000
        return list(hits), elapsed, False, None

    async def _run_vector(self, query: str) -> tuple[list[RetrievalHit], float, bool, str | None]:
        start = time.perf_counter()
        try:
            hits = await asyncio.to_thread(self._vector, query)
        except Exception:
            return [], (time.perf_counter() - start) * 1000, False, None
        return list(hits), (time.perf_counter() - start) * 1000, False, None

    async def _run_bm25(self, query: str) -> tuple[list[RetrievalHit], float, bool, str | None]:
        start = time.perf_counter()
        try:
            hits = await asyncio.to_thread(self._bm25, query)
        except Exception:
            return [], (time.perf_counter() - start) * 1000, False, None
        return list(hits), (time.perf_counter() - start) * 1000, False, None

    async def _run_sql(self, query: str) -> tuple[list[RetrievalHit], float, bool, str | None]:
        start = time.perf_counter()
        try:
            hits = await asyncio.to_thread(self._sql, query)
        except Exception:
            return [], (time.perf_counter() - start) * 1000, False, None
        return list(hits), (time.perf_counter() - start) * 1000, False, None

    # ---------- 单路召回（FR-10 召回测试台）----------
    async def recall_single(
        self,
        source: str,
        query: str,
        *,
        seed_node_ids: Sequence[str] = (),
        variant_id: str | None = None,
    ) -> RecallResult:
        """**只跑一路**召回（不融合、不重排）。

        FR-10 召回测试台的核心能力：向量 / BM25 / 图 / SQL / 混合
        五种模式**单跑对比** —— 只看融合结果看不出"是哪一路贡献的"，
        必须能单独跑每一路。

        与 :meth:`recall` 的区别：
        - 混合模式走完整 RRF 融合 + 重排（与线上完全一致）；
        - 其余四路只做单路召回 + 可选重排，**不融合**。

        失败**不抛错** —— 降级为空结果并标注原因，
        这样测试台能同时看到"这一路不可用"和"这一路没命中"。
        """
        src = source.strip().lower()
        if src not in _SINGLE_SOURCES and src != "hybrid":
            raise ValueError(f"未知召回模式：{source}")

        if src == "hybrid":
            return await self.recall(
                query, seed_node_ids=seed_node_ids, variant_id=variant_id
            )

        runner = {
            "graph": lambda: self._run_graph(seed_node_ids, self._config.as_of, variant_id),
            "vector": lambda: self._run_vector(query),
            "bm25": lambda: self._run_bm25(query),
            "sql": lambda: self._run_sql(query),
        }[src]

        hits, elapsed_ms, degraded, reason = await runner()
        return RecallResult(
            hits=list(hits),
            per_source={src: len(hits)},
            degraded=degraded,
            degrade_reason=reason,
            latencies={src: elapsed_ms},
        )

    # ---------- RRF 融合 ----------
    @staticmethod
    def _rrf_fuse(
        hits: Sequence[RetrievalHit],
        per_source_k: int,
        min_score: float,
    ) -> list[RetrievalHit]:
        """Reciprocal Rank Fusion。

        同一 ``chunk_uid`` 出现在多路时得分累加（多路一致 → 置信更高）。
        """
        grouped: dict[str, list[RetrievalHit]] = {}
        order: list[str] = []
        for hit in hits:
            key = hit.chunk_uid
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(hit)

        fused: list[RetrievalHit] = []
        for key in order:
            group = grouped[key]
            score = sum(1.0 / (RRF_K + rank) for rank in range(1, len(group) + 1))
            if score < min_score:
                continue
            representative = HybridRetriever._pick_representative(group)
            fused.append(representative.model_copy(update={"score": round(score, 6)}))

        fused.sort(key=lambda h: -h.score)
        return fused

    @staticmethod
    def _pick_representative(group: list[RetrievalHit]) -> RetrievalHit:
        """同 chunk 多路命中 → 选信息最全的一条（效力最高 → 有 provenance → 文本最长）。"""

        def rank_key(hit: RetrievalHit) -> tuple:
            rank = hit.authority_rank
            return (
                int(rank) if rank is not None else 99,
                0 if hit.provenance is not None else 1,
                -len(hit.text),
            )

        return sorted(group, key=rank_key)[0]


def merge_by_authority(hits: Sequence[RetrievalHit]) -> list[RetrievalHit]:
    """效力归并：同批次内按 authority_rank 升序（数值小者权威高）排列。"""
    return sorted(
        hits,
        key=lambda h: (
            int(h.authority_rank) if h.authority_rank is not None else 99,
            -h.score,
        ),
    )
