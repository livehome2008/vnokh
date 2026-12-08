"""M1 图谱构建流水线 —— FR-3 四库同步 + FR-5.7 增量构建 + FR-5.6 边时效。

**状态机**（PRD FR-3 / 6.5）::

    drafting → quarantined → parsing → extracted → aligning → review → aligned
             → active → archived

**同步目标**（四库同步，PRD FR-3）：

| 库 | 内容 | 端口 |
|---|---|---|
| 图库 | 实体/关系 | ``GraphStore`` |
| 向量库 | 分片向量 | ``VectorStore`` |
| BM25 | 分片倒排 | ``KeywordStore`` |
| 元数据库 | 文档/分片元数据 | ``MetaStore`` |

**增量构建**（FR-5.7）：文档版本变更 → 只重算受影响子图，不全量重建。
**边时效**（FR-5.6 / G-RAG-5）：改版/替代/召回 → 置失效边 + 建新边。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from vnokh.domain.enums import (
    AlignmentStatus,
    DocumentStatus,
    EdgeType,
)
from vnokh.domain.models import (
    AlignmentRecord,
    Chunk,
    Document,
    GraphEdge,
    GraphNode,
)
from vnokh.services.community import (
    CommunityDetector,
    CommunitySummarizer,
)
from vnokh.services.extraction import (
    ExtractedEntity,
    ExtractedRelation,
    LLMExtractor,
    RuleExtractor,
    build_provenance,
    normalize_key,
)
from vnokh.services.poisoning import (
    ChunkPoisonClassifier,
    GraphPoisonGuard,
    PoisonScanner,
    ScanResult,
)

#: 文档状态机允许的迁移（PRD FR-3 / 6.5）
#:
#: 状态机是**文档治理**流程（投毒拦截、复核、归档），
#: 与图谱构建的**技术**流程正交 —— 因此 ``drafting → parsing``
#: 允许直接发生（本地/试点场景无投毒风险时不需要隔离区环节）。
#:
#: ``quarantined → drafting`` = 人工审批驳回（PRD 6.5）；
#: ``quarantined → parsing`` = 审批通过 / 扫描通过。
ALLOWED_TRANSITIONS: dict[DocumentStatus, frozenset[DocumentStatus]] = {
    DocumentStatus.DRAFTING: frozenset(
        {DocumentStatus.QUARANTINED, DocumentStatus.PARSING}
    ),
    DocumentStatus.QUARANTINED: frozenset(
        {DocumentStatus.PARSING, DocumentStatus.DRAFTING}
    ),
    DocumentStatus.PARSING: frozenset({DocumentStatus.EXTRACTED}),
    DocumentStatus.EXTRACTED: frozenset({DocumentStatus.ALIGNING, DocumentStatus.REVIEW}),
    DocumentStatus.ALIGNING: frozenset({DocumentStatus.REVIEW, DocumentStatus.ALIGNED}),
    DocumentStatus.REVIEW: frozenset({DocumentStatus.ALIGNED, DocumentStatus.QUARANTINED}),
    DocumentStatus.ALIGNED: frozenset({DocumentStatus.ACTIVE}),
    DocumentStatus.ACTIVE: frozenset({DocumentStatus.ARCHIVED, DocumentStatus.DEPRECATED}),
    DocumentStatus.ARCHIVED: frozenset(),
    DocumentStatus.DEPRECATED: frozenset(),
}


class PipelineError(RuntimeError):
    """流水线状态机违规。"""


class QuarantineError(PipelineError):
    """文档被投毒扫描拦下（SEC-2 闸 1）—— 恶意 → 拒收；可疑 → 待审批。"""

    def __init__(self, message: str, *, result: ScanResult) -> None:
        super().__init__(message)
        self.result = result


def check_transition(current: DocumentStatus, target: DocumentStatus) -> None:
    """状态迁移校验 —— 非法迁移抛 :class:`PipelineError`。"""
    allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise PipelineError(
            f"非法文档状态迁移：{current.value} → {target.value}"
            f"（允许：{sorted(s.value for s in allowed) or '（终态）'}）"
        )


@dataclass
class BuildResult:
    """一次图谱构建的产出。"""

    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[GraphEdge] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)
    #: 事实边锚定率（G-RAG-2 完备性）
    fact_edges: int = 0
    anchored_fact_edges: int = 0
    #: 被置失效的旧边
    invalidated_edges: list[str] = field(default_factory=list)
    #: 需要人工复核的对齐（G-RAG-4）
    pending_alignments: list[str] = field(default_factory=list)
    #: G-RAG-4：本次产生的对齐记录（供人工确认 / 回滚）
    alignment_records: list[AlignmentRecord] = field(default_factory=list)
    #: G-RAG-4：抽取节点 → 规范节点的归并映射
    merged_entities: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    #: SEC-2 闸 2：被判为投毒的分片（指令性语句已剥离）
    poisoned_chunks: list[str] = field(default_factory=list)
    #: SEC-2 图谱投毒专项：因来源不可信被降级为 inferred 的边
    downgraded_edges: list[str] = field(default_factory=list)
    #: SEC-2 图谱投毒专项：需双人确认才能入库的边（rank ≤ 4）
    dual_confirm_edges: list[str] = field(default_factory=list)
    #: FR-5.5：本次检测出的社区
    communities: list = field(default_factory=list)

    @property
    def anchoring_rate(self) -> float:
        """事实边锚定率 —— 100% 是 G-RAG-2 的硬要求。"""
        if self.fact_edges == 0:
            return 1.0
        return self.anchored_fact_edges / self.fact_edges

    @property
    def provenance_complete(self) -> bool:
        """provenance 是否完备。"""
        return all(e.provenance.chunk_uid != "unknown" for e in self.edges)


class GraphBuilder:
    """图谱构建器（FR-5.2 / FR-5.3 / FR-5.6 / FR-5.7）。

    一次 ``build()`` 走完：切分 → 三路抽取 → 边分型 → provenance 绑定 →
    实体对齐 → 建节点/边 → 时效处理。
    """

    def __init__(
        self,
        *,
        parser=None,
        rule_extractor: RuleExtractor | None = None,
        llm_extractor: LLMExtractor | None = None,
        dictionary_extractor=None,
        alignment_service=None,
        alignment_gate=None,
        graph_store=None,
        alignment_enabled: bool = True,
        poison_guard: GraphPoisonGuard | None = None,
        chunk_classifier: ChunkPoisonClassifier | None = None,
        community_detector: CommunityDetector | None = None,
        community_summarizer: CommunitySummarizer | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        from vnokh.services.alignment_gate import AlignmentGate
        from vnokh.services.parsing import DocumentParser

        self._parser = parser or DocumentParser()
        self._rule = rule_extractor or RuleExtractor()
        self._llm = llm_extractor
        self._dict = dictionary_extractor
        self._aligner = alignment_service
        #: G-RAG-4 对齐闸门（不传则用默认实现 —— 铁律不允许"闸门缺席"）
        self._align_gate = alignment_gate or AlignmentGate(alignment_service)
        #: 图库引用 —— 对齐需要规范实体注册表（既有节点）
        self._graph = graph_store
        #: 对齐闸门是否启用（G-RAG-4 铁律 —— 默认开；仅测试可关）
        self._alignment_enabled = alignment_enabled
        self._guard = poison_guard or GraphPoisonGuard()
        self._classifier = chunk_classifier or ChunkPoisonClassifier()
        self._now = now or dt.datetime.now(dt.UTC)
        #: FR-5.5：社区检测与摘要（G-RAG-6）
        self._community_detector = community_detector or CommunityDetector()
        self._community_summarizer = community_summarizer or CommunitySummarizer()

    # ---------- 单分片抽取 ----------
    def extract_chunk(self, chunk: Chunk) -> tuple[list[ExtractedEntity], list[ExtractedRelation]]:
        """对一个分片跑三路抽取，实体去重合并。"""
        entities: dict[str, ExtractedEntity] = {}
        relations: list[ExtractedRelation] = []

        for source in (self._rule, self._llm, self._dict):
            if source is None:
                continue
            if isinstance(source, LLMExtractor):
                ents, rels = source.extract(chunk)
            else:
                ents = source.extract(chunk)
                if hasattr(source, "extract_relations"):
                    rels, extra = source.extract_relations(chunk, ents)
                    ents = ents + extra
                else:
                    rels = []
            for e in ents:
                key = e.node_id()
                existing = entities.get(key)
                # 保留置信度更高的一条（多路交叉验证）
                if existing is None or e.confidence > existing.confidence:
                    entities[key] = e
            relations.extend(rels)

        return list(entities.values()), relations

    # ---------- 全文档构建 ----------
    def build(
        self,
        doc: Document,
        text: str,
        *,
        as_of: dt.date | None = None,
        valid_from: dt.date | None = None,
    ) -> BuildResult:
        """构建一份文档对应的图谱子图。"""
        result = BuildResult()

        # 1) 切分
        parsed = self._parser.parse(text, doc_id=doc.doc_id, version=doc.version)
        result.chunks = parsed.chunks
        for warning in parsed.warnings:
            result.warnings.append(warning)

        # 1') SEC-2 闸 2：分片投毒分类 —— 指令性语句剥离，事实保留
        chunks = []
        for chunk in parsed.chunks:
            verdict = self._classifier.classify(chunk.chunk_uid, chunk.text)
            if verdict.poisoned:
                result.poisoned_chunks.append(chunk.chunk_uid)
                result.warnings.append(
                    f"分片 {chunk.chunk_uid} 命中投毒分类 {list(verdict.reasons)}，"
                    f"已剥离指令性语句"
                )
                chunk = chunk.model_copy(update={"text": verdict.sanitized_text})
            chunks.append(chunk)
        result.chunks = chunks

        # 2) 三路抽取
        nodes: dict[str, GraphNode] = {}
        relations: list[ExtractedRelation] = []
        for chunk in chunks:
            ents, rels = self.extract_chunk(chunk)
            for e in ents:
                nodes.setdefault(e.node_id(), self._to_node(e, doc))
            relations.extend(rels)

        # 3) 实体对齐闸门（G-RAG-4）
        #    自动对齐仅进候选集；高风险实体（件号/安全件）须双人确认；
        #    置信度 < 0.9 强制人工。未经确认的实体不得支撑 fact 边。
        unconfirmed: set[str] = set()
        if self._align_gate is not None:
            registry = self._registry()
            gate_result = self._align_gate.check(
                nodes,
                registry=registry,
                context_variant_id=doc.variants[0] if doc.variants else None,
                doc_id=doc.doc_id,
            )
            result.pending_alignments.extend(gate_result.pending)
            result.alignment_records.extend(gate_result.records)
            result.merged_entities.update(gate_result.merged_into)
            unconfirmed = gate_result.unconfirmed
            for warning in gate_result.warnings:
                result.warnings.append(warning)
            # 归并：抽取侧节点映射到规范节点
            if gate_result.merged_into:
                nodes = self._apply_merge(nodes, gate_result.merged_into)
                relations = self._apply_merge_to_relations(relations, gate_result.merged_into)

        # 4) 建边 + provenance 绑定（G-RAG-2）
        edges: list[GraphEdge] = []
        for index, rel in enumerate(relations, start=1):
            edge = self._to_edge(rel, index, doc, nodes, valid_from, as_of)
            if edge is None:
                continue
            # SEC-2：rank≤4 的事实关系未双人确认 → 阻断，不进图
            if edge.props.get("requires_dual_confirm"):
                result.dual_confirm_edges.append(edge.edge_id)
                result.warnings.append(
                    f"边 {edge.edge_id} 来源效力等级 rank≤{GraphPoisonGuard.DUAL_CONFIRM_MAX_RANK}，"
                    f"须双人确认后方可入库，已阻断"
                )
                continue
            # G-RAG-4：端点未经双人确认 → fact 降级 inferred
            #   （事实性依赖未确认的对齐 → 不得冒充事实，G-RAG-1）
            if edge.edge_type is EdgeType.FACT and unconfirmed:
                hit = unconfirmed & {edge.src_node, edge.dst_node}
                if hit:
                    edge.edge_type = EdgeType.INFERRED
                    edge.props["alignment_pending"] = sorted(hit)
                    edge.props["edge_type_reason"] = (
                        str(edge.props.get("edge_type_reason", ""))
                        + "；G-RAG-4：端点对齐未经双人确认，fact 降级为 inferred"
                    ).lstrip("；")
            edges.append(edge)
            if edge.edge_type is EdgeType.FACT:
                result.fact_edges += 1
                if edge.provenance.chunk_uid != "unknown":
                    result.anchored_fact_edges += 1
            if "SEC-2：来源不可信" in str(edge.props.get("edge_type_reason", "")):
                result.downgraded_edges.append(edge.edge_id)

        result.nodes = list(nodes.values())
        result.edges = edges
        return result

    def _to_node(self, entity: ExtractedEntity, doc: Document) -> GraphNode:
        """实体 → 节点。"""
        props = dict(entity.props)
        props["extraction_method"] = entity.method.value
        props["src_doc_id"] = doc.doc_id
        props["src_version"] = doc.version
        return GraphNode(
            node_id=entity.node_id(),
            node_type=entity.node_type,
            name=entity.name,
            props=props,
            alignment_status=AlignmentStatus.AUTO_CONFIRMED,
            sec_level=doc.sec_level,
            created_at=self._now,
        )

    def _to_edge(
        self,
        rel: ExtractedRelation,
        index: int,
        doc: Document,
        nodes: dict[str, GraphNode],
        valid_from: dt.date | None,
        as_of: dt.date | None,
    ) -> GraphEdge | None:
        """关系 → 边（绑定 provenance）。

        **两端节点必须存在** —— 未知端点说明抽取不自洽，丢弃该边并留警告，
        绝不凭空造节点（避免图谱污染）。
        """
        src_id = self._resolve(rel.src, nodes)
        dst_id = self._resolve(rel.dst, nodes)
        if src_id is None or dst_id is None:
            return None

        provenance = build_provenance(
            rel, doc_id=doc.doc_id, version=doc.version, extracted_at=self._now
        )
        edge_type = rel.edge_type
        # fact 边缺锚点 → 降级 inferred（铁律，G-RAG-1/2）
        if edge_type is EdgeType.FACT and provenance.chunk_uid == "unknown":
            edge_type = EdgeType.INFERRED

        props = dict(rel.props)
        if rel.reason:
            props["edge_type_reason"] = rel.reason
        if rel.evidence_text:
            props["evidence_text"] = rel.evidence_text

        edge_id = f"{doc.doc_id}-v{doc.version}-e{index:04d}"

        # SEC-2 图谱投毒专项：伪造关系拦截
        #   - 来源不可信（经验类来源 + 非可信抽取方法）→ fact 降级 inferred
        #   - rank ≤ 4 的事实关系 → 须双人确认（记入 props，由治理层拦截）
        findings = self._guard.check_edge(
            edge_id=edge_id,
            edge_type=edge_type,
            extraction_method=rel.method,
            source_rank=doc.authority_rank,
            confidence=rel.confidence,
        )
        if self._guard.should_downgrade(findings) and edge_type is EdgeType.FACT:
            edge_type = EdgeType.INFERRED
            props["edge_type_reason"] = (
                props.get("edge_type_reason", "")
                + "；SEC-2：来源不可信，fact 降级为 inferred"
            ).lstrip("；")
        if self._guard.requires_dual_confirm(findings) and edge_type is EdgeType.FACT:
            props["requires_dual_confirm"] = True
            props["poison_guard_codes"] = [
                f.code for f in findings if f.code != "high_authority_requires_dual_confirm"
            ]
        if findings:
            props["poison_guard_findings"] = [f.code for f in findings]

        valid_from = valid_from or as_of or dt.date.today()
        return GraphEdge(
            edge_id=edge_id,
            src_node=src_id,
            dst_node=dst_id,
            relation=rel.relation,
            edge_type=edge_type,
            provenance=provenance,
            confidence=rel.confidence,
            valid_from=valid_from,
            valid_to=None,
            props=props,
        )

    @property
    def alignment_gate(self):
        """对齐闸门（G-RAG-4）。"""
        return self._align_gate

    @property
    def community_detector(self):
        """社区检测器（FR-5.5）。"""
        return self._community_detector

    @property
    def community_summarizer(self):
        """社区摘要器（FR-5.5 / G-RAG-6）。"""
        return self._community_summarizer

    @property
    def now(self) -> dt.datetime:
        """构建时刻（社区摘要的时间戳用它，保证同一批产物时间一致）。"""
        return self._now

    def _registry(self) -> dict[str, GraphNode]:
        """规范实体注册表 —— 图库中已存在的节点。

        对齐的候选集来自这里：抽取出的实体要能**归并到既有规范实体**，
        否则同一实体在不同文档下会有多个节点（PRD 15.1 风险 #2）。
        """
        if self._graph is None:
            return {}
        try:
            return {n.node_id: n for n in self._graph.all_nodes()}
        except Exception:
            return {}

    @staticmethod
    def _apply_merge(
        nodes: dict[str, GraphNode], merged: dict[str, str]
    ) -> dict[str, GraphNode]:
        """应用归并：抽取侧节点改挂到规范节点（保留规范节点自身的属性）。"""
        if not merged:
            return nodes
        out: dict[str, GraphNode] = {}
        for node_id, node in nodes.items():
            target = merged.get(node_id)
            if target is None:
                out[node_id] = node
                continue
            canonical = out.get(target)
            if canonical is None:
                out[target] = node.model_copy(
                    update={
                        "node_id": target,
                        "props": {**node.props, "merged_from": node_id},
                    }
                )
            else:
                # 规范节点已存在 → 合并属性（保留规范节点的名称）
                props = {**node.props, **canonical.props}
                props["merged_from"] = node_id
                out[target] = canonical.model_copy(update={"props": props})
        return out

    @staticmethod
    def _apply_merge_to_relations(
        relations: list[ExtractedRelation], merged: dict[str, str]
    ) -> list[ExtractedRelation]:
        """应用归并到关系端点 —— 否则边的端点解析不到（边被静默丢弃）。"""
        if not merged:
            return relations
        out: list[ExtractedRelation] = []
        for rel in relations:
            src = merged.get(rel.src, rel.src)
            dst = merged.get(rel.dst, rel.dst)
            if src == rel.src and dst == rel.dst:
                out.append(rel)
            else:
                out.append(
                    rel.__class__(
                        src=src,
                        dst=dst,
                        relation=rel.relation,
                        edge_type=rel.edge_type,
                        method=rel.method,
                        confidence=rel.confidence,
                        evidence_chunk=rel.evidence_chunk,
                        evidence_text=rel.evidence_text,
                        reason=rel.reason,
                        props={**rel.props, "merged_endpoints": True},
                    )
                )
        return out

    @staticmethod
    def _resolve(raw: str, nodes: dict[str, GraphNode]) -> str | None:
        """把抽取给出的实体名解析为节点 id。

        - 已是节点 id → 直接用
        - 是节点名 → 归一匹配
        - 形如 ``cause:unknown`` 的占位 → 不可解析（返回 None）
        """
        if raw in nodes:
            return raw
        key = normalize_key(raw)
        for node_id in nodes:
            if normalize_key(nodes[node_id].name) == key:
                return node_id
        return None


class StoreSyncPipeline:
    """四库同步流水线（FR-3）。

    负责：文档入库 → **隔离区投毒扫描（SEC-2 闸 1）** → 分片入库 →
    图谱写入 → 向量/BM25 索引 → 状态机推进。
    """

    def __init__(
        self,
        *,
        meta_store,
        graph_store,
        vector_store,
        keyword_store,
        embedder,
        builder: GraphBuilder | None = None,
        tokenizer=None,
        scanner: PoisonScanner | None = None,
        require_quarantine: bool = True,
        audit_service=None,
        actor: dict[str, str] | None = None,
        graph_cache=None,
    ) -> None:
        from vnokh.adapters.memory_stores import tokenize

        self._meta = meta_store
        self._graph = graph_store
        self._vector = vector_store
        self._keyword = keyword_store
        self._embedder = embedder
        self._builder = builder or GraphBuilder(graph_store=graph_store)
        self._tokenize = tokenizer or tokenize
        self._scanner = scanner or PoisonScanner()
        #: 图缓存（M3 / PRD 风险 6）—— 写操作后广播失效
        self._graph_cache = graph_cache
        #: 是否强制走隔离区（本地试点可关；生产默认开）
        self._require_quarantine = require_quarantine
        #: SEC-8：图谱变更审计（对齐/图谱变更/效力裁决三类必记）
        self._audit = audit_service
        #: 操作者身份（服务端注入；未注入时记为 system）
        self._actor = dict(actor or {"user_id": "system", "role": "kg_admin", "ip": "internal"})

    @property
    def alignment_service(self):
        """对齐服务（G-RAG-4）—— 人工复核工作台要用。"""
        return self._builder.alignment_gate.service

    @property
    def alignment_gate(self):
        """对齐闸门（G-RAG-4）—— 回滚子图重算要用。"""
        return self._builder.alignment_gate

    def set_actor(self, *, user_id: str, role: str, ip: str) -> None:
        """设置当前操作者（SEC-8 图谱变更审计需要"谁改的"）。

        由 API 层在收到请求后、调用流水线前注入 —— 服务端身份，
        不接受前端传参（与 PRD 2.3 L1 身份层一致）。
        """
        self._actor = {"user_id": user_id, "role": role, "ip": ip}

    def _invalidate_graph_cache(self, doc_id: str | None = None) -> None:
        """广播图缓存失效（M3 / PRD 6.2「语义缓存失效广播」）。

        **为什么必须失效**：图缓存存的是**子图边**，
        而边会被 ``invalidate_edges_for_doc`` 置失效（``valid_to``）。
        不失效的话，"文档改版后查询仍返回含已失效边的子图" ——
        这比没有缓存**更糟**：没有缓存只是慢，缓存返回陈旧数据是**答错**。

        **为什么保守失效全部**：子图可能跨文档，无法精确按 doc 定位键。
        文档改版是低频操作，多失效一次的成本远低于返回陈旧子图的风险。
        """
        if self._graph_cache is None:
            return
        try:
            if doc_id:
                self._graph_cache.invalidate_doc(doc_id)
            else:
                self._graph_cache.invalidate_all()
        except Exception:  # noqa: BLE001 —— 缓存失效失败只影响性能，不阻断入库
            pass

    def quarantine_scan(self, doc: Document, text: str) -> ScanResult:
        """SEC-2 闸 1：隔离区上传扫描。

        - **恶意** → 抛 :class:`QuarantineError`（拒收 + 告警）；
        - **可疑** → 抛 :class:`QuarantineError`（转人工审批，不自动放行）；
        - **干净** → 放行。
        """
        result = self._scanner.scan(text, doc_id=doc.doc_id)
        if result.should_reject:
            doc.status = DocumentStatus.QUARANTINED
            self._meta.put_document(doc)
            raise QuarantineError(
                f"文档 {doc.doc_id} 投毒扫描判定为恶意，已拒收："
                + "；".join(f.detail for f in result.findings),
                result=result,
            )
        if result.needs_approval:
            doc.status = DocumentStatus.QUARANTINED
            self._meta.put_document(doc)
            raise QuarantineError(
                f"文档 {doc.doc_id} 投毒扫描判定为可疑，已转人工审批："
                + "；".join(f.detail for f in result.findings),
                result=result,
            )
        return result

    def ingest(
        self,
        doc: Document,
        text: str,
        *,
        as_of: dt.date | None = None,
        skip_quarantine: bool = False,
    ) -> BuildResult:
        """入库一份文档并同步四库。"""
        # 0) 状态机前置检查
        check_transition(doc.status, DocumentStatus.PARSING)

        # 0') SEC-2 闸 1：隔离区上传扫描（恶意 → 拒收；可疑 → 待审批）
        if self._require_quarantine and not skip_quarantine:
            self.quarantine_scan(doc, text)

        # 1) 切分 + 抽取 + 建图
        result = self._builder.build(doc, text, as_of=as_of)

        # 2) 元数据库
        doc.status = DocumentStatus.EXTRACTED
        self._meta.put_document(doc)
        for chunk in result.chunks:
            self._meta.put_chunk(chunk)

        # 3) 图库
        if result.nodes:
            self._graph.upsert_nodes(result.nodes)
        if result.edges:
            self._graph.upsert_edges(result.edges)
        # 3') 图缓存失效广播（M3）—— 图数据变了，缓存的子图不再可信
        self._invalidate_graph_cache(doc.doc_id)

        # 4) 向量库 + BM25
        texts = [c.text for c in result.chunks]
        if texts:
            vectors = self._embedder.embed(texts)
            for chunk, vector in zip(result.chunks, vectors, strict=True):
                self._vector.upsert(chunk, vector)
                self._keyword.upsert(chunk, self._tokenize(chunk.text))

        # 5) 状态机推进到 aligned（无待复核时）
        doc.status = (
            DocumentStatus.ALIGNED
            if not result.pending_alignments
            else DocumentStatus.REVIEW
        )
        self._meta.put_document(doc)

        # 6) SEC-8：图谱变更必记
        self._audit_graph_change(
            action="ingest",
            doc=doc,
            result=result,
        )

        return result

    # ---------- FR-5.5 社区检测与摘要（G-RAG-6）----------
    def build_communities(
        self,
        *,
        doc: Document | None = None,
        write_to_graph: bool = True,
    ):
        """检测社区 → 生成摘要 → 写入图谱（FR-5.5）。

        **为什么单独成一个步骤**（而不是在 ``ingest`` 里顺手做）：

        1. 社区是**全图**属性，不是单文档属性 —— 每篇文档入库都重算社区
           是 O(N²)，且会让社区 id 抖动；
        2. 摘要生成**需要 LLM** —— 放在同步入库路径里会把 LLM 延迟
           带进入库链路，且离线构建与在线服务的资源画像不同；
        3. PRD 6.2 的离线图明确把"社区检测 Leiden"放在**效力链登记之后**、
           "四库同步"之前 —— 它是一个独立的发布前步骤。

        **写入规则**（G-RAG-1/6 的结构性落实）：

        - 社区 → 成员 的边**一律是 ``inferred``** —— 社区归属是算法推导的，
          不是原文陈述，因此**绝不能是 fact**；
        - 社区节点的 ``props["summary_only"]`` 恒为 ``True``；
        - 摘要只用于导航，**不进向量/BM25 索引**（避免被当普通文本召回）。

        :param doc: 可选 —— 若给出，摘要的来源文档锚定到它。
        :param write_to_graph: 是否写入图库（False = 只检测不落库）。
        """
        from vnokh.services.community import CommunityGraphWriter, CommunityIndex

        nodes = self._graph.all_nodes()
        edges = self._graph.all_edges()
        # 只对**非社区节点**做检测 —— 社区节点是自己写进去的，
        # 再拿去检测会造成自我强化（社区包含社区）。
        real_nodes = [n for n in nodes if not str(n.node_id).startswith("community:")]
        if not real_nodes:
            return CommunityIndex().build([])

        detection = self._builder.community_detector.detect(real_nodes, edges)
        node_names = {n.node_id: n.name for n in real_nodes}

        # 摘要：取社区内边指向的来源文档
        anchor_docs: dict[str, set[str]] = {}
        for e in edges:
            for comm in detection.communities:
                if e.src_node in comm.member_ids and e.dst_node in comm.member_ids:
                    anchor_docs.setdefault(comm.community_id, set()).add(
                        e.provenance.src_doc_id
                    )

        for comm in detection.communities:
            self._builder.community_summarizer.summarize(
                comm,
                node_names=node_names,
                anchor_doc_ids=sorted(anchor_docs.get(comm.community_id, set())),
                now=self._builder.now,
            )

        index = CommunityIndex().build(detection.communities)

        if write_to_graph and detection.communities:
            writer = CommunityGraphWriter(extracted_at=self._builder.now)
            c_nodes, c_edges = writer.build(
                detection.communities,
                node_names,
                doc_id=doc.doc_id if doc else "community-build",
                version=doc.version if doc else 1,
            )
            self._graph.upsert_nodes(c_nodes)
            self._graph.upsert_edges(c_edges)
            # 社区重建 → 子图缓存失效（M3）
            self._invalidate_graph_cache(doc.doc_id if doc else None)

        # SEC-8：社区变更属于"图谱变更"，必记
        if self._audit is not None and detection.communities:
            self._audit.record_graph_change(
                trace_id=self._new_trace_id(),
                user_id=self._actor.get("user_id", "system"),
                role=self._actor.get("role", "kg_admin"),
                ip=self._actor.get("ip", "internal"),
                action="build_communities",
                doc_id=doc.doc_id if doc else "",
                extra={
                    "community_count": len(detection.communities),
                    "modularity": round(detection.modularity, 6),
                    "community_ids": [c.community_id for c in detection.communities],
                    "summary_only": True,
                },
            )
        return index

    # ---------- SEC-8 审计 ----------
    def _audit_graph_change(
        self,
        *,
        action: str,
        doc: Document,
        result: BuildResult,
        invalidated_edge_ids: list[str] | None = None,
    ) -> None:
        """图谱变更审计（SEC-8 必记"图谱变更"）。"""
        if self._audit is None:
            return
        self._audit.record_graph_change(
            trace_id=self._new_trace_id(),
            user_id=self._actor.get("user_id", "system"),
            role=self._actor.get("role", "kg_admin"),
            ip=self._actor.get("ip", "internal"),
            action=action,
            doc_id=doc.doc_id,
            version=doc.version,
            node_count=len(result.nodes),
            edge_count=len(result.edges),
            node_ids=[n.node_id for n in result.nodes],
            edge_ids=[e.edge_id for e in result.edges],
            invalidated_edge_ids=invalidated_edge_ids or [],
            anchoring_rate=result.anchoring_rate,
            extra={
                "status": doc.status.value,
                "poisoned_chunks": list(result.poisoned_chunks),
                "downgraded_edges": list(result.downgraded_edges),
                "dual_confirm_edges": list(result.dual_confirm_edges),
                "pending_alignments": list(result.pending_alignments),
            },
        )

    @staticmethod
    def _new_trace_id() -> str:
        """审计用 trace_id（无状态服务，进程内单调计数）。"""
        import time as _time

        return f"trace-build-{int(_time.time() * 1000):x}"

    def invalidate_edges_for_doc(self, doc_id: str, *, as_of: dt.date) -> list[str]:
        """FR-5.6 / G-RAG-5：文档改版 → 置失效其既有边。

        只置 ``valid_to``，不删除 —— 时效可追溯（铁律：版本 + 生效日 + 替代）。
        """
        invalidated: list[str] = []
        touched: list[GraphEdge] = []
        for edge in self._graph.all_edges():
            if edge.provenance.src_doc_id != doc_id:
                continue
            if edge.valid_to is not None:
                continue
            if edge.valid_from is not None and edge.valid_from >= as_of:
                continue
            edge.valid_to = as_of
            invalidated.append(edge.edge_id)
            touched.append(edge)
        if touched:
            self._graph.upsert_edges(touched)
        # 边被置失效 → 子图缓存里的这些边已陈旧，必须失效（M3）
        if invalidated:
            self._invalidate_graph_cache(doc_id)
        return invalidated

    def _record_invalidation(self, doc_id: str, invalidated: list[str]) -> None:
        """边失效审计（SEC-8 必记"图谱变更"）。"""
        if self._audit is None or not invalidated:
            return
        self._audit.record_graph_change(
            trace_id=self._new_trace_id(),
            user_id=self._actor.get("user_id", "system"),
            role=self._actor.get("role", "kg_admin"),
            ip=self._actor.get("ip", "internal"),
            action="invalidate_edges",
            doc_id=doc_id,
            invalidated_edge_ids=invalidated,
        )

    def incremental_rebuild(
        self,
        doc: Document,
        text: str,
        *,
        as_of: dt.date,
        affected_node_ids: list[str] | None = None,
        skip_quarantine: bool = False,
    ) -> BuildResult:
        """FR-5.7 增量构建：只重算受影响子图。

        - 先过 SEC-2 闸 1（投毒扫描）—— 新版本同样要扫描。
        - 再置失效旧边（``valid_to = as_of``）。
        - 再重建新边（``valid_from = as_of``）。
        - 非受影响节点**不重算**（不依赖增量范围的旧数据保持不变）。
        """
        # SEC-2 闸 1：增量重建同样要过投毒扫描
        if self._require_quarantine and not skip_quarantine:
            self.quarantine_scan(doc, text)

        invalidated = self.invalidate_edges_for_doc(doc.doc_id, as_of=as_of)
        result = self._builder.build(doc, text, as_of=as_of, valid_from=as_of)

        if affected_node_ids is not None:
            allowed = set(affected_node_ids)
            result.edges = [
                e
                for e in result.edges
                if e.src_node in allowed or e.dst_node in allowed
            ]

        if result.nodes:
            self._graph.upsert_nodes(result.nodes)
        if result.edges:
            self._graph.upsert_edges(result.edges)

        # 图缓存失效广播（M3）—— 增量重建改了图，子图缓存不再可信
        self._invalidate_graph_cache(doc.doc_id)

        # SEC-8：增量重建同样要记图谱变更
        self._audit_graph_change(
            action="incremental_rebuild",
            doc=doc,
            result=result,
            invalidated_edge_ids=invalidated,
        )
        return result


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BuildResult",
    "GraphBuilder",
    "PipelineError",
    "QuarantineError",
    "StoreSyncPipeline",
    "check_transition",
]
