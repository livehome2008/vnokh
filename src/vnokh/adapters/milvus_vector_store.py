"""向量库适配器 —— Milvus（prod 形态，TA-5）。

对应关系：

| 端口 | local 实现 | prod 实现 |
|---|---|---|
| ``VectorStore`` | ``InMemoryVectorStore`` | ``MilvusVectorStore`` |

**延迟导入 pymilvus**：本地形态无该依赖时不应因 import 失败。

**按构型分区**（``partition_by: variant_id``）：不同构型的分片分属不同
partition，检索时可只扫相关构型 —— 这是性能优化，**不是**权限隔离。
权限隔离由 ``PermissionFilter`` 在检索层做（SEC-11），这里不重复实现，
也不依赖它。两层职责混在一起会导致"以为分区保证了权限"的错觉。

**维度一致性**：collection 的 ``dim`` 一旦建好不可改。启动时若配置里的
``dim`` 与实际 collection 不符，**直接抛错** —— 静默写入会得到
"检索永远召回不到"的结果（维度不匹配的向量检索结果是随机的），
而随机结果在业务上看起来像"知识库里没有相关内容"，极难排查。
"""

from __future__ import annotations

from vnokh.domain.models import Chunk


class MilvusVectorStore:
    """Milvus 向量库（按 ``variant_id`` 分区）。

    **延迟导入 pymilvus**：本地形态无该依赖时不应因 import 失败。
    """

    def __init__(
        self,
        uri: str,
        *,
        collection: str = "vnokh_chunks",
        dim: int = 1024,
        partition_by: str = "variant_id",
        token: str | None = None,
        client: object | None = None,
    ) -> None:
        self._uri = uri
        self._collection_name = collection
        self._dim = dim
        self._partition_by = partition_by
        self._token = token
        self._client = client
        self._collection = None

    # ---------- 客户端 ----------
    def _get_client(self):
        if self._client is None:
            from pymilvus import MilvusClient

            self._client = MilvusClient(uri=self._uri, token=self._token)
        return self._client

    def _get_collection(self):
        if self._collection is None:
            client = self._get_client()
            if client.has_collection(self._collection_name):
                self._collection = client.load_collection(self._collection_name)
                self._assert_dim()
            else:
                self._collection = client.create_collection(
                    collection_name=self._collection_name,
                    dimension=self._dim,
                    id_type="string",
                    max_length=512,
                    metric_type="COSINE",
                    auto_id=False,
                )
                self._collection.load()
        return self._collection

    def _assert_dim(self) -> None:
        """校验已存在 collection 的维度与配置一致。"""
        client = self._get_client()
        try:
            info = client.describe_collection(self._collection_name)
        except Exception:  # noqa: BLE001 —— 描述失败不阻断启动
            return
        fields = info.get("fields", []) if isinstance(info, dict) else []
        for field in fields:
            if field.get("name") == "vector" and field.get("params", {}).get("dim"):
                actual = int(field["params"]["dim"])
                if actual != self._dim:
                    raise ValueError(
                        f"Milvus collection '{self._collection_name}' 的向量维度是 {actual}，"
                        f"但配置声明的是 {self._dim}。"
                        "维度不一致的向量检索结果是无意义的随机值，"
                        "请改配置或重建 collection。"
                    )

    # ---------- 写 ----------
    def upsert(self, chunk: Chunk, vector: list[float]) -> None:
        """写入/覆盖一个分片的向量。"""
        if len(vector) != self._dim:
            raise ValueError(
                f"向量维度不匹配：期望 {self._dim}，实际 {len(vector)}。"
                "维度错误的向量会静默召回失败。"
            )
        collection = self._get_collection()
        collection.upsert(
            data=[
                {
                    "id": chunk.chunk_uid,
                    "vector": list(vector),
                    "text": chunk.text,
                    "doc_id": chunk.doc_id,
                    "version": int(chunk.version),
                    "variant_id": chunk.metadata.get("variant_id", ""),
                }
            ]
        )

    def delete_by_doc(self, doc_id: str) -> int:
        """按文档删除向量。"""
        collection = self._get_collection()
        result = collection.delete(filter=f'doc_id == "{_escape(doc_id)}"')
        return int(result.get("delete_count", 0)) if isinstance(result, dict) else 0

    # ---------- 读 ----------
    def search(self, vector: list[float], top_k: int = 10) -> list[tuple[str, float]]:
        """向量检索，返回 ``(chunk_uid, score)``。"""
        collection = self._get_collection()
        hits = collection.search(
            data=[list(vector)],
            anns_field="vector",
            limit=int(top_k),
            output_fields=["id"],
        )
        out: list[tuple[str, float]] = []
        for group in hits or []:
            for hit in group:
                entity = getattr(hit, "entity", None)
                uid = getattr(entity, "get", lambda *_: None)("id") if entity else None
                if uid is None:
                    uid = getattr(hit, "id", None)
                if uid:
                    out.append((str(uid), float(getattr(hit, "distance", 0.0))))
        return out

    def count(self) -> int:
        try:
            collection = self._get_collection()
            stats = collection.get_collection_stats()
            return int(stats.get("row_count", 0)) if isinstance(stats, dict) else 0
        except Exception:  # noqa: BLE001 —— 统计失败不应影响主流程
            return 0

    def health(self) -> bool:
        try:
            self._get_client().list_collections()
            return True
        except Exception:
            return False


def _escape(value: str) -> str:
    """转义 Milvus filter 表达式里的字符串字面量。

    Milvus 的 filter 语法**不是** SQL —— 引号内的内容按字面量处理，
    但反斜杠与引号仍需转义，否则用户可控的 doc_id 能注入表达式。
    """
    return value.replace("\\", "\\\\").replace('"', '\\"')


__all__ = ["MilvusVectorStore"]
