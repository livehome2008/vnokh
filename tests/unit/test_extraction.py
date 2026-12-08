"""FR-5.2 / FR-5.3 三路抽取单元测试（边分型 + provenance）。"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import EdgeType, ExtractionMethod, NodeType, RelationType
from vnokh.domain.models import Chunk
from vnokh.services.extraction import (
    DictionaryExtractor,
    ExtractedEntity,
    ExtractedRelation,
    LLMExtractor,
    RuleExtractor,
    build_provenance,
    normalize_key,
)


def _chunk(text: str, uid: str = "c1", strategy: str = "S3_paragraph") -> Chunk:
    return Chunk(
        chunk_uid=uid,
        doc_id="D1",
        version=1,
        strategy=strategy,
        text=text,
        ordinal=1,
    )


# ============================ 实体归一 ============================
def test_normalize_key_lowercases_and_strips() -> None:
    assert normalize_key("  高压配电盒  ") == "高压配电盒"


def test_normalize_key_converts_fullwidth() -> None:
    assert "(" in normalize_key("（高压）")


def test_normalize_key_collapses_spaces() -> None:
    assert normalize_key("a   b") == "a b"


def test_node_id_is_type_prefixed() -> None:
    entity = ExtractedEntity(name="高压配电盒", node_type=NodeType.PART)
    assert entity.node_id().startswith("Part:")
    assert "高压配电盒" in entity.node_id()


# ============================ 规则路：实体 ============================
def test_rule_extracts_part_number() -> None:
    entities = RuleExtractor().extract(_chunk("更换件号 P-1108-01-A。"))
    parts = [e for e in entities if e.node_type is NodeType.PART]
    assert parts
    assert parts[0].props["part_no"] == "P-1108-01-A"
    assert parts[0].method is ExtractionMethod.RULE


def test_rule_extracts_dtc() -> None:
    entities = RuleExtractor().extract(_chunk("故障码 P0300 表示失火。"))
    dtcs = [e for e in entities if e.node_type is NodeType.DTC]
    assert dtcs
    assert dtcs[0].props["dtc_code"] == "P0300"


def test_rule_extracts_clause() -> None:
    entities = RuleExtractor().extract(_chunk("依据第 12 条的要求。"))
    assert any(e.node_type is NodeType.CLAUSE for e in entities)


def test_rule_extracts_symptom() -> None:
    entities = RuleExtractor().extract(_chunk("故障现象：加速踏板无响应"))
    symptoms = [e for e in entities if e.node_type is NodeType.SYMPTOM]
    assert symptoms
    assert "加速踏板" in symptoms[0].name


def test_rule_extracts_torque_param_card() -> None:
    """FR-4 / FR-16：数值 → 参数卡。"""
    entities = RuleExtractor().extract(_chunk("紧固扭矩为 45 N·m。"))
    params = [e for e in entities if e.node_type is NodeType.PARAM_CARD]
    assert params
    assert params[0].props["value"] == "45"
    assert params[0].props["unit"] == "N·m"
    assert params[0].props["param_kind"] == "torque"


def test_rule_extracts_step_node() -> None:
    entities = RuleExtractor().extract(
        _chunk("1. 断开高压连接器。", strategy="S5_step")
    )
    assert any(e.node_type is NodeType.STEP for e in entities)


def test_rule_no_entities_for_plain_text() -> None:
    assert RuleExtractor().extract(_chunk("今天天气不错。")) == []


def test_dtc_code_is_not_also_a_part_number() -> None:
    """回归防线：``P0300`` 形态上既是件号也是 DTC 码。

    两者都抽会导致同一码产生 PART + DTC 两个节点 → 图谱污染。
    正确行为：**DTC 优先**，件号排除 DTC 形态。
    """
    entities = RuleExtractor().extract(_chunk("故障码 P0300 表示失火。"))
    assert any(e.node_type is NodeType.DTC for e in entities)
    assert not any(e.node_type is NodeType.PART for e in entities)


def test_real_part_number_is_still_extracted() -> None:
    """排除 DTC 形态后，真实件号仍要抽出。"""
    entities = RuleExtractor().extract(_chunk("件号 P-1108-01-A"))
    assert any(e.node_type is NodeType.PART for e in entities)


# ============================ 规则路：关系与边分型 ============================
def test_dtc_to_symptom_is_fact() -> None:
    """原文明确陈述 → fact 边。"""
    chunk = _chunk("故障码 P0300 表示失火。故障现象：发动机抖动")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    fact = [r for r in relations if r.relation is RelationType.MANIFESTS_AS]
    assert fact
    assert fact[0].edge_type is EdgeType.FACT
    assert fact[0].evidence_chunk == "c1"


def test_cause_relation_is_inferred() -> None:
    """因果需补全 → inferred（G-RAG-1）。"""
    chunk = _chunk("故障现象：加速踏板无响应，由真空管路泄漏引起")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    cause = [r for r in relations if r.relation is RelationType.CAUSED_BY]
    assert cause
    assert cause[0].edge_type is EdgeType.INFERRED
    assert cause[0].reason


def test_supersede_relation_is_temporal() -> None:
    """替代关系含时效 → temporal。"""
    chunk = _chunk("件号 P-1108-01-A 取代 P-1108-01-B")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    supersede = [r for r in relations if r.relation is RelationType.SUPERSEDES]
    assert supersede
    assert supersede[0].edge_type is EdgeType.TEMPORAL


def test_fact_relation_carries_evidence_chunk() -> None:
    chunk = _chunk("故障码 P0300 表示失火。故障现象：发动机抖动")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    assert all(r.evidence_chunk for r in relations if r.edge_type is EdgeType.FACT)


def test_inferred_relations_are_not_usable_as_evidence() -> None:
    """G-RAG-1：仅 fact 边可作答案依据。"""
    chunk = _chunk("故障现象：加速踏板无响应，由真空管路泄漏引起")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    inferred = [r for r in relations if r.edge_type is EdgeType.INFERRED]
    assert inferred
    assert not any(r.is_usable_as_evidence for r in inferred)


def test_fact_relations_are_usable_as_evidence() -> None:
    chunk = _chunk("故障码 P0300 表示失火。故障现象：发动机抖动")
    extractor = RuleExtractor()
    entities = extractor.extract(chunk)
    relations, _extra = extractor.extract_relations(chunk, entities)
    assert any(r.is_usable_as_evidence for r in relations)


# ============================ 词典路 ============================
def test_dictionary_extracts_canonical_term() -> None:
    extractor = DictionaryExtractor()
    extractor.add(NodeType.SYSTEM, "高压配电系统")
    entities = extractor.extract(_chunk("高压配电系统检查步骤"))
    assert entities
    assert entities[0].name == "高压配电系统"
    assert entities[0].method is ExtractionMethod.DICTIONARY


def test_dictionary_alias_resolves_to_canonical() -> None:
    """术语别名归一（TA-24）。"""
    extractor = DictionaryExtractor()
    extractor.add(NodeType.PART, "高压配电盒", aliases=["PDU", "配电盒"])
    entities = extractor.extract(_chunk("请检查 PDU。"))
    assert entities
    assert entities[0].name == "高压配电盒"
    assert entities[0].props["matched_alias"] == "pdu"


def test_dictionary_alias_has_lower_confidence() -> None:
    extractor = DictionaryExtractor()
    extractor.add(NodeType.PART, "高压配电盒", aliases=["PDU"])
    exact = extractor.extract(_chunk("高压配电盒"))
    alias = extractor.extract(_chunk("PDU"))
    assert exact[0].confidence > alias[0].confidence


def test_dictionary_no_hit_returns_empty() -> None:
    extractor = DictionaryExtractor()
    extractor.add(NodeType.PART, "高压配电盒")
    assert extractor.extract(_chunk("完全无关的内容")) == []


# ============================ LLM 路 ============================
class _StubLLM:
    """返回固定 payload 的假 LLM。"""

    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.prompts: list[str] = []

    def generate(self, prompt: str, *, max_tokens: int = 512) -> str:
        self.prompts.append(prompt)
        return ""

    def structured(self, prompt: str, schema: dict) -> dict:
        self.prompts.append(prompt)
        return self._payload


def test_llm_parses_entities_and_relations() -> None:
    payload = {
        "entities": [{"name": "高压配电盒", "type": "Part", "confidence": 0.9}],
        "relations": [
            {
                "src": "高压配电盒",
                "dst": "P-1108-01-A",
                "type": "CONTAINS_PART",
                "edge_type": "fact",
                "evidence_chunk": "c1",
                "confidence": 0.85,
            }
        ],
    }
    entities, relations = LLMExtractor(_StubLLM(payload)).extract(_chunk("原文"))
    assert entities[0].name == "高压配电盒"
    assert relations[0].relation is RelationType.CONTAINS_PART
    assert relations[0].edge_type is EdgeType.FACT


def test_llm_fact_without_evidence_is_downgraded() -> None:
    """铁律：fact 边缺证据分片 → 降级 inferred（不得冒充事实）。"""
    payload = {
        "entities": [],
        "relations": [
            {
                "src": "A",
                "dst": "B",
                "type": "CONTAINS_PART",
                "edge_type": "fact",
                "evidence_chunk": "",
                "confidence": 0.9,
            }
        ],
    }
    _, relations = LLMExtractor(_StubLLM(payload)).extract(_chunk("原文"))
    assert relations[0].edge_type is EdgeType.INFERRED
    assert "G-RAG-1" in relations[0].reason


def test_llm_unknown_node_type_is_dropped() -> None:
    payload = {"entities": [{"name": "X", "type": "NotAType", "confidence": 0.9}]}
    entities, _ = LLMExtractor(_StubLLM(payload)).extract(_chunk("原文"))
    assert entities == []


def test_llm_unknown_relation_type_is_dropped() -> None:
    payload = {
        "entities": [],
        "relations": [
            {"src": "A", "dst": "B", "type": "NOT_A_RELATION", "edge_type": "fact"}
        ],
    }
    _, relations = LLMExtractor(_StubLLM(payload)).extract(_chunk("原文"))
    assert relations == []


def test_llm_empty_payload_is_safe() -> None:
    entities, relations = LLMExtractor(_StubLLM({})).extract(_chunk("原文"))
    assert entities == []
    assert relations == []


def test_llm_invalid_edge_type_defaults_to_inferred() -> None:
    payload = {
        "entities": [],
        "relations": [
            {
                "src": "A",
                "dst": "B",
                "type": "CONTAINS_PART",
                "edge_type": "garbage",
                "evidence_chunk": "c1",
            }
        ],
    }
    _, relations = LLMExtractor(_StubLLM(payload)).extract(_chunk("原文"))
    assert relations[0].edge_type is EdgeType.INFERRED


def test_llm_allowed_types_filter() -> None:
    payload = {
        "entities": [
            {"name": "A", "type": "Part", "confidence": 0.9},
            {"name": "B", "type": "DTC", "confidence": 0.9},
        ]
    }
    entities, _ = LLMExtractor(_StubLLM(payload), allowed_types={"Part"}).extract(_chunk("x"))
    assert [e.name for e in entities] == ["A"]


def test_llm_prompt_contains_chunk_text() -> None:
    llm = _StubLLM({})
    LLMExtractor(llm).extract(_chunk("独特内容XYZ"))
    assert "独特内容XYZ" in llm.prompts[0]


# ============================ provenance ============================
def test_provenance_binds_all_fields() -> None:
    """G-RAG-2：(src_doc_id, src_version, chunk_uid, method, confidence)。"""
    rel = ExtractedRelation(
        src="a",
        dst="b",
        relation=RelationType.CONTAINS_PART,
        edge_type=EdgeType.FACT,
        method=ExtractionMethod.RULE,
        confidence=0.9,
        evidence_chunk="c1",
    )
    prov = build_provenance(rel, doc_id="D1", version=2)
    assert prov.src_doc_id == "D1"
    assert prov.src_version == 2
    assert prov.chunk_uid == "c1"
    assert prov.extraction_method is ExtractionMethod.RULE
    assert prov.confidence == 0.9
    assert prov.extracted_at is not None


def test_provenance_without_evidence_uses_placeholder() -> None:
    rel = ExtractedRelation(
        src="a",
        dst="b",
        relation=RelationType.CONTAINS_PART,
        edge_type=EdgeType.INFERRED,
        method=ExtractionMethod.LLM,
        confidence=0.6,
    )
    prov = build_provenance(rel, doc_id="D1", version=1)
    assert prov.chunk_uid == "unknown"


@pytest.mark.parametrize("method", list(ExtractionMethod))
def test_provenance_supports_all_extraction_methods(method: ExtractionMethod) -> None:
    rel = ExtractedRelation(
        src="a",
        dst="b",
        relation=RelationType.CONTAINS_PART,
        edge_type=EdgeType.FACT,
        method=method,
        confidence=0.8,
        evidence_chunk="c1",
    )
    assert build_provenance(rel, doc_id="D", version=1).extraction_method is method
