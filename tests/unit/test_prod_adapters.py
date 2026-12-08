"""prod 适配器单元测试 —— FTS5 关键词库 / vLLM 客户端 / TEI 客户端 / Redis 限流。

**不依赖外部服务**：全部用假客户端 / 假 Redis 替身，
保证 CI 上可跑（与 ``test_neo4j_store.py`` 的策略一致）。

重点覆盖三类风险：

1. **fail-closed** —— 后端异常时拒绝而不是放行（限流）/ 抛错而不是返回空串（LLM）。
2. **SEC-4 出网边界** —— 指向公网的 base_url 必须在构造时被拒。
3. **SQL/表达式注入** —— 用户可控输入不得拼进 SQL 或 Milvus filter。
"""

from __future__ import annotations

import json

import pytest

from vnokh.adapters.fts5_keyword_store import FTS5KeywordStore, _fts_tokens
from vnokh.adapters.tei_client import TEIEmbedder, TEIError, TEIReranker
from vnokh.adapters.vllm_client import VLLMClient, VLLMError, _is_private_host
from vnokh.domain.models import Chunk
from vnokh.services.costing import TokenUsage


def _chunk(uid: str, text: str, doc_id: str = "d1") -> Chunk:
    return Chunk(chunk_uid=uid, doc_id=doc_id, version=1, strategy="s", text=text, ordinal=0)


# ============================ FTS5 关键词库 ============================
@pytest.fixture()
def fts(tmp_path) -> FTS5KeywordStore:
    return FTS5KeywordStore(str(tmp_path / "fts.db"))


def test_fts5_indexes_and_searches(fts: FTS5KeywordStore) -> None:
    fts.upsert(_chunk("c1", "制动系统异响需要检查刹车片"))
    fts.upsert(_chunk("c2", "冷却液温度过高"))
    results = fts.search("刹车片", top_k=5)
    assert results
    assert results[0][0] == "c1"


def test_fts5_cjk_single_char_tokenization(fts: FTS5KeywordStore) -> None:
    """中文按单字切分 —— "制动" 能命中含"制动系统"的分片。"""
    fts.upsert(_chunk("c1", "制动系统异响"))
    assert fts.search("制动", top_k=5)


def test_fts5_tokens_are_cjk_singletons_plus_latin_words() -> None:
    tokens = _fts_tokens("制动系统 brake PAD-123").split()
    assert "制" in tokens
    assert "动" in tokens
    assert "brake" in tokens
    assert "pad-123" in tokens


def test_fts5_upsert_is_idempotent(fts: FTS5KeywordStore) -> None:
    fts.upsert(_chunk("c1", "旧内容"))
    fts.upsert(_chunk("c1", "新内容"))
    assert fts.count() == 1
    assert fts.search("新内容", top_k=5)


def test_fts5_delete_by_doc(fts: FTS5KeywordStore) -> None:
    fts.upsert(_chunk("c1", "内容一", doc_id="d1"))
    fts.upsert(_chunk("c2", "内容二", doc_id="d2"))
    assert fts.delete_by_doc("d1") == 1
    assert fts.count() == 1


def test_fts5_query_with_fts_syntax_does_not_raise(fts: FTS5KeywordStore) -> None:
    """用户查询里的 FTS5 操作符不得被当成语法执行（也不能抛异常）。"""
    fts.upsert(_chunk("c1", "正常内容"))
    # 这些在 FTS5 里都是语法错误 / 操作符
    for raw in ('"AND"', "NEAR(", "*", "a OR b", '""'):
        fts.search(raw, top_k=5)  # 不抛异常即通过


def test_fts5_empty_query_returns_nothing(fts: FTS5KeywordStore) -> None:
    fts.upsert(_chunk("c1", "内容"))
    assert fts.search("", top_k=5) == []


def test_fts5_get_chunk(fts: FTS5KeywordStore) -> None:
    fts.upsert(_chunk("c1", "内容"))
    got = fts.get_chunk("c1")
    assert got is not None
    assert got.text == "内容"
    assert fts.get_chunk("missing") is None


# ============================ vLLM 客户端 ============================
class _FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                "boom",
                request=httpx.Request("POST", "http://x"),
                response=httpx.Response(self.status_code, text=self.text),
            )

    def json(self) -> dict:
        return self._payload


