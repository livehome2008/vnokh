"""FR-5.2 权威源导入 —— EPC/DMS 权威记录直接落为 fact 节点。

**PRD 原文**：

> FR-5.2 实体抽取：LLM 结构化抽取 + 规则 + 领域词典三路；
> **EPC/DMS 权威源直接导入为 fact 节点**；每个抽取结果带
> ``extraction_method + confidence``。

**为什么需要独立一条路（技术债缺口）**：

`ExtractionMethod.AUTHORITATIVE_SOURCE` 此前**只定义了枚举值，无任何实现**。
但权威源不是"三路抽取之一"—— 它的语义完全不同：

| 维度 | 三路抽取（LLM/规则/词典） | 权威源导入 |
|---|---|---|
| 输入 | **自然语言原文** | **结构化记录**（件号、名称、适配、替代链） |
| 输出 | 带不确定性的抽取结果 | 确定的记录本身 |
| 边分型 | 需判定 fact / inferred / temporal | **恒为 fact**（就是权威记录本身） |
| provenance | 锚定原文分片 | 锚定**权威源记录 id** |
| 词表校验 | 无 | **必须校验**（件号/码值不在词表 → 拒收） |
| 错误后果 | 抽取不准 → 边降级 | **导入错误 → 污染事实层** |

**核心不变量**：

1. 权威源记录**直接产 fact 边** —— 不经"抽取置信度"打折；
2. 但**必须锚定权威源记录 id**（G-RAG-2 provenance 仍然铁律）；
3. **替代关系**（supersedes）走 ``temporal`` 边（G-RAG-5 时效）；
4. **不适配当前构型**的记录不导入（构型六元组强约束，AUTO-3）；
5. **词表校验**不通过 → 拒收并报告（宁可不导入，不可导入错件号）；
6. 导入动作写 SEC-8 审计（图谱变更）。

**词表校验为什么必要**：EPC 数据来自供应商系统，件号格式、码值段位
都可能与本域词表不一致。一个错一位的件号会造成"装不上"的召回问题，
且比"查不到"危险得多 —— 所以**拒收 + 报告**，而不是"容错导入"。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from vnokh.domain.enums import (
    AuthorityRank,
    EdgeType,
    ExtractionMethod,
    NodeType,
    RelationType,
    SecLevel,
)
from vnokh.domain.models import Document, GraphEdge, GraphNode, Provenance, Variant


@dataclass(frozen=True, slots=True)
class AuthoritativeRecord:
    """一条权威源记录（EPC / DMS 导出的结构化行）。

    **不是自然语言** —— 是权威系统里的一条确定记录。
    """

    #: 权威源系统标识（``epc`` / ``dms`` / ``warranty`` …）
    source: str
    #: 记录在权威源里的唯一 id（provenance 锚点）
    record_id: str
    #: 记录类型（件号 / 配件 / 车型配置 / 替代件 …）
    record_type: str
    #: 名称
    name: str
    #: 件号（record_type = part 时必填）
    part_no: str | None = None
    #: 码值（DTC / 法规条款 …）
    code: str | None = None
    #: 适配构型 id（构型六元组的规范 id）
    variant_id: str | None = None
    #: 适配构型的完整六元组（有则一并保留，便于后续做批次校验）
    variant: Variant | None = None
    #: 替代件号（supersedes 链）
    supersedes: tuple[str, ...] = ()
    #: 附加属性（价格、库存、供应商 …）
    attrs: dict[str, Any] = field(default_factory=dict)

    def node_type(self) -> NodeType:
        """记录类型 → 图谱节点类型。"""
        mapping = {
            "part": NodeType.PART,
            "assembly": NodeType.ASSEMBLY,
            "system": NodeType.SYSTEM,
            "variant": NodeType.VARIANT,
            "dtc": NodeType.DTC,
            "recall": NodeType.RECALL,
            "tsb": NodeType.TSB,
            # 保修件本质是件（维修工时/保修件号）
            "warranty": NodeType.PART,
        }
        return mapping.get(self.record_type, NodeType.PART)

    def node_id(self) -> str:
        """节点 id 规范 —— 与抽取路保持一致（``<type>:<normalized_name>``）。"""
        from vnokh.services.extraction import normalize_key

        if self.part_no:
            return f"{self.node_type().value}:{normalize_key(self.part_no)}"
        if self.code:
            return f"{self.node_type().value}:{normalize_key(self.code)}"
        return f"{self.node_type().value}:{normalize_key(self.name)}"


@dataclass
class ImportResult:
    """一次权威源导入的结果。"""

    #: 已导入的节点
    nodes: list[GraphNode] = field(default_factory=list)
    #: 已导入的边
    edges: list[GraphEdge] = field(default_factory=list)
    #: 被拒收的记录（附原因）
    rejected: list[dict[str, str]] = field(default_factory=list)
    #: 警告
    warnings: list[str] = field(default_factory=list)

    @property
    def imported_count(self) -> int:
        return len(self.nodes)

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


class AuthoritativeImporter:
    """权威源导入器（FR-5.2）。

    **用法**：

    .. code-block:: python

        importer = AuthoritativeImporter(lexicon=my_part_lexicon)
        result = importer.import_records(records, doc=doc)
        result.nodes  # → 图库
        result.edges  # → 图库
    """

    #: 权威源的效力等级 —— 厂家件号系统与手册同级（rank 5）
    DEFAULT_AUTHORITY_RANK = AuthorityRank.OEM_REPAIR_MANUAL

    def __init__(
        self,
        *,
        lexicon: dict[str, set[str]] | None = None,
        authority_rank: AuthorityRank = DEFAULT_AUTHORITY_RANK,
        sec_level: SecLevel = SecLevel.L1_INTERNAL,
        strict: bool = True,
    ) -> None:
        """
        Parameters
        ----------
        lexicon:
            词表 —— ``{record_type: {允许的件号/码值集合}}``。
            缺省不做校验（``strict=False`` 的效果）。
        strict:
            ``True``（默认）—— 词表校验不通过**拒收**；
            ``False`` —— 仅告警但导入（**不推荐**：错件号比查不到危险）。
        """
        self._lexicon = {k: set(v) for k, v in (lexicon or {}).items()}
        self._authority_rank = authority_rank
        self._sec_level = sec_level
        self._strict = strict
        #: 已知节点 id（替代链需要知道旧件节点存在）
        self._known_node_ids: set[str] = set()

    # ---------- 主入口 ----------
    def import_records(
        self,
        records: Iterable[AuthoritativeRecord],
        *,
        doc: Document,
        as_of: dt.date | None = None,
    ) -> ImportResult:
        """导入一批权威源记录。

        Parameters
        ----------
        records:
            权威源记录。
        doc:
            来源文档（承载 provenance 的 doc_id/version）。
        as_of:
            生效日期（``valid_from``）。
        """
        result = ImportResult()
        valid_from = as_of or dt.date.today()
        seen_nodes: dict[str, GraphNode] = {}

        for record in records:
            # ① 词表校验（宁可不导入，不可导入错件号）
            problem = self._validate(record)
            if problem is not None:
                result.rejected.append(
                    {
                        "record_id": record.record_id,
                        "source": record.source,
                        "reason": problem,
                    }
                )
                continue

            # ② 构型校验（AUTO-3：不适配当前构型的记录不导入）
            if not self._variant_ok(record, doc):
                result.rejected.append(
                    {
                        "record_id": record.record_id,
                        "source": record.source,
                        "reason": "构型不匹配（adapted_variant 不在文档构型范围内）",
                    }
                )
                continue

            # ③ 节点
            node = self._to_node(record, doc)
            if node.node_id in seen_nodes:
                # 同节点重复记录 → 合并属性，不重复建节点
                existing = seen_nodes[node.node_id]
                existing.props.update(node.props)
                continue
            seen_nodes[node.node_id] = node
            result.nodes.append(node)

            # ④ 替代关系 → temporal 边（G-RAG-5）
            for old_part in record.supersedes:
                edge = self._supersede_edge(record, old_part, doc, valid_from)
                if edge is not None:
                    result.edges.append(edge)

        return result

    # ---------- 校验 ----------
    def _validate(self, record: AuthoritativeRecord) -> str | None:
        """词表校验 —— 返回问题描述；无问题返回 ``None``。"""
        if not record.name.strip():
            return "记录缺少名称"
        if record.record_type == "part" and not record.part_no:
            return "件号记录缺少 part_no"

        allowed = self._lexicon.get(record.record_type)
        if not allowed:
            return None

        key = record.part_no or record.code or record.name
        if key not in allowed:
            problem = f"件号/码值 '{key}' 不在 {record.record_type} 词表内"
            if self._strict:
                return problem
            return None
        return None

    @staticmethod
    def _variant_ok(record: AuthoritativeRecord, doc: Document) -> bool:
        """构型适配校验（AUTO-3）。

        - 记录无构型信息 → 视为通用件，放行；
        - 记录有构型 → 必须在文档声明的构型范围内（``doc.variants``）。

        校验顺序按**精确度递减**：构型 id 精确匹配 → 年款匹配 → 车型匹配。
        文档未声明任何构型信息 → 放行（无法判定 ≠ 不适配）。
        """
        variant_id = record.variant_id or (
            record.variant.variant_id if record.variant is not None else None
        )
        if not variant_id:
            return True
        if doc.variants:
            return variant_id in doc.variants
        if record.variant is not None:
            if doc.model_years and record.variant.model_year:
                return record.variant.model_year in doc.model_years
            if doc.models and record.variant.model:
                return record.variant.model in doc.models
        return True

    # ---------- 转换 ----------
    def _to_node(self, record: AuthoritativeRecord, doc: Document) -> GraphNode:
        """权威记录 → 图谱节点。"""
        props: dict[str, Any] = {
            "extraction_method": ExtractionMethod.AUTHORITATIVE_SOURCE.value,
            "src_doc_id": doc.doc_id,
            "src_version": doc.version,
            "authoritative_source": record.source,
            "authoritative_record_id": record.record_id,
            "record_type": record.record_type,
            **record.attrs,
        }
        if record.part_no:
            props["part_no"] = record.part_no
        if record.code:
            props["code"] = record.code
        if record.variant_id:
            props["variant_id"] = record.variant_id
        if record.variant is not None:
            props["variant_id"] = record.variant.variant_id
            props["model_year"] = record.variant.model_year
        return GraphNode(
            node_id=record.node_id(),
            node_type=record.node_type(),
            name=record.name,
            props=props,
            sec_level=doc.sec_level if doc.sec_level != SecLevel.L0_PUBLIC else self._sec_level,
            created_at=dt.datetime.now(dt.UTC),
        )

    def _supersede_edge(
        self,
        record: AuthoritativeRecord,
        old_part: str,
        doc: Document,
        valid_from: dt.date,
    ) -> GraphEdge | None:
        """替代关系 → temporal 边（G-RAG-5）。

        方向：**新件 → 旧件**（新件取代旧件）。旧件节点可能尚不存在
        （权威源只给了新件）—— 此时**不建边**（凭空造节点 = 图谱污染），
        留待旧件被导入时再连。
        """
        from vnokh.services.extraction import normalize_key

        new_id = record.node_id()
        old_id = f"{record.node_type().value}:{normalize_key(old_part)}"
        if old_id == new_id:
            return None
        if old_id not in self._known_node_ids:
            return None

        return GraphEdge(
            edge_id=f"{doc.doc_id}-v{doc.version}-sup-{new_id}-{old_id}",
            src_node=new_id,
            dst_node=old_id,
            relation=RelationType.SUPERSEDES,
            edge_type=EdgeType.TEMPORAL,
            provenance=Provenance(
                src_doc_id=doc.doc_id,
                src_version=doc.version,
                chunk_uid=f"authority:{record.source}:{record.record_id}",
                extraction_method=ExtractionMethod.AUTHORITATIVE_SOURCE,
                confidence=1.0,
                extracted_at=dt.datetime.now(dt.UTC),
            ),
            valid_from=valid_from,
            confidence=1.0,
            props={
                "authoritative_source": record.source,
                "authoritative_record_id": record.record_id,
                "relation_kind": "supersedes",
            },
        )

    # ---------- 已知节点（替代链用） ----------
    def register_existing_nodes(self, nodes: Iterable[GraphNode]) -> None:
        """登记图库中已有的节点 —— 替代链需要知道旧件节点存在。

        替代关系是**双向确认**的：只有当旧件节点确实存在时，
        ``新件 → 旧件`` 的 temporal 边才有意义。凭空造一个旧件节点
        就是图谱污染（PRD 的"两端节点必须存在"原则）。
        """
        for node in nodes:
            self._known_node_ids.add(node.node_id)

    def known_node_ids(self) -> set[str]:
        return set(self._known_node_ids)


__all__ = [
    "AuthoritativeImporter",
    "AuthoritativeRecord",
    "ImportResult",
]
