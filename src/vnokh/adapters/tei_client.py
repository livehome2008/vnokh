"""嵌入 / 重排适配器 —— TEI（Text Embeddings Inference，prod 形态）。

对应关系：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``Embedder`` | ``FakeEmbedder`` | ``TEIEmbedder`` |
| ``Reranker`` | ``FakeReranker`` | ``TEIReranker`` |

TA-4（bge-m3）/ TA-8（bge-reranker-v2-m3）在生产里通常由 **TEI** 服务承载
（GPU 推理，OpenAI 兼容的 ``/embeddings`` + ``/rerank`` 端点）。
这里走 HTTP，不引入 sentence-transformers —— 推理进程与 API 进程分离，
GPU 故障不会拖垮问答链路。

**SEC-4 铁律**：同 vLLM，``base_url`` 必须是内网地址，构造时校验。
模型服务在内网是硬要求，不是建议。

**延迟导入 httpx**：本地形态无该依赖时不应因 import 失败。
"""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlparse

from vnokh.adapters.vllm_client import _is_private_host


class TEIError(RuntimeError):
    """TEI 调用失败。"""


def _assert_internal(base_url: str) -> None:
    """SEC-4：拒绝指向公网的 base_url。"""
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"}:
        raise TEIError(f"TEI base_url 的协议 '{parsed.scheme}' 不被允许。仅支持 http/https。")
    host = parsed.hostname or ""
    if not _is_private_host(host):
        raise TEIError(
            f"TEI base_url 指向非内网主机 '{host}'。"
            "违反 SEC-4『模型必须部署在内网，禁止公网明文出网』。"
        )


class _TEIBase:
    """TEI HTTP 客户端公共部分。"""

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "bge-m3",
        timeout_ms: int = 20000,
        api_key: str | None = None,
        require_private_host: bool = True,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout_ms / 1000.0
        self._api_key = api_key
        self._client = None
        if require_private_host:
            _assert_internal(self._base_url)

    def _get_client(self):
        if self._client is None:
            import httpx

            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            self._client = httpx.Client(timeout=self._timeout, headers=headers)
        return self._client

    def _post(self, path: str, payload: dict) -> dict:
        import httpx

        url = f"{self._base_url}{path}"
        try:
            response = self._get_client().post(url, json=payload)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            body = exc.response.text[:500] if exc.response is not None else ""
            raise TEIError(f"TEI 调用失败（HTTP {exc.response.status_code}）：{body}") from exc
        except httpx.HTTPError as exc:
            raise TEIError(f"TEI 调用失败（网络错误）：{exc}") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise TEIError("TEI 返回的响应不是合法 JSON。") from exc
        if not isinstance(data, dict):
            raise TEIError("TEI 返回的响应不是 JSON 对象。")
        return data

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def health(self) -> bool:
        try:
            response = self._get_client().get(f"{self._base_url}/health")
            return response.status_code < 500
        except Exception:
            return False


class TEIEmbedder(_TEIBase):
    """TEI 嵌入（``POST /embeddings``）。

    **维度校验**：返回的向量维度必须与配置的 ``dim`` 一致，
    不一致直接抛错 —— 维度错的向量写进 Milvus 后检索结果是随机的，
    表现出来是"知识库里查不到"，极难排查。
    """

    def __init__(self, base_url: str, *, dim: int = 1024, **kwargs) -> None:
        super().__init__(base_url, **kwargs)
        self._dim = dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        data = self._post("/embeddings", {"inputs": list(texts), "model": self._model})
        raw = data.get("embeddings") or data.get("data")
        if not isinstance(raw, list):
            raise TEIError("TEI 响应缺少 embeddings 字段。")
        vectors: list[list[float]] = []
        for item in raw:
            if isinstance(item, dict) and "embedding" in item:
                vector = item["embedding"]
            elif isinstance(item, list):
                vector = item
            else:
                raise TEIError(f"TEI 返回的嵌入项格式无法识别：{type(item).__name__}")
            values = [float(x) for x in vector]
            if len(values) != self._dim:
                raise TEIError(
                    f"TEI 返回的向量维度是 {len(values)}，配置声明的是 {self._dim}。"
                    "维度不一致会导致检索结果无意义（看起来像查不到）。"
                )
            vectors.append(values)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        result = self.embed([text])
        if not result:
            raise TEIError("TEI 返回了空向量。")
        return result[0]


class TEIReranker(_TEIBase):
    """TEI 重排（``POST /rerank``）。

    TEI 的 rerank 端点返回 ``{"results": [{"index": int, "score": float}]}``。
    本适配器把它转成端口要求的**索引列表**（按分数降序）。
    """

    def rerank(self, query: str, candidates: Sequence[str], top_k: int = 10) -> list[int]:
        if not candidates:
            return []
        data = self._post(
            "/rerank",
            {"query": query, "texts": list(candidates), "model": self._model},
        )
        results = data.get("results")
        if not isinstance(results, list):
            raise TEIError("TEI 响应缺少 results 字段。")
        scored: list[tuple[int, float]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if index is None:
                continue
            scored.append((int(index), float(item.get("score", 0.0))))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return [index for index, _ in scored[: int(top_k)]]


__all__ = ["TEIEmbedder", "TEIError", "TEIReranker"]