class _FakeHTTP:
    """极简 httpx 替身（只实现本适配器用到的接口）。"""

    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self._status_code = status_code
        self.posts: list[tuple[str, dict]] = []

    def post(self, url: str, *, json: dict):
        self.posts.append((url, json))
        return _FakeResponse(self._payload, self._status_code)

    def get(self, url: str):
        return _FakeResponse({"status": "ok"}, self._status_code)


def _vllm(payload: dict, status_code: int = 200) -> tuple[VLLMClient, _FakeHTTP]:
    http = _FakeHTTP(payload, status_code)
    client = VLLMClient("http://vllm.internal:8000", require_private_host=False)
    client._client = http
    return client, http


def test_vllm_generate_extracts_content() -> None:
    client, http = _vllm(
        {
            "choices": [{"message": {"content": "答案内容"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }
    )
    assert client.generate("问题") == "答案内容"
    assert http.posts[0][0].endswith("/v1/chat/completions")


def test_vllm_reports_usage_for_cost_fence() -> None:
    """用量上报是成本围栏生效的前提（NFR-7）。"""
    client, _ = _vllm(
        {
            "choices": [{"message": {"content": "答案"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }
    )
    client.generate("问题")
    usage = client.last_usage
    assert isinstance(usage, TokenUsage)
    assert usage.prompt_tokens == 100
    assert usage.completion_tokens == 20


def test_vllm_missing_usage_reports_zero_not_none() -> None:
    """provider 不报用量 → 按 0 计（缺数据不等于超支），但不能是 None。"""
    client, _ = _vllm({"choices": [{"message": {"content": "答案"}}]})
    client.generate("问题")
    assert client.last_usage is not None
    assert client.last_usage.total_tokens == 0


def test_vllm_raises_on_http_error() -> None:
    client, _ = _vllm({"error": "boom"}, status_code=500)
    with pytest.raises(VLLMError):
        client.generate("问题")


def test_vllm_raises_instead_of_returning_empty_string() -> None:
    """失败必须抛错 —— 返回空串会被下游当成"答案很短"继续走。"""
    client, _ = _vllm({"choices": []})
    with pytest.raises(VLLMError):
        client.generate("问题")


def test_vllm_structured_parses_json() -> None:
    client, _ = _vllm({"choices": [{"message": {"content": '{"a": 1}'}}]})
    assert client.structured("问题", {"a": "integer"}) == {"a": 1}


def test_vllm_structured_raises_on_non_json() -> None:
    client, _ = _vllm({"choices": [{"message": {"content": "not json"}}]})
    with pytest.raises(VLLMError):
        client.structured("问题", {})


# ============================ SEC-4 出网边界 ============================
def test_vllm_rejects_public_base_url() -> None:
    """SEC-4：生成模型必须在内网 —— 公网 base_url 构造时即拒。"""
    with pytest.raises(VLLMError, match="内网"):
        VLLMClient("https://api.openai.com/v1")


def test_tei_rejects_public_base_url() -> None:
    with pytest.raises(TEIError, match="内网"):
        TEIEmbedder("https://api.example.com", dim=8)


def test_tei_rejects_non_http_scheme() -> None:
    with pytest.raises(TEIError):
        TEIEmbedder("ftp://tei.internal", dim=8)


def test_private_host_detection() -> None:
    assert _is_private_host("localhost")
    assert _is_private_host("127.0.0.1")
    assert _is_private_host("192.168.1.10")
    assert _is_private_host("10.0.0.5")
    assert _is_private_host("vllm.internal")
    assert not _is_private_host("8.8.8.8")
    assert not _is_private_host("api.openai.com")


# ============================ TEI 客户端 ============================
def test_tei_embedder_returns_vectors() -> None:
    http = _FakeHTTP({"embeddings": [[0.1, 0.2, 0.3]]})
    embedder = TEIEmbedder("http://tei.internal:8080", dim=3, require_private_host=False)
    embedder._client = http
    assert embedder.embed(["你好"]) == [[0.1, 0.2, 0.3]]
    assert embedder.embed_query("你好") == [0.1, 0.2, 0.3]


def test_tei_embedder_rejects_dimension_mismatch() -> None:
    """维度不符必须报错 —— 维度错的向量写进 Milvus 后检索结果是随机的。"""
    http = _FakeHTTP({"embeddings": [[0.1, 0.2]]})
    embedder = TEIEmbedder("http://tei.internal:8080", dim=3, require_private_host=False)
    embedder._client = http
    with pytest.raises(TEIError, match="维度"):
        embedder.embed(["你好"])


def test_tei_reranker_sorts_by_score() -> None:
    http = _FakeHTTP({"results": [{"index": 2, "score": 0.1}, {"index": 0, "score": 0.9}]})
    reranker = TEIReranker("http://tei.internal:8080", require_private_host=False)
    reranker._client = http
    assert reranker.rerank("q", ["a", "b", "c"], top_k=3) == [0, 2]


def test_tei_reranker_respects_top_k() -> None:
    http = _FakeHTTP(
        {"results": [{"index": 0, "score": 0.9}, {"index": 1, "score": 0.5}]}
    )
    reranker = TEIReranker("http://tei.internal:8080", require_private_host=False)
    reranker._client = http
    assert reranker.rerank("q", ["a", "b"], top_k=1) == [0]


# ============================ Redis 限流后端 ============================
class _FakeRedis:
    """最小 Redis 替身：支持 INCR / EXPIRE / DECR / DEL / SCAN / EVAL。"""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    def eval(self, script: str, numkeys: int, key: str, limit: int, ttl: int) -> int:
        # 模拟 Lua 语义：INCR → 首次设 TTL → 超限则 DECR 并返回 0
        current = self.counters.get(key, 0) + 1
        self.counters[key] = current
        if current == 1:
            self.ttls[key] = ttl
        if current > limit:
            self.counters[key] = current - 1
            return 0
        return 1

    def scan_iter(self, *, match: str):
        prefix = match.rstrip("*")
        return [k for k in self.counters if k.startswith(prefix)]

    def delete(self, *keys: str) -> int:
        for k in keys:
            self.counters.pop(k, None)
            self.ttls.pop(k, None)
        return len(keys)

    def ping(self) -> bool:
        return True


def _redis_backend(redis: _FakeRedis):
    from vnokh.adapters.redis_rate_limit import RedisRateLimitBackend

    backend = RedisRateLimitBackend("redis://x:6379/0", client=redis)
    return backend


def test_redis_backend_enforces_limit() -> None:
    backend = _redis_backend(_FakeRedis())
    assert backend.acquire("k", limit=2, window_seconds=60) is True
    assert backend.acquire("k", limit=2, window_seconds=60) is True
    assert backend.acquire("k", limit=2, window_seconds=60) is False


def test_redis_backend_rejection_does_not_consume_quota() -> None:
    """拒绝不消耗配额 —— 否则一次刷量会把计数推得更高。"""
    redis = _FakeRedis()
    backend = _redis_backend(redis)
    backend.acquire("k", limit=1, window_seconds=60)
    backend.acquire("k", limit=1, window_seconds=60)  # 超限
    # 计数应回滚到 1，而不是变成 2
    assert redis.counters["vnokh:rl:k"] == 1


def test_redis_backend_sets_ttl_once() -> None:
    redis = _FakeRedis()
    backend = _redis_backend(redis)
    backend.acquire("k", limit=10, window_seconds=60)
    backend.acquire("k", limit=10, window_seconds=60)
    assert redis.ttls["vnokh:rl:k"] == 60


def test_redis_backend_reset_clears_namespace() -> None:
    redis = _FakeRedis()
    backend = _redis_backend(redis)
    backend.acquire("k", limit=10, window_seconds=60)
    backend.reset()
    assert redis.counters == {}


def test_redis_backend_health() -> None:
    assert _redis_backend(_FakeRedis()).health() is True


def test_redis_backend_propagates_errors() -> None:
    """后端异常必须抛出 —— 上层 fail-closed 转成拒绝。

    悄悄放行 = 滥用防线消失，比误拒危险得多。
    """

    class _BrokenRedis:
        def eval(self, *a, **k):
            raise RuntimeError("redis down")

    backend = _redis_backend(_BrokenRedis())
    with pytest.raises(RuntimeError):
        backend.acquire("k", limit=1, window_seconds=60)
