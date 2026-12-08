"""FR-5.4 / G-RAG-4 实体对齐闸门 —— 把对齐接进建图流水线。

**为什么需要这一层（技术债缺口）**：

G-RAG-4 铁律原文：

> 车型/零件号/DTC/部件别名的实体对齐，**自动对齐仅进"候选集"**；
> 高风险实体（件号、安全件）**双人确认**后成为 fact；
> 对齐置信度 < 0.9 强制人工；**对齐错误可一键回滚并触发受影响子图重算**。

此前 `EntityAlignmentService` **从未被流水线调用** —— 后果是：

1. 高风险实体（带 ``part_no`` 的件号 / 安全件如高压配电盒）**未经双人确认
   就能直接产出 fact 边** → 铁律形同虚设；
2. ``pending_alignments`` 队列**恒空** → 文档永远直接进 ``aligned``，
   人工复核无从谈起；
3. ``/v1/align/review`` 永远 404（没有可确认的记录）；
4. 没有回滚路径 → 对齐错了只能全量重建（FR-5.4 的"一键回滚"未实现）。

**对齐要解决的真问题**：同一实体在不同文档/不同抽取器下的**不同写法**
（"大电瓶" vs "12V 蓄电池" vs "蓄电池总成"）必须归并到**同一个规范实体**，
否则整张子图被污染（PRD 15.1 风险 #2）。所以对齐的候选集来自
**已有规范实体注册表**（图库中已存在的节点），而不是实体自己。

**判定顺序**（与 PRD 6.9 流程图 D→D1→D2/D3 一致）：

| # | 情形 | 判定 | 后果 |
|---|---|---|---|
| 1 | 归一化名精确命中注册表 | AUTO_CONFIRMED | **归并**到既有节点（不新建） |
| 2 | 别名命中（词典登记过） | AUTO_CONFIRMED | 归并到既有节点 |
| 3 | 模糊命中但置信度 < 0.9 | PENDING_REVIEW | **强制人工** |
| 4 | 命中的是高风险实体（件号/安全件） | PENDING_REVIEW | **双人确认** |
| 5 | 无候选（新实体）且非高风险 | AUTO_CONFIRMED | 新建节点，**进候选集**待抽检 |
| 6 | 无候选且高风险 | PENDING_REVIEW | **双人确认**后才可建节点 |
| 7 | 候选构型与当前构型冲突 | PENDING_REVIEW | 强制人工 |

**关键语义**：即便判定为 AUTO_CONFIRMED，该实体也只进**候选集**；
只有 DUAL_CONFIRMED 的实体才能支撑 **fact 边**。
未确认实体支撑的边一律降级为 ``inferred``（G-RAG-1：事实边必须可信可溯源）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from vnokh.domain.enums import AlignmentStatus, EdgeType, NodeType
from vnokh.domain.models import AlignmentRecord, GraphEdge, GraphNode

#: 安全相关部件名称关键词（与 alignment 服务共享，避免两处口径漂移）
from vnokh.services.alignment import (
    AUTO_CONFIRM_THRESHOLD,
    SAFETY_PART_KEYWORDS,
    AlignmentCandidate,
    EntityAlignmentService,
)
from vnokh.services.extraction import normalize_key

#: 模糊匹配的最低分（低于此分视为"无候选"）
MIN_FUZZY_SCORE = 0.5


@dataclass
class AlignmentGateResult:
    """一次对齐闸门的结果。"""

    #: 被判定为需人工复核的实体（节点 id）
    pending: list[str] = field(default_factory=list)
    #: 被拒收的实体（节点 id）
    rejected: list[str] = field(default_factory=list)
    #: 已自动确认的实体（节点 id）
    auto_confirmed: list[str] = field(default_factory=list)
    #: 已双人确认的实体（节点 id）
    dual_confirmed: list[str] = field(default_factory=list)
    #: 归并到既有节点的映射：抽取节点 id → 规范节点 id
    merged_into: dict[str, str] = field(default_factory=dict)
    #: 登记的对齐记录
    records: list[AlignmentRecord] = field(default_factory=list)
    #: 警告信息
    warnings: list[str] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return bool(self.pending)

    @property
    def unconfirmed(self) -> set[str]:
        """未经双人确认的实体集合 —— 其支撑的边不得为 fact。"""
        return set(self.pending) | set(self.rejected)


class AlignmentGate:
    """G-RAG-4 对齐闸门 —— 决定实体能否支撑 fact 边。"""

    def __init__(
        self,
        service: EntityAlignmentService | None = None,
        *,
        auto_confirm_threshold: float = AUTO_CONFIRM_THRESHOLD,
    ) -> None:
        self._service = service or EntityAlignmentService()
        self._threshold = auto_confirm_threshold

    @property
    def service(self) -> EntityAlignmentService:
        return self._service

    # ---------- 主判定 ----------
    def check(
        self,
        nodes: dict[str, GraphNode],
        *,
        registry: dict[str, GraphNode] | None = None,
        context_variant_id: str | None = None,
        doc_id: str = "",
        candidates_for=None,
    ) -> AlignmentGateResult:
        """对一批抽取实体做对齐判定。

        Parameters
        ----------
        nodes:
            本次抽取得到的节点（按 node_id 索引）。
        registry:
            **规范实体注册表** —— 图库中已存在的节点（按 node_id 索引）。
            对齐的候选集来自这里：只有能归并到既有实体、或确属新实体时，
            判定才有意义。缺省为空表（全部视为新实体）。
        context_variant_id:
            当前构型 —— 候选构型与之冲突即强制人工（TA-64 年款强约束）。
        doc_id:
            来源文档 id（用于生成对齐记录 id）。
        candidates_for:
            可选的候选生成器 ``(node) -> list[AlignmentCandidate]``。
            缺省用注册表匹配；接向量相似路时注入自定义生成器
            （TA-64：词典 + 向量相似 + 规则）。
        """
        result = AlignmentGateResult()
        registry = registry or {}

        for node_id, node in nodes.items():
            # 规范实体注册到对齐服务（供高风险判定按节点属性查）
            self._service.register_node(node)

            candidates = (
                candidates_for(node)
                if candidates_for is not None
                else self._candidates(node, registry)
            )
            outcome = self._service.align(
                node.name,
                candidates,
                context_variant_id=context_variant_id,
            )
            alignment_id = self._alignment_id(doc_id, node_id)
            record = self._service.record(outcome, alignment_id)
            result.records.append(record)

            if outcome.status is AlignmentStatus.REJECTED:
                result.rejected.append(node_id)
                node.alignment_status = AlignmentStatus.REJECTED
                node.props["alignment_reject_reason"] = outcome.reason
                result.warnings.append(
                    f"实体 {node_id} 对齐被拒收：{outcome.reason}"
                )
                continue

            if outcome.status is AlignmentStatus.PENDING_REVIEW:
                result.pending.append(node_id)
                # 节点本身标注待复核 —— 图谱里能看出"这个实体还没确认"
                node.alignment_status = AlignmentStatus.PENDING_REVIEW
                node.props["alignment_pending_reason"] = outcome.reason
                result.warnings.append(
                    f"实体 {node_id} 对齐待人工确认：{outcome.reason}"
                )
                continue

            if outcome.status is AlignmentStatus.DUAL_CONFIRMED:
                result.dual_confirmed.append(node_id)
                continue

            result.auto_confirmed.append(node_id)
            # 归并到既有规范实体 → 抽取侧节点 id 映射到规范节点 id
            if outcome.target_node_id and outcome.target_node_id != node_id:
                result.merged_into[node_id] = outcome.target_node_id

        return result

    # ---------- 候选生成 ----------
    def _candidates(
        self, node: GraphNode, registry: dict[str, GraphNode]
    ) -> list[AlignmentCandidate]:
        """从规范实体注册表生成对齐候选。

        打分规则（确定性、可复现）：

        - **精确命中**（归一化名完全相同）→ 1.0
        - **别名命中**（注册节点带 ``aliases`` 属性且命中）→ 0.95
        - **包含关系**（一方是另一方的前缀/子串，且长度 ≥ 3）→ 0.6
          （低于 0.9 阈值 → 强制人工，正是 G-RAG-4 想要的"疑似对齐"）
        - 否则 → 无候选
        """
        if not registry:
            # 无注册表 → 该实体是新实体（自匹配，交给高风险规则判定）
            return [
                AlignmentCandidate(
                    node_id=node.node_id,
                    node_name=node.name,
                    score=1.0,
                    reason="新实体（注册表中无同名项）",
                )
            ]

        key = normalize_key(node.name)
        candidates: list[AlignmentCandidate] = []

        for reg_id, reg in registry.items():
            reg_key = normalize_key(reg.name)
            if reg_key == key:
                candidates.append(
                    AlignmentCandidate(
                        node_id=reg_id,
                        node_name=reg.name,
                        score=1.0,
                        reason="规范名精确匹配",
                    )
                )
                continue

            aliases = reg.props.get("aliases") or []
            for alias in aliases:
                if normalize_key(str(alias)) == key:
                    candidates.append(
                        AlignmentCandidate(
                            node_id=reg_id,
                            node_name=reg.name,
                            score=0.95,
                            reason=f"别名匹配（{alias}）",
                        )
                    )
                    break

            if not candidates and len(key) >= 3 and len(reg_key) >= 3:
                if key in reg_key or reg_key in key:
                    candidates.append(
                        AlignmentCandidate(
                            node_id=reg_id,
                            node_name=reg.name,
                            score=0.6,
                            reason="包含关系（疑似对齐）",
                        )
                    )

        if not candidates:
            # 注册表里没有 → 新实体
            return [
                AlignmentCandidate(
                    node_id=node.node_id,
                    node_name=node.name,
                    score=1.0,
                    reason="新实体（注册表中无可对齐项）",
                )
            ]
        return candidates

    # ---------- 确认后升级 ----------
    def promote(
        self, alignment_id: str, store
    ) -> list[GraphEdge]:
        """双人确认后，把因该对齐而被降级的 fact 边**恢复为 fact**。

        这是闸门的**闭环**：确认前 fact → inferred（不可作事实依据），
        确认后 inferred → fact（恢复可作事实依据）。不做这一步，
        "双人确认"就只是改了状态而没有实际效果。

        只升级**因该对齐**降级的边（``alignment_pending`` 命中该节点），
        不碰其他降级来源（如 SEC-2 投毒降级、置信度降级）。
        """
        record = self._service.get_record(alignment_id)
        if record is None:
            return []
        if record.status is not AlignmentStatus.DUAL_CONFIRMED:
            return []

        promoted: list[GraphEdge] = []
        for edge in store.incident_edges(record.target_node_id):
            if edge.edge_type is not EdgeType.INFERRED:
                continue
            pending = edge.props.get("alignment_pending") or []
            if record.target_node_id not in pending:
                continue  # 降级原因不是这条对齐 → 不动
            edge.edge_type = EdgeType.FACT
            edge.props.pop("alignment_pending", None)
            edge.props["alignment_confirmed"] = alignment_id
            promoted.append(edge)
        if promoted:
            store.upsert_edges(promoted)
        return promoted

    # ---------- 回滚 ----------
    def rollback(self, alignment_id: str, store) -> list[GraphEdge]:
        """一键回滚对齐，并返回**受影响子图**（需重算的 fact 边）。

        FR-5.4 原文："对齐错误一键回滚 + 受影响子图重算"。

        回滚后：该实体的对齐状态置 REJECTED，其支撑的 fact 边**降级为
        inferred**（事实性依赖已不可信 → 不得再冒充事实，G-RAG-1），
        并返回这些边供调用方重算。
        """
        record = self._service.get_record(alignment_id)
        if record is None:
            return []
        record.status = AlignmentStatus.REJECTED
        record.rolled_back = True

        affected: list[GraphEdge] = []
        for edge in store.incident_edges(record.target_node_id):
            if edge.edge_type is EdgeType.FACT:
                edge.edge_type = EdgeType.INFERRED
                edge.props["alignment_rollback"] = alignment_id
                affected.append(edge)
        if affected:
            store.upsert_edges(affected)
        return affected

    # ---------- 辅助 ----------
    #: 件号形态：字母+数字+连字符（如 ``P-1108-01-A``）
    _PART_NO_PATTERN = re.compile(r"^[A-Z]{1,4}-\d{2,6}(?:-[A-Z0-9]{1,4}){0,3}$")

    @classmethod
    def is_high_risk_entity(cls, node: GraphNode) -> bool:
        """高风险实体判定（件号 / 安全件）。

        与 ``EntityAlignmentService.is_high_risk`` 同口径 —— 但这里对
        **尚未注册**的实体也能判定（服务版需要先注册）。

        额外补一条：**名字本身是件号形态**也算高风险 —— LLM 抽取路
        可能只给出件号名字而不填 ``part_no`` 属性，那种情况下漏判
        就等于"未经确认的件号直接成 fact 边"。
        """
        if node.props.get("part_no"):
            return True
        if node.node_type not in (NodeType.PART, NodeType.TOOL):
            return False
        if cls._PART_NO_PATTERN.match(node.name.strip().upper()):
            return True
        name = node.name.lower()
        return any(kw.lower() in name for kw in SAFETY_PART_KEYWORDS)

    @staticmethod
    def _alignment_id(doc_id: str, node_id: str) -> str:
        """对齐记录 id（确定性，便于幂等重放）。"""
        safe = node_id.replace(":", "_").replace("/", "_")
        return f"align-{doc_id or 'doc'}-{safe}"


__all__ = ["AlignmentGate", "AlignmentGateResult"]
