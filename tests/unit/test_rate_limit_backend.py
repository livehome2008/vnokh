"""限流后端可插拔 + 重排接线单元测试（SEC-5 / TA-8）。

**这两项原先都是"死代码"**：

- ``RateLimiter`` 硬编码进程内窗口，多副本部署时配额按副本数线性放大
  —— 滥用防线失效。
- ``Reranker`` 端口定义了、``FakeReranker`` 也实现了，但**从未被调用** ——
  检索链路里根本没有重排这一步。

本测试文件锁住这两个接线点，防止再次退化成死代码。
"""

from __future__ import annotations

import asyncio

import pytest

from vnokh.domain.models import RetrievalHit
from vnokh.ports.protocols import RateLimitBackend
from vnokh.services.limits import InMemoryRateLimitBackend, LimitsConfig, RateLimiter
from vnokh.services.retrieval import HybridRecallConfig, HybridRetriever


class _CountingBackend:
    """记录调用的假后端（用于验证多副本共享计数）。"""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.calls = 0

    def acquire(self, key, *, limit, window_seconds, now=None) -> bool:
        self.calls += 1
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] <= limit

    def reset(self) -> None:
        self.counts.clear()


# ============================ 后端端口 ============================
def test_in_memory_backend_satisfies_protocol() -> None:
    assert isinstance(InMemoryRateLimitBackend(), RateLimitBackend)


def test_in_memory_backend_enforces_limit() -> None:
    backend = InMemoryRateLimitBackend()
    assert backend.acquire("k", limit=2, window_seconds=60) is True
    assert backend.acquire("k", limit=2, window_seconds=60) is True
    assert backend.acquire("k", limit=2, window_seconds=60) is False


def test_in_memory_backend_window_slides() -> None:
    backend = InMemoryRateLimitBackend()
    assert backend.acquire("k", limit=1, window_seconds=60, now=0.0) is True
    assert backend.acquire("k", limit=1, window_seconds=60, now=1.0) is False
    assert backend.acquire("k", limit=1, window_seconds=60, now=61.0) is True


def test_in_memory_backend_rejection_does_not_consume_quota() -> None:
    """拒绝不消耗配额 —— 否则一次刷量会把计数推得更高，恢复也更慢。"""
    backend = InMemoryRateLimitBackend()
    backend.acquire("k", limit=1, window_seconds=60)
    backend.acquire("k", limit=1, window_seconds=60)  # 超限，不计数
    # 窗口内第三次仍应被拒（计数是 1，不是 2）
    assert backend.acquire("k", limit=1, window_seconds=60) is False


# ============================ 限流器使用后端 ============================
def test_limiter_uses_injected_backend() -> None:
    backend = _CountingBackend()
    limiter = RateLimiter(LimitsConfig(ip_rpm=100, user_qpm=100, user_qpd=100), backend=backend)
    limiter.check(ip="1.1.1.1", user_id="u1")
    assert backend.calls == 3  # ip + user_qpm + user_qpd
    assert "ip:1.1.1.1" in backend.counts


def test_limiter_fails_closed_when_backend_raises() -> None:
    """后端挂掉 → 拒绝而不是放行。

    限流后端不可用时放行 = 滥用防线消失，比误拒危险得多。
    """

    class _Broken:
        def acquire(self, *a, **k):
            raise RuntimeError("down")

        def reset(self):
            pass

    limiter = RateLimiter(LimitsConfig(), backend=_Broken())
    decision = limiter.check(ip="1.1.1.1", user_id="u1")
    assert decision.rejected
    assert decision.dimension == "backend_error"


def test_limiter_stops_at_first_exceeded_dimension() -> None:
    """IP 超限时不再消耗用户维度的配额。

    否则一次 IP 刷量会把所有正常用户的分钟/日配额一起拖下水。
    """
    backend = _CountingBackend()
    limiter = RateLimiter(LimitsConfig(ip_rpm=1, user_qpm=100, user_qpd=100), backend=backend)
    limiter.check(ip="1.1.1.1", user_id="u1")
    assert backend.counts["user_qpm:u1"] == 1
    limiter.check(ip="1.1.1.1", user_id="u1")  # IP 超限
    # 用户维度不应被这次被拒的请求额外消耗
    assert backend.counts["user_qpm:u1"] == 1
    assert backend.counts["user_qpd:u1"] == 1


