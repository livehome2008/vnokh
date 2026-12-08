"""FR-5.2 / FR-5.3 三路实体与关系抽取 —— 边分型 + provenance 绑定。

**三路抽取**（PRD FR-5.2）：

| 路 | 端口 | ``extraction_method`` | 说明 |
|---|---|---|---|
| LLM | ``LLM.structured`` | ``llm`` | 批量抽取实体与关系，输出严格 JSON |
| 规则 | 内置正则 | ``rule`` | 件号 / DTC / 扭矩 / 法规条款 等确定性模式 |
| 词典 | 领域词典 | ``dictionary`` | 车型构型 / 系统 / 术语别名 |

权威源（EPC/DMS）直接导入为 fact 节点 → ``authoritative_source``。

**边分型**（FR-5.3 / G-RAG-1）：

- ``fact`` —— 原文明确陈述，**必须**锚定 ``(doc_id, chunk_uid)``。
- ``inferred`` —— 需常识/因果补全，或抽取未给证据分片。
- ``temporal`` —— 含年款/批次/时效/替代关系。

**铁律**：fact 边缺 ``chunk_uid`` → **降级为 inferred**（不得冒充事实）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from vnokh.domain.enums import (
    EdgeType,
    ExtractionMethod,
    NodeType,
    RelationType,
)
from vnokh.domain.models import Chunk, Provenance
from vnokh.services.parsing import ChunkStrategy

# ---------- 确定性模式（规则路） ----------

#: 件号：字母数字混合，含连字符，如 ``P-1108-01-A``
_PART_NO_RE = re.compile(r"\b([A-Z]{1,4}-?\d{2,6}(?:-[A-Z0-9]{1,4}){0,3})\b")

#: 扭矩：数值 + N·m / Nm
_TORQUE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:N[·.]?m|NM|牛[·.]?米)")

#: 法规条款：``第 X 条`` / ``GB XXXXX``
_CLAUSE_RE = re.compile(r"(第\s*[0-9一二三四五六七八九十百]+\s*条)")

#: 年款：``2022 款`` / ``2022 年款``
_MODEL_YEAR_RE = re.compile(r"(19[5-9]\d|20[0-9]{2})\s*款")

#: 批次：``第 N 批次`` / ``批次 N``
_BATCH_RE = re.compile(r"(第\s*[0-9]+\s*批次|批次\s*[0-9]+)")

#: 替代关系：``取代`` / ``替代`` / ``被...取代``
_SUPERSEDE_RE = re.compile(r"(取代|替代|被\s*\S+\s*取代|supersedes?)")

#: 症状 → 原因动词：``由...引起`` / ``导致``
_CAUSE_RE = re.compile(r"(由[^，。；]{1,20}引起|导致|原因是)")

#: 解决：``通过...解决`` / ``处理`` / ``修复``
_RESOLVE_RE = re.compile(r"(通过[^，。；]{1,20}(解决|修复)|解决措施|处置方法)")

#: 适用：``适用于`` / ``适用车型``
_APPLIES_RE = re.compile(r"(适用于|适用车型|适配)")

#: 法规管辖：``依据`` / ``按照`` / ``应符合``
_GOVERNS_RE = re.compile(r"(依据|按照|应符合|遵照)")

#: 需要工具：``使用`` + 工具名词
_REQUIRES_TOOL_RE = re.compile(r"(使用|需用|须用)\s*([一-龥A-Za-z0-9\-]{2,12}工具|扭矩扳手|专用工具)")


@dataclass(frozen=True, slots=True)
class ExtractedEntity:
    """抽取出的实体（尚未对齐）。"""

    name: str
    node_type: NodeType
    props: dict[str, object] = field(default_factory=dict)
    method: ExtractionMethod = ExtractionMethod.LLM
    confidence: float = 1.0

    def node_id(self) -> str:
        """节点 id 规范：``<type>:<normalized_name>``。"""
        return f"{self.node_type.value}:{normalize_key(self.name)}"


@dataclass(frozen=True, slots=True)
class ExtractedRelation:
    """抽取出的关系（尚未对齐、尚未绑定 provenance）。"""

    src: str
    dst: str
    relation: RelationType
    edge_type: EdgeType
    method: ExtractionMethod
    confidence: float
    #: 证据分片 uid —— fact 边必填
    evidence_chunk: str | None = None
    #: 原文片段（双索引用）
    evidence_text: str = ""
    #: 抽取依据说明（为何判为 inferred / temporal）
    reason: str = ""
    props: dict[str, object] = field(default_factory=dict)

    @property
    def is_usable_as_evidence(self) -> bool:
        """仅 fact 边可作答案依据（G-RAG-1）。"""
        return self.edge_type is EdgeType.FACT


def _extract_cause_name(text: str) -> str | None:
    """从"由 X 引起" / "原因是 X" 中抽出原因实体名。"""
    m = re.search(r"由\s*([^，。；、\s]{2,20})\s*引起", text)
    if m:
        return m.group(1).strip()
    m = re.search(r"原因是\s*([^，。；、\s]{2,20})", text)
    if m:
        return m.group(1).strip()
    return None


def _extract_resolution_name(text: str) -> str | None:
    """从"通过 X 解决" / "解决措施：X" 中抽出措施实体名。"""
    m = re.search(r"通过\s*([^，。；、\s]{2,20}?)\s*(?:解决|修复)", text)
    if m:
        return m.group(1).strip()
    m = re.search(r"(?:解决措施|处置方法)\s*[:：]\s*([^\n。；]{2,30})", text)
    if m:
        return m.group(1).strip()
    return None


def normalize_key(name: str) -> str:
    """实体名归一（对齐用）：去空白、转小写、全角转半角。"""
    text = name.strip().lower()
    table = str.maketrans(
        {
            "（": "(",
            "）": ")",
            "，": ",",
            "：": ":",
            "；": ";",
            "　": " ",
        }
    )
    text = text.translate(table)
    return re.sub(r"\s+", " ", text)


class RuleExtractor:
    """规则抽取器（FR-5.2 规则路）。

    纯确定性、无模型依赖 —— 件号 / DTC / 扭矩 / 条款 / 年款 / 批次 /
    替代关系 / 症状-因果 / 适用关系。

    **边分型判定**：
    - 件号 + 替代语义 → ``temporal``（含时效）
    - 症状 + 因果语义 → ``inferred``（因果需补全）
    - 症状 + 解决语义 → ``inferred``
    - 适用/管辖语义 → ``fact``（原文明确）
    """

    def extract(self, chunk: Chunk) -> list[ExtractedEntity]:
        entities: list[ExtractedEntity] = []
        seen: set[str] = set()

        def add(entity: ExtractedEntity) -> None:
            key = entity.node_id()
            if key not in seen:
                seen.add(key)
                entities.append(entity)

        text = chunk.text
        upper = text.upper()

        # 件号
        # 注意：件号与 DTC 码形态会撞车（``P0300`` 既是"字母+4位数字"，
        # 也是合法 DTC 码）。**先判 DTC，件号排除 DTC 形态** ——
        # 否则同一个码会同时产生 PART 和 DTC 两个节点，污染图谱。
        dtc_codes = {
            m.group(1) for m in re.finditer(r"\b([PBCU]\d{4}[A-Z]?)\b", upper)
        }
        for m in _PART_NO_RE.finditer(upper):
            raw = m.group(1)
            if not re.match(r"^[A-Z]", raw):
                continue
            if raw in dtc_codes:
                continue
            add(
                ExtractedEntity(
                    name=raw,
                    node_type=NodeType.PART,
                    props={"part_no": raw},
                    method=ExtractionMethod.RULE,
                    confidence=0.95,
                )
            )

        # DTC 码
        for m in re.finditer(r"\b([PBCU]\d{4}[A-Z]?)\b", upper):
            add(
                ExtractedEntity(
                    name=m.group(1),
                    node_type=NodeType.DTC,
                    props={"dtc_code": m.group(1)},
                    method=ExtractionMethod.RULE,
                    confidence=0.95,
                )
            )

        # 法规条款
        for m in _CLAUSE_RE.finditer(text):
            add(
                ExtractedEntity(
                    name=m.group(1),
                    node_type=NodeType.CLAUSE,
                    method=ExtractionMethod.RULE,
                    confidence=0.9,
                )
            )

        # 症状（"故障现象：xxx"）
        for m in re.finditer(r"(?:故障现象|现象|症状)\s*[:：]\s*([^\n。]{2,40})", text):
            add(
                ExtractedEntity(
                    name=m.group(1).strip(),
                    node_type=NodeType.SYMPTOM,
                    method=ExtractionMethod.RULE,
                    confidence=0.85,
                )
            )

        # 扭矩参数卡（FR-4 / FR-16）
        for m in _TORQUE_RE.finditer(text):
            add(
                ExtractedEntity(
                    name=f"{m.group(1)} N·m",
                    node_type=NodeType.PARAM_CARD,
                    props={
                        "value": m.group(1),
                        "unit": "N·m",
                        "param_kind": "torque",
                    },
                    method=ExtractionMethod.RULE,
                    confidence=0.9,
                )
            )

        # 步骤（步骤专道）
        if chunk.strategy.endswith(ChunkStrategy.STEP.value):
            add(
                ExtractedEntity(
                    name=chunk.text.strip().splitlines()[0][:60] if chunk.text.strip() else "step",
                    node_type=NodeType.STEP,
                    props={"step_seq": chunk.step_seq},
                    method=ExtractionMethod.RULE,
                    confidence=0.9,
                )
            )

        return entities

    def extract_relations(
        self, chunk: Chunk, entities: list[ExtractedEntity]
    ) -> tuple[list[ExtractedRelation], list[ExtractedEntity]]:
        """规则路关系抽取。

        返回 ``(关系, 新增实体)`` —— 关系可能需要新实体作为端点
        （如"由 X 引起"抽出的原因实体）。新增实体必须回传给调用方，
        否则边的端点解析不到 → 边被丢弃。
        """
        text = chunk.text
        relations: list[ExtractedRelation] = []
        extra: list[ExtractedEntity] = []

        symptoms = [e for e in entities if e.node_type is NodeType.SYMPTOM]
        parts = [e for e in entities if e.node_type is NodeType.PART]
        dtcs = [e for e in entities if e.node_type is NodeType.DTC]
        clauses = [e for e in entities if e.node_type is NodeType.CLAUSE]

        # 症状 ← DTC（"故障码 P0300 表示……"）
        for dtc in dtcs:
            for symptom in symptoms:
                relations.append(
                    ExtractedRelation(
                        src=dtc.node_id(),
                        dst=symptom.node_id(),
                        relation=RelationType.MANIFESTS_AS,
                        edge_type=EdgeType.FACT,
                        method=ExtractionMethod.RULE,
                        confidence=0.9,
                        evidence_chunk=chunk.chunk_uid,
                        evidence_text=chunk.text[:200],
                    )
                )

        # 症状 → 原因（因果补全 → inferred）
        if _CAUSE_RE.search(text):
            cause_name = _extract_cause_name(text)
            cause_entity: ExtractedEntity | None = None
            if cause_name:
                cause_entity = ExtractedEntity(
                    name=cause_name,
                    node_type=NodeType.CAUSE,
                    method=ExtractionMethod.RULE,
                    confidence=0.7,
                )
                entities = entities + [cause_entity]
                extra.append(cause_entity)
            for symptom in symptoms:
                relations.append(
                    ExtractedRelation(
                        src=symptom.node_id(),
                        dst=(
                            cause_entity.node_id()
                            if cause_entity is not None
                            else "cause:unknown"
                        ),
                        relation=RelationType.CAUSED_BY,
                        edge_type=EdgeType.INFERRED,
                        method=ExtractionMethod.RULE,
                        confidence=0.6,
                        evidence_chunk=chunk.chunk_uid,
                        reason="因果需补全，判为 inferred",
                    )
                )

        # 症状 → 解决（inferred）
        if _RESOLVE_RE.search(text):
            procedure_name = _extract_resolution_name(text)
            procedure_entity: ExtractedEntity | None = None
            if procedure_name:
                procedure_entity = ExtractedEntity(
                    name=procedure_name,
                    node_type=NodeType.PROCEDURE,
                    method=ExtractionMethod.RULE,
                    confidence=0.7,
                )
                entities = entities + [procedure_entity]
                extra.append(procedure_entity)
            for symptom in symptoms:
                relations.append(
                    ExtractedRelation(
                        src=symptom.node_id(),
                        dst=(
                            procedure_entity.node_id()
                            if procedure_entity is not None
                            else "procedure:unknown"
                        ),
                        relation=RelationType.RESOLVED_BY,
                        edge_type=EdgeType.INFERRED,
                        method=ExtractionMethod.RULE,
                        confidence=0.6,
                        evidence_chunk=chunk.chunk_uid,
                        reason="解决措施需补全，判为 inferred",
                    )
                )

        # 件号替代（temporal）
        if _SUPERSEDE_RE.search(text) and len(parts) >= 2:
            relations.append(
                ExtractedRelation(
                    src=parts[0].node_id(),
                    dst=parts[1].node_id(),
                    relation=RelationType.SUPERSEDES,
                    edge_type=EdgeType.TEMPORAL,
                    method=ExtractionMethod.RULE,
                    confidence=0.85,
                    evidence_chunk=chunk.chunk_uid,
                    evidence_text=chunk.text[:200],
                    reason="替代关系含时效",
                )
            )

        # 法规管辖（fact）
        if _GOVERNS_RE.search(text):
            for clause in clauses:
                relations.append(
                    ExtractedRelation(
                        src=clause.node_id(),
                        dst="regulation:unknown",
                        relation=RelationType.GOVERNS,
                        edge_type=EdgeType.FACT,
                        method=ExtractionMethod.RULE,
                        confidence=0.85,
                        evidence_chunk=chunk.chunk_uid,
                        evidence_text=chunk.text[:200],
                    )
                )

        return relations, extra


class ChunkStrategyStepSuffix:
    """步骤策略后缀（向后兼容别名）。"""

    STEP = ChunkStrategy.STEP.value


class DictionaryExtractor:
    """词典抽取器（FR-5.2 词典路）。

    领域词典：车型构型 / 系统 / 术语别名。命中即出实体，
    置信度按词典命中强度给（别名命中 < 主名命中）。
    """

    def __init__(self, lexicon: dict[str, list[str]] | None = None) -> None:
        #: node_type → 规范名列表
        self._lexicon: dict[str, list[str]] = {}
        #: 别名 → 规范名
        self._aliases: dict[str, str] = {}
        for node_type, names in (lexicon or {}).items():
            self._lexicon[node_type] = list(names)
            for name in names:
                self._aliases[normalize_key(name)] = name

    def add(self, node_type: NodeType, canonical: str, aliases: list[str] | None = None) -> None:
        """登记一个领域术语。"""
        self._lexicon.setdefault(node_type.value, []).append(canonical)
        self._aliases[normalize_key(canonical)] = canonical
        for alias in aliases or []:
            self._aliases[normalize_key(alias)] = canonical

    def extract(self, chunk: Chunk) -> list[ExtractedEntity]:
        entities: list[ExtractedEntity] = []
        seen: set[str] = set()
        text = normalize_key(chunk.text)

        for alias_key, canonical in self._aliases.items():
            if not alias_key or alias_key not in text:
                continue
            node_type = self._type_of(canonical)
            entity = ExtractedEntity(
                name=canonical,
                node_type=node_type,
                props={"matched_alias": alias_key} if alias_key != normalize_key(canonical) else {},
                method=ExtractionMethod.DICTIONARY,
                confidence=0.95 if alias_key == normalize_key(canonical) else 0.88,
            )
            if entity.node_id() not in seen:
                seen.add(entity.node_id())
                entities.append(entity)
        return entities

    def _type_of(self, canonical: str) -> NodeType:
        for node_type, names in self._lexicon.items():
            if canonical in names:
                return NodeType(node_type)
        return NodeType.PART


class LLMExtractor:
    """LLM 抽取器（FR-5.2 LLM 路）。

    调用 ``LLM.structured``，解析严格 JSON：
    ``{"entities": [...], "relations": [...]}``。

    **不信任 LLM 的边分型** —— 缺证据分片的 relation 一律降级为 inferred。
    """

    #: 抽取提示词骨架（PRD 16.2）
    #:
    #: **注意**：模板内含大量 JSON 花括号，不能用 ``str.format`` ——
    #: 用 ``{text}`` 占位 + ``str.replace``，避免花括号被当格式符解析。
    PROMPT_TEMPLATE = (
        "你是车联网知识图谱抽取器。从以下原文分片中抽取实体与关系，"
        "严格输出 JSON，不要任何解释文字。\n"
        "格式：{\"entities\":[{\"name\":\"\",\"type\":\"\",\"confidence\":0.0}],"
        "\"relations\":[{\"src\":\"\",\"dst\":\"\",\"type\":\"\","
        "\"edge_type\":\"fact|inferred|temporal\",\"evidence_chunk\":\"\","
        "\"confidence\":0.0}]}\n"
        "type 取值：Variant/Part/DTC/Symptom/Procedure/Step/ParamCard/TSB/Recall/Regulation/Clause/Community\n"
        "规则：原文明确陈述→fact；需常识补全→inferred；含年款/批次/时效→temporal；"
        "fact 必须给 evidence_chunk（缺则判 inferred）。\n"
        "<chunk>{text}</chunk>\n"
    )

    def __init__(self, llm, *, allowed_types: set[str] | None = None) -> None:
        self._llm = llm
        self._allowed_types = allowed_types

    def extract(self, chunk: Chunk) -> tuple[list[ExtractedEntity], list[ExtractedRelation]]:
        prompt = self.PROMPT_TEMPLATE.replace("{text}", chunk.text[:2000])
        raw = self._llm.structured(prompt, schema={})
        return self.parse_payload(raw, chunk)

    def parse_payload(
        self, payload: dict, chunk: Chunk
    ) -> tuple[list[ExtractedEntity], list[ExtractedRelation]]:
        """解析 LLM 输出（可独立测试，不依赖真实模型）。"""
        entities: list[ExtractedEntity] = []
        relations: list[ExtractedRelation] = []

        for item in payload.get("entities", []) or []:
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            type_str = str(item.get("type", "")).strip()
            if self._allowed_types is not None and type_str not in self._allowed_types:
                continue
            try:
                node_type = NodeType(type_str)
            except ValueError:
                continue
            entities.append(
                ExtractedEntity(
                    name=name,
                    node_type=node_type,
                    method=ExtractionMethod.LLM,
                    confidence=float(item.get("confidence", 0.8)),
                )
            )

        for item in payload.get("relations", []) or []:
            src = str(item.get("src", "")).strip()
            dst = str(item.get("dst", "")).strip()
            if not src or not dst:
                continue
            try:
                relation = RelationType(str(item.get("type", "")).strip())
            except ValueError:
                continue

            edge_type = self._coerce_edge_type(item.get("edge_type"))
            evidence = str(item.get("evidence_chunk", "")).strip() or None

            # 铁律：fact 边缺证据分片 → 降级 inferred
            if edge_type is EdgeType.FACT and not evidence:
                edge_type = EdgeType.INFERRED
                reason = "fact 边缺证据分片，降级为 inferred（G-RAG-1）"
            else:
                reason = ""

            relations.append(
                ExtractedRelation(
                    src=src,
                    dst=dst,
                    relation=relation,
                    edge_type=edge_type,
                    method=ExtractionMethod.LLM,
                    confidence=float(item.get("confidence", 0.8)),
                    evidence_chunk=evidence,
                    evidence_text=chunk.text[:200],
                    reason=reason,
                )
            )

        return entities, relations

    @staticmethod
    def _coerce_edge_type(raw) -> EdgeType:
        try:
            return EdgeType(str(raw).strip())
        except ValueError:
            return EdgeType.INFERRED


def build_provenance(
    relation: ExtractedRelation,
    *,
    doc_id: str,
    version: int,
    extracted_at=None,
) -> Provenance:
    """绑定 provenance（G-RAG-2）：``(doc_id, version, chunk_uid, method, confidence)``。"""
    from datetime import UTC, datetime

    return Provenance(
        src_doc_id=doc_id,
        src_version=version,
        # 缺证据分片 → 用空串会违反 NonEmptyStr；此处用显式占位
        chunk_uid=relation.evidence_chunk or "unknown",
        extraction_method=relation.method,
        confidence=relation.confidence,
        extracted_at=extracted_at or datetime.now(UTC),
    )


__all__ = [
    "ChunkStrategyStepSuffix",
    "DictionaryExtractor",
    "ExtractedEntity",
    "ExtractedRelation",
    "LLMExtractor",
    "RuleExtractor",
    "build_provenance",
    "normalize_key",
]
