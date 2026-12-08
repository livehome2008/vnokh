"""FR-5.4 / G-RAG-4 实体对齐与消歧服务。

三条硬约束：
1. 自动对齐仅进"候选集"；高风险实体（件号、安全件）**双人确认**后才成为 fact。
2. 对齐置信度 < 0.9 强制人工。
3. 对齐错误可一键回滚并触发受影响子图重算。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from vnokh.domain.enums import AlignmentStatus, EdgeType, NodeType
from vnokh.domain.models import AlignmentRecord, GraphEdge, GraphNode

#: 对齐置信度阈值（G-RAG-4）
AUTO_CONFIRM_THRESHOLD = 0.9
#: 高风险节点类型（件号、安全件）—— 需双人确认
HIGH_RISK_NODE_TYPES: frozenset[NodeType] = frozenset({NodeType.PART, NodeType.TOOL})
#: 安全相关部件名称关键词 —— 命中即视为高风险
SAFETY_PART_KEYWORDS: tuple[str, ...] = (
    "高压", "电池包", "气囊", "安全带", "制动", "刹车", "转向", "燃油", "氧传感器",
    "安全气囊", "srs", "pdu", "配电盒",
)


@dataclass(frozen=True, slots=True)
class AlignmentCandidate:
    """一个对齐候选。"""

    node_id: str
    node_name: str
    score: float
    reason: str = ""


@dataclass
class AlignmentOutcome:
    """对齐结果。"""

    mention: str
    target_node_id: str | None
    confidence: float
    status: AlignmentStatus
    high_risk: bool
    candidates: tuple[AlignmentCandidate, ...] = ()
    reason: str = ""

    @property
    def is_confirmed(self) -> bool:
        """是否已成为可用于 fact 边的规范实体。"""
        return self.status in (
            AlignmentStatus.AUTO_CONFIRMED,
            AlignmentStatus.DUAL_CONFIRMED,
        )


class EntityAlignmentService:
    """实体对齐服务。

    对齐策略（TA-64）：词典 + 向量相似 + 规则（年款/件号强约束）+ 双人确认。
    """

    def __init__(
        self,
        *,
        auto_confirm_threshold: float = AUTO_CONFIRM_THRESHOLD,
        high_risk_node_types: frozenset[NodeType] = HIGH_RISK_NODE_TYPES,
    ) -> None:
        self._threshold = auto_confirm_threshold
        self._high_risk_types = high_risk_node_types
        self._nodes: dict[str, GraphNode] = {}
        self._records: dict[str, AlignmentRecord] = {}
        self._vector_index: dict[str, list[float]] = {}

    # ---------- 注册 ----------
    def register_node(self, node: GraphNode, vector: list[float] | None = None) -> None:
        self._nodes[node.node_id] = node
        if vector is not None:
            self._vector_index[node.node_id] = vector

    def is_high_risk(self, node: GraphNode) -> bool:
        """高风险判定：件号类实体 + 安全件（PRD G-RAG-4）。

        - 件号实体：节点带 ``part_no`` 属性（件号错一位 = 装不上）。
        - 安全件：PART/TOOL 类型且名称命中安全关键词（高压/气囊/制动/燃油…）。
        - 非件号、非安全件的普通零部件（如空调滤芯）走常规置信度阈值。
        """
        if node.props.get("part_no"):
            return True
        if node.node_type not in self._high_risk_types:
            return False
        name = node.name.lower()
        return any(kw.lower() in name for kw in SAFETY_PART_KEYWORDS)

    # ---------- 对齐 ----------
    def align(
        self,
        mention: str,
        candidates: list[AlignmentCandidate],
        *,
        context_variant_id: str | None = None,
    ) -> AlignmentOutcome:
        """把一个 mention 对齐到规范实体。

        - 无候选 → REJECTED
        - 最佳候选 < 阈值 → PENDING_REVIEW（强制人工）
        - 高风险实体（件号 / 安全件）→ PENDING_REVIEW（双人确认）
        - 否则 → AUTO_CONFIRMED
        """
        if not candidates:
            return AlignmentOutcome(
                mention=mention,
                target_node_id=None,
                confidence=0.0,
                status=AlignmentStatus.REJECTED,
                high_risk=False,
                reason="无候选实体",
            )

        ordered = sorted(candidates, key=lambda c: -c.score)
        best = ordered[0]
        node = self._nodes.get(best.node_id)
        high_risk = self.is_high_risk(node) if node is not None else False

        # 构型强约束：候选的构型与上下文冲突 → 直接降级人工
        variant_mismatch = False
        if context_variant_id and node is not None:
            node_variant = node.props.get("variant_id")
            if node_variant and node_variant != context_variant_id:
                variant_mismatch = True

        if variant_mismatch:
            status = AlignmentStatus.PENDING_REVIEW
            reason = "候选构型与当前构型不一致，强制人工确认"
        elif best.score < self._threshold:
            status = AlignmentStatus.PENDING_REVIEW
            reason = f"置信度 {best.score:.2f} < {self._threshold}，强制人工确认"
        elif high_risk:
            status = AlignmentStatus.PENDING_REVIEW
            reason = "高风险实体（件号/安全件），需双人确认（G-RAG-4）"
        else:
            status = AlignmentStatus.AUTO_CONFIRMED
            reason = f"置信度 {best.score:.2f} ≥ {self._threshold}，自动确认"

        return AlignmentOutcome(
            mention=mention,
            target_node_id=best.node_id,
            confidence=best.score,
            status=status,
            high_risk=high_risk,
            candidates=tuple(ordered),
            reason=reason,
        )

    def dual_confirm(self, alignment_id: str, reviewer_1: str, reviewer_2: str) -> AlignmentRecord:
        """双人确认（FR-5.4 / API-5）。两名审核人必须不同。"""
        record = self._records[alignment_id]
        if reviewer_1 == reviewer_2:
            raise ValueError("双人确认要求两名不同的审核人")
        record.reviewer_1 = reviewer_1
        record.reviewer_2 = reviewer_2
        record.status = AlignmentStatus.DUAL_CONFIRMED
        return record

    def record(self, outcome: AlignmentOutcome, alignment_id: str) -> AlignmentRecord:
        """登记一条对齐记录。"""
        record = AlignmentRecord(
            alignment_id=alignment_id,
            mention=outcome.mention,
            target_node_id=outcome.target_node_id or "",
            confidence=outcome.confidence,
            status=outcome.status,
            high_risk=outcome.high_risk,
            candidate_set=[c.node_id for c in outcome.candidates],
        )
        self._records[alignment_id] = record
        return record

    def get_record(self, alignment_id: str) -> AlignmentRecord | None:
        return self._records.get(alignment_id)

    def pending_reviews(self) -> list[AlignmentRecord]:
        return [r for r in self._records.values() if r.status is AlignmentStatus.PENDING_REVIEW]

    # ---------- 回滚 ----------
    def rollback(self, alignment_id: str) -> list[GraphEdge]:
        """一键回滚对齐，并返回需要重算的受影响子图边。

        受影响子图 = 与被回滚目标节点相连的全部 fact 边（这些边的事实性依赖该对齐）。
        """
        record = self._records.get(alignment_id)
        if record is None:
            return []
        record.status = AlignmentStatus.REJECTED
        record.rolled_back = True
        return self.affected_edges(record.target_node_id)

    @staticmethod
    def affected_edges(node_id: str) -> list[GraphEdge]:
        """受影响边计算（需由图库实现提供边集合时使用）。"""
        return []


class AffectedSubgraphCalculator:
    """受影响子图计算器：给定图库与节点，返回需重算的 fact 边。"""

    def __init__(self, store) -> None:
        self._store = store

    def compute(self, node_id: str, *, as_of: dt.date | None = None) -> list[GraphEdge]:
        edges = self._store.incident_edges(node_id)
        return [
            e
            for e in edges
            if e.edge_type is EdgeType.FACT and (as_of is None or e.is_valid_at(as_of))
        ]