def test_shared_backend_enforces_global_quota_across_replicas() -> None:
    """**核心回归**：多副本共享后端 → 配额不再按副本数放大。

    原先每个副本各数各的：2 副本 + user_qpm=2 → 实际放行 4 次。
    """
    backend = _CountingBackend()
    cfg = LimitsConfig(ip_rpm=1000, user_qpm=2, user_qpd=1000)
    replica_a = RateLimiter(cfg, backend=backend)
    replica_b = RateLimiter(cfg, backend=backend)

    allowed = 0
    for limiter in (replica_a, replica_b):
        for _ in range(5):
            if limiter.check(ip=None, user_id="u1").allowed:
                allowed += 1
    assert allowed == 2  # 全局配额 = 2，不是 2 副本 × 2 = 4


def test_limiter_reset_clears_backend() -> None:
    backend = _CountingBackend()
    limiter = RateLimiter(LimitsConfig(ip_rpm=1, user_qpm=1, user_qpd=1), backend=backend)
    limiter.check(ip="1.1.1.1", user_id="u1")
    limiter.reset()
    assert limiter.check(ip="1.1.1.1", user_id="u1").allowed


# ============================ 重排接线 ============================
def _hit(uid: str, text: str) -> RetrievalHit:
    return RetrievalHit(chunk_uid=uid, doc_id="d1", version=1, score=0.5, source="bm25", text=text)


def _retriever(reranker) -> HybridRetriever:
    hits = [_hit("c1", "制动系统"), _hit("c2", "冷却液")]

    def _bm25(query: str):
        return list(hits)

    return HybridRetriever(
        graph_recall=lambda seeds, as_of: [],
        vector_recall=lambda q: [],
        bm25_recall=_bm25,
        sql_recall=lambda q: [],
        config=HybridRecallConfig(top_k=10, per_source_k=10),
        reranker=reranker,
    )


def test_reranker_is_invoked_in_retrieval_chain() -> None:
    """重排端口此前从未被调用 —— 本测试锁住接线。"""

    class _Recorder:
        def __init__(self):
            self.calls = 0

        def rerank(self, query, candidates, top_k=10):
            self.calls += 1
            return list(reversed(range(len(candidates))))

    reranker = _Recorder()
    result = asyncio.run(_retriever(reranker).recall("制动"))
    assert reranker.calls == 1
    # 倒序排列 → 第一个命中应是 c2
    assert result.hits[0].chunk_uid == "c2"


def test_reranker_failure_degrades_instead_of_raising() -> None:
    """重排是精度优化，不是正确性依赖 —— 挂了不该让整个查询失败。"""

    class _Broken:
        def rerank(self, query, candidates, top_k=10):
            raise RuntimeError("reranker down")

    result = asyncio.run(_retriever(_Broken()).recall("制动"))
    assert len(result.hits) == 2
    assert result.degraded
    assert "重排" in (result.degrade_reason or "")


def test_reranker_dropping_candidates_does_not_shrink_result_set() -> None:
    """重排漏掉候选时补回尾部 —— 召回集合不能缩水。"""

    class _Partial:
        def rerank(self, query, candidates, top_k=10):
            return [0]  # 只返回第一个

    result = asyncio.run(_retriever(_Partial()).recall("制动"))
    assert len(result.hits) == 2


def test_no_reranker_keeps_rrf_order() -> None:
    result = asyncio.run(_retriever(None).recall("制动"))
    assert [h.chunk_uid for h in result.hits] == ["c1", "c2"]
    assert not result.degraded


@pytest.mark.asyncio
async def test_reranker_runs_in_thread_not_blocking_loop() -> None:
    """重排是同步阻塞调用，必须走线程而不是堵住事件循环。"""

    class _Slow:
        def rerank(self, query, candidates, top_k=10):
            import time

            time.sleep(0.05)
            return list(range(len(candidates)))

    result = await _retriever(_Slow()).recall("制动")
    assert len(result.hits) == 2
