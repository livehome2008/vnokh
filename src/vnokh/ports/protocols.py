"""端口（Protocol）定义 —— 外部依赖的可替换抽象（NFR-8 双态架构 / TA-7 Provider 隔离）。

同一套业务代码，仅通过这些协议访问图库、向量库、BM25、元数据库与模型；
`config/local.yaml` 与 `config/prod.yaml` 的差异仅体现在适配器实现。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from typing import Any, Protocol, runtime_checkable

from vnokh.domain.audit import AUDIT_RETENTION_DAYS, AuditRecord
from vnokh.domain.enums import EdgeType, NodeType
from vnokh.domain.models import (
    Chunk,
    Document,
    GraphEdge,
    GraphNode,
    GraphPath,
)


@runtime_checkable
class GraphStore(Protocol):
    """图库端口（TA-62：Neo4j Community ↔ NebulaGraph ↔ 进程内实现）。"""

    def upsert_nodes(self, nodes: Iterable[GraphNode]) -> None: ...

    def upsert_edges(self, edges: Iterable[GraphEdge]) -> None: ...

    def get_node(self, node_id: str) -> GraphNode | None: ...

    def get_nodes(self, node_ids: Iterable[str]) -> list[GraphNode]: ...

    def neighbors(
        self,
        node_id: str,
        *,
        hops: int = 1,
        edge_types: Sequence[EdgeType] | None = None,
        as_of: dt.date | None = None,
        limit: int = 100,
    ) -> list[GraphEdge]: ...

    def find_path(
        self,
        src: str,
        dst: str,
        *,
        max_hops: int = 3,
        as_of: dt.date | None = None,
        allowed_edge_types: Sequence[EdgeType] | None = None,
    ) -> GraphPath | None: ...

    def search_by_label(self, label: NodeType, key: str, value: str) -> list[GraphNode]: ...

    def incident_edges(self, node_id: str) -> list[GraphEdge]: ...

    def all_edges(self) -> list[GraphEdge]: ...

    def all_nodes(self) -> list[GraphNode]: ...

    def communities(self) -> list[dict]: ...

    def health(self) -> bool: ...


@runtime_checkable
class VectorStore(Protocol):
    """向量库端口（TA-5：Milvus ↔ Milvus Lite ↔ numpy 进程内）。"""

    def upsert(self, chunk: Chunk, vector: list[float]) -> None: ...

    def search(self, vector: list[float], top_k: int = 10) -> list[tuple[str, float]]: ...

    def delete_by_doc(self, doc_id: str) -> int: ...

    def count(self) -> int: ...


@runtime_checkable
class KeywordStore(Protocol):
    """BM25 / FTS 端口（TA-6：SQLite FTS5 ↔ Tantivy）。"""

    def upsert(self, chunk: Chunk, tokens: Sequence[str]) -> None: ...

    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]: ...

    def delete_by_doc(self, doc_id: str) -> int: ...

    def count(self) -> int: ...


@runtime_checkable
class MetaStore(Protocol):
    """元数据库端口（TA-7：SQLite ↔ PostgreSQL）。"""

    def put_document(self, doc: Document) -> None: ...

    def get_document(self, doc_id: str, version: int | None = None) -> Document | None: ...

    def list_documents(self, status: str | None = None) -> list[Document]: ...

    def put_chunk(self, chunk: Chunk) -> None: ...

    def get_chunk(self, chunk_uid: str) -> Chunk | None: ...

    def list_chunks(self, doc_id: str | None = None, version: int | None = None) -> list[Chunk]: ...

    def health(self) -> bool: ...


@runtime_checkable
class AuditStore(Protocol):
    """审计存储端口（SEC-8：独立存储只读保留 180 天）。

    **append-only 是硬约束** —— 端口刻意**不提供 update/delete 单条记录的方法**。
    SEC-8 要求审计记录"独立存储只读"，技术上靠"存储层无修改入口"保证，
    而不是靠调用方自觉。唯一的写操作例外是整条删除：

    - :meth:`append` —— 追加一条记录（唯一写入口）
    - :meth:`query` —— 按条件读回
    - :meth:`purge_user` —— 个保法可删除（合规流程显式触发，整用户删除）
    - :meth:`purge_expired` —— 保留期到期清理（180 天）
    """

    def append(self, record: AuditRecord) -> None: ...

    def query(
        self,
        *,
        user_id: str | None = None,
        category: str | None = None,
        trace_id: str | None = None,
        since: dt.datetime | None = None,
        until: dt.datetime | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[AuditRecord]: ...

    def purge_user(self, user_id: str) -> int: ...

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int: ...

    def count(self) -> int: ...

    def health(self) -> bool: ...


@runtime_checkable
class DocumentExtractor(Protocol):
    """文档前端解析器（FR-2 解析器前端，TA 选型见 PRD）。

    **为什么需要它**：:class:`vnokh.services.parsing.DocumentParser` 只做**切分**，
    输入假定已是纯文本。真实的 PDF/扫描件需要先"抽文本"，
    否则整条入库链路在真实文档上跑不起来。

    **端口只暴露"抽取"这一个动作** —— 具体是 PDF 文本层、OCR、
    还是外部服务（MinerU 等），由实现决定。切分逻辑不该关心来源。
    """

    def extract(self, data: bytes, *, filename: str = "") -> str:
        """从原始字节抽取纯文本。

        失败必须抛异常，**不得返回空串** —— 空串会被下游当成
        "文档没有内容"静默入库，等于把一份没解析成功的文档
        当成合法文档进了知识库。
        """
        ...

    def supported_extensions(self) -> tuple[str, ...]:
        """本实现支持的扩展名（小写，含点号，如 ``.pdf``）。"""
        ...


@runtime_checkable
class Embedder(Protocol):
    """嵌入端口（TA-4：bge-m3 本地）。"""

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


@runtime_checkable
class Reranker(Protocol):
    """重排端口（TA-8：bge-reranker-v2-m3）。"""

    def rerank(self, query: str, candidates: Sequence[str], top_k: int = 10) -> list[int]: ...


@runtime_checkable
class LLM(Protocol):
    """生成端口（TA-9：Qwen3-32B 本地）。

    ``last_usage`` 暴露**最近一次**调用的 token 用量 —— 成本围栏的数据源
    （NFR-7）。返回 ``None`` 表示该实现不提供用量（此时成本按 0 计）。
    """

    def generate(self, prompt: str, *, max_tokens: int = 512) -> str: ...

    def structured(self, prompt: str, schema: dict) -> dict: ...

    @property
    def last_usage(self) -> Any | None: ...


@runtime_checkable
class RateLimitBackend(Protocol):
    """限流计数后端（SEC-5 多副本形态）。
    **为什么需要独立端口**：进程内滑动窗口在多副本部署时，
    每个副本各数各的 —— 实测 2 副本 + ``user_qpm=2`` 时实际放行 4 次，
    配额**按副本数线性放大**。这是滥用防线的失效，不是性能问题。

    端口刻意只暴露"取一个配额"这一个语义动作，而**不暴露窗口管理**：
    窗口是实现细节（滑动窗口 / 固定窗口 / 令牌桶），
    让它泄漏到协议层会导致换实现时调用方全要改。

    **原子性是硬要求** —— ``acquire`` 必须在后端内原子完成
    "读当前计数 → 比对上限 → 写回"，否则并发下会超发配额
    （先读后写的经典竞态：N 个并发请求同时读到计数为 0，
    全部放行）。Redis 形态用 Lua 脚本实现。

    **拒绝不消耗配额**：超限的请求返回 ``False`` 且**不**增加计数。
    否则一次刷量会把计数推得更高，正常的恢复也要等更久。
    """

    def acquire(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> bool:
        """原子地"取一个配额"。

        返回 ``True`` 表示放行（计数 +1），``False`` 表示超限（计数不变）。
        ``now`` 为单调时钟读数（可选，测试可注入以确定性地推进窗口）；
        分布式后端应据此计算 TTL 与窗口边界。
        """
        ...

    def reset(self) -> None:
        """清空计数（测试与运维用）。"""
        ...
