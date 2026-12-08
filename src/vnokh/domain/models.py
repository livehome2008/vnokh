"""核心领域模型。

设计要点（对应 PRD 铁律）：
- ``GraphEdge`` 强制携带 provenance 五元组与 ``valid_from/valid_to``（G-RAG-2/5）。
- ``Variant`` 承载构型六元组，缺一不可（AUTO-3）。
- ``ParamCard`` 承载批次区间（FR-16 / AUTO-9）。
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from vnokh.domain.enums import (
    AlignmentStatus,
    AuthorityRank,
    DocType,
    DocumentStatus,
    EdgeType,
    ExtractionMethod,
    NodeType,
    RelationType,
    SecLevel,
)

NonEmptyStr = Annotated[str, Field(min_length=1)]


class BaseModelStrict(BaseModel):
    """统一模型基类：禁止未知字段，避免拼写错误静默通过。"""

    model_config = ConfigDict(extra="forbid", frozen=False, validate_assignment=True)


class Provenance(BaseModelStrict):
    """G-RAG-2：每条关系可溯源。

    ``chunk_uid`` 缺失或 ``confidence`` 低于阈值的关系不得入库（见 ``GraphEdge`` 校验）。
    """

    src_doc_id: NonEmptyStr
    src_version: int = Field(ge=1)
    chunk_uid: NonEmptyStr
    extraction_method: ExtractionMethod
    confidence: float = Field(ge=0.0, le=1.0)
    extracted_at: dt.datetime | None = None


class GraphNode(BaseModelStrict):
    """图谱节点。``node_id`` 在全域唯一。"""

    node_id: NonEmptyStr
    node_type: NodeType
    name: NonEmptyStr
    label: NonEmptyStr | None = None
    props: dict[str, Any] = Field(default_factory=dict)
    alignment_status: AlignmentStatus = AlignmentStatus.AUTO_CONFIRMED
    sec_level: SecLevel = SecLevel.L0_PUBLIC
    created_at: dt.datetime | None = None

    @property
    def display_name(self) -> str:
        return self.label or self.name


class GraphEdge(BaseModelStrict):
    """图谱边 —— GraphRAG 的核心结构。

    G-RAG-1：``edge_type`` 决定能否作为答案依据。
    G-RAG-2：``provenance`` 必填。
    G-RAG-5：``valid_from`` / ``valid_to`` 表达时效。
    """

    edge_id: NonEmptyStr
    src_node: NonEmptyStr
    dst_node: NonEmptyStr
    relation: RelationType
    edge_type: EdgeType
    provenance: Provenance
    valid_from: dt.date
    valid_to: dt.date | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    props: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_validity_window(self) -> GraphEdge:
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to 不得早于 valid_from")
        return self

    @property
    def is_fact(self) -> bool:
        return self.edge_type is EdgeType.FACT

    def is_valid_at(self, as_of: dt.date) -> bool:
        """G-RAG-5：按查询时点判定边是否在有效区间内。"""
        if as_of < self.valid_from:
            return False
        return self.valid_to is None or as_of <= self.valid_to


class Variant(BaseModelStrict):
    """构型六元组（AUTO-3）：brand + model + model_year + variant + powertrain + market。"""

    brand: NonEmptyStr
    model: NonEmptyStr
    model_year: int = Field(ge=1900, le=2100)
    variant: NonEmptyStr
    powertrain: NonEmptyStr
    market: NonEmptyStr

    @property
    def variant_id(self) -> str:
        return "-".join(
            [
                self.brand,
                self.model,
                str(self.model_year),
                self.variant,
                self.powertrain,
                self.market,
            ]
        )

    @property
    def sextuple(self) -> tuple[str, str, int, str, str, str]:
        return (
            self.brand,
            self.model,
            self.model_year,
            self.variant,
            self.powertrain,
            self.market,
        )


class VinRange(BaseModelStrict):
    """VIN 区间对象（O-8 / PRD 2.5）：只存区间与批次，不存明文 VIN。"""

    factory: NonEmptyStr | None = None
    production_from: dt.date | None = None
    production_to: dt.date | None = None
    vin_prefix: NonEmptyStr | None = None
    vin_suffix: NonEmptyStr | None = None

    def covers(self, production_date: dt.date) -> bool:
        if self.production_from is not None and production_date < self.production_from:
            return False
        if self.production_to is not None and production_date > self.production_to:
            return False
        return True


class Document(BaseModelStrict):
    """文档元数据（FR-1 车联网扩展字段）。"""

    doc_id: NonEmptyStr
    version: int = Field(default=1, ge=1)
    title: NonEmptyStr
    doc_type: DocType
    status: DocumentStatus = DocumentStatus.DRAFTING
    authority_rank: AuthorityRank = AuthorityRank.EXPERIENCE
    authority_family: NonEmptyStr | None = None
    sec_level: SecLevel = SecLevel.L0_PUBLIC
    allowed_roles: list[str] = Field(default_factory=list)
    allowed_users: list[str] = Field(default_factory=list)
    supplier_org: str | None = None
    brands: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    model_years: list[int] = Field(default_factory=list)
    variants: list[str] = Field(default_factory=list)
    powertrains: list[str] = Field(default_factory=list)
    markets: list[str] = Field(default_factory=list)
    vin_range: VinRange | None = None
    batch_from: dt.date | None = None
    batch_to: dt.date | None = None
    parse_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    reprint_rights: str | None = None
    created_at: dt.datetime | None = None


class Chunk(BaseModelStrict):
    """文档分片。三元组引用 = (doc_id, version, chunk_uid)。"""

    chunk_uid: NonEmptyStr
    doc_id: NonEmptyStr
    version: int = Field(ge=1)
    strategy: NonEmptyStr
    text: str = ""
    ordinal: int = 0
    step_seq: int | None = None
    parse_confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    batch_from: dt.date | None = None
    batch_to: dt.date | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ParamCard(BaseModelStrict):
    """结构化参数卡（FR-4 / FR-16）：数值带批次区间。"""

    param_id: NonEmptyStr
    name: NonEmptyStr
    value: NonEmptyStr
    unit: str | None = None
    variant_id: NonEmptyStr
    batch_from: dt.date | None = None
    batch_to: dt.date | None = None
    source_chunk: NonEmptyStr
    source_doc_id: NonEmptyStr
    source_version: int = Field(default=1, ge=1)


class AuthorityMember(BaseModelStrict):
    """效力链成员（FR-15 三层数据之一）。"""

    member_id: NonEmptyStr
    family_id: NonEmptyStr
    doc_id: NonEmptyStr
    version: int = Field(default=1, ge=1)
    authority_rank: AuthorityRank
    topic_key: NonEmptyStr
    domain: str = "general"
    stricter: bool = False
    value: str | None = None


class AuthorityFamily(BaseModelStrict):
    """同题族（AUTO-8 归并键）。"""

    family_id: NonEmptyStr
    topic_key: NonEmptyStr


class VariantBatch(BaseModelStrict):
    """构型批次（FR-16）：参数属于车，不属于文档。"""

    batch_id: NonEmptyStr
    variant_id: NonEmptyStr
    change_type: NonEmptyStr
    effective_date: dt.date
    supersedes_from: dt.date | None = None
    superseded_by: NonEmptyStr | None = None


class AlignmentRecord(BaseModelStrict):
    """G-RAG-4 对齐审核记录（双人确认）。"""

    alignment_id: NonEmptyStr
    mention: NonEmptyStr
    target_node_id: NonEmptyStr
    confidence: float = Field(ge=0.0, le=1.0)
    status: AlignmentStatus
    high_risk: bool = False
    reviewer_1: str | None = None
    reviewer_2: str | None = None
    candidate_set: list[str] = Field(default_factory=list)
    rolled_back: bool = False


class GraphPath(BaseModelStrict):
    """多跳路径（FR-7.2 / G-RAG-3）。"""

    nodes: list[str]
    edges: list[GraphEdge]
    hops: int
    final_confidence: float
    truncated: bool = False
    note: str | None = None

    @property
    def contains_inferred(self) -> bool:
        return any(e.edge_type is EdgeType.INFERRED for e in self.edges)

    @property
    def is_fact_path(self) -> bool:
        return all(e.is_fact for e in self.edges)


class Citation(BaseModelStrict):
    """引用三元组 + provenance（API-1 出参）。"""

    doc_id: NonEmptyStr
    version: int = Field(ge=1)
    chunk_uid: NonEmptyStr
    quote: str = ""
    authority_rank: AuthorityRank | None = None


class Answer(BaseModelStrict):
    """最终答案结构（AUTO-1/3/8 + G-RAG-1 的输出形态）。"""

    text: str
    citations: list[Citation] = Field(default_factory=list)
    relation_chain: list[str] = Field(default_factory=list)
    variant: Variant | None = None
    authority_statement: str | None = None
    inference_statement: str | None = None
    disclaimer: str | None = None
    degraded: bool = False
    degrade_reason: str | None = None


class RetrievalHit(BaseModelStrict):
    """四路召回统一命中项。"""

    chunk_uid: NonEmptyStr
    doc_id: NonEmptyStr
    version: int = Field(ge=1)
    score: float
    source: Literal["graph", "vector", "bm25", "sql"]
    text: str = ""
    edge_type: EdgeType | None = None
    provenance: Provenance | None = None
    authority_rank: AuthorityRank | None = None
    #: 图谱召回来源的边 id —— L5 边权限传播判定用
    edge_id: str | None = None
    #: 图谱召回的端点节点 id —— L5 边权限传播判定用
    src_node: str | None = None
    dst_node: str | None = None
    #: 分片的结构化投影（如参数卡 / 步骤卡）—— FR-4 双索引的"结构化卡"侧。
    #: 批次一致性检查（AUTO-9）据此还原参数卡，不另行检索。
    metadata: dict[str, Any] = Field(default_factory=dict)
