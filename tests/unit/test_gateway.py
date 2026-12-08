"""SEC-10 出口硬网关单元测试（七项校验，缺一即 BLOCK）。"""

from __future__ import annotations

import pytest

from tests.conftest import make_edge
from vnokh.domain.enums import EdgeType, RelationType
from vnokh.domain.models import Answer, Citation, Variant
from vnokh.services.gateway import (
    INFERENCE_STATEMENT,
    NON_TICKET_DISCLAIMER,
    GateCheck,
    GateStatus,
    OutputContext,
    OutputGateway,
)


@pytest.fixture
def gateway() -> OutputGateway:
    return OutputGateway()


@pytest.fixture
def variant() -> Variant:
    return Variant(brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国")


SOURCE = "高压配电盒紧固扭矩为 25 N·m，冷却液加注量 2.5 L。"


def base_ctx(variant: Variant, **kwargs) -> OutputContext:
    defaults = dict(
        source_texts=[SOURCE],
        current_variant=variant,
        variant_locked=True,
        authority_statement="本答案依据 厂家维修手册 文件（doc-1 v1）。",
        batch_ok=True,
    )
    defaults.update(kwargs)
    return OutputContext(**defaults)


# ---------- 通过基线 ----------
def test_clean_answer_passes(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text="高压配电盒紧固扭矩为 25 N·m。",
        variant=variant,
        authority_statement="本答案依据 厂家维修手册 文件（doc-1 v1）。",
        citations=[Citation(doc_id="doc-1", version=1, chunk_uid="chunk-1", quote="紧固扭矩为 25 N·m")],
    )
    result = gateway.check(answer, base_ctx(variant))
    assert result.status is GateStatus.PASS
    assert result.failed_checks == ()


# ---------- ① 步骤完整性 ----------
def test_step_answer_requires_non_ticket_disclaimer(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text="1. 断开高压。\n2. 拆下配电盒。\n3. 更换新件。",
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked
    assert GateCheck.STEP_COMPLETENESS in result.failed_checks


def test_step_answer_with_disclaimer_passes(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text=(
            "1. 断开高压。\n"
            "2. 拆下配电盒。\n"
            "3. 更换新件。\n"
            f"{NON_TICKET_DISCLAIMER}"
        ),
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.status is GateStatus.PASS


def test_step_elision_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text=(
            "1. 断开高压。\n"
            "2. 其余步骤同理，可自行判断。\n"
            f"{NON_TICKET_DISCLAIMER}"
        ),
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked
    assert GateCheck.STEP_COMPLETENESS in result.failed_checks


def test_step_skipping_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text=(
            "1. 断开高压。\n"
            "2. 跳过泄压步骤。\n"
            f"{NON_TICKET_DISCLAIMER}"
        ),
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked


def test_step_numbering_must_be_sequential(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text=(
            "1. 断开高压。\n"
            "3. 更换新件。\n"
            f"{NON_TICKET_DISCLAIMER}"
        ),
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked
    assert GateCheck.STEP_COMPLETENESS in result.failed_checks


def test_step_order_must_match_numbering(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text=(
            "2. 拆下配电盒。\n"
            "1. 断开高压。\n"
            f"{NON_TICKET_DISCLAIMER}"
        ),
        variant=variant,
    )
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked


def test_step_count_insufficient_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text=f"1. 断开高压。\n{NON_TICKET_DISCLAIMER}", variant=variant)
    result = gateway.check(answer, base_ctx(variant, contains_steps=True))
    assert result.blocked


# ---------- ② 数值锚定 ----------
def test_unanchored_number_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="紧固扭矩为 120 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant))
    assert result.blocked
    assert GateCheck.NUMBER_ANCHORING in result.failed_checks


def test_anchored_number_passes(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="紧固扭矩为 25 N·m，冷却液加注量 2.5 L。", variant=variant)
    result = gateway.check(answer, base_ctx(variant))
    assert result.status is GateStatus.PASS


def test_number_in_citation_quote_is_checked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text="见引用。",
        variant=variant,
        citations=[Citation(doc_id="doc-1", version=1, chunk_uid="c1", quote="扭矩为 999 N·m")],
    )
    result = gateway.check(answer, base_ctx(variant))
    assert result.blocked
    assert GateCheck.NUMBER_ANCHORING in result.failed_checks


def test_no_source_texts_means_no_numeric_block(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="紧固扭矩为 120 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, source_texts=[]))
    assert GateCheck.NUMBER_ANCHORING not in result.failed_checks


# ---------- ③ 构型六元组 ----------
def test_unlocked_variant_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="扭矩为 25 N·m。")
    result = gateway.check(answer, base_ctx(variant, variant_locked=False))
    assert result.blocked
    assert GateCheck.VARIANT_COMPLETENESS in result.failed_checks


def test_answer_without_variant_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="扭矩为 25 N·m。")
    result = gateway.check(answer, base_ctx(variant))
    assert result.blocked
    assert GateCheck.VARIANT_COMPLETENESS in result.failed_checks


def test_mismatched_variant_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    other = Variant(brand="星河", model="X5", model_year=2023, variant="旗舰", powertrain="纯电", market="中国")
    answer = Answer(text="扭矩为 25 N·m。", variant=other)
    result = gateway.check(answer, base_ctx(variant))
    assert result.blocked
    assert GateCheck.VARIANT_COMPLETENESS in result.failed_checks


# ---------- 批次一致性 ----------
def test_batch_mismatch_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, batch_ok=False))
    assert result.blocked
    assert GateCheck.BATCH_SUBSET in result.failed_checks


# ---------- ④ 效力声明 ----------
def test_missing_authority_statement_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, authority_statement=None))
    assert result.blocked
    assert GateCheck.AUTHORITY_STATEMENT in result.failed_checks


def test_authority_statement_in_answer_is_accepted(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(
        text="扭矩为 25 N·m。",
        variant=variant,
        authority_statement="本答案依据 厂家维修手册。",
    )
    result = gateway.check(answer, base_ctx(variant, authority_statement=None))
    assert result.status is GateStatus.PASS


# ---------- ⑤ provenance ----------
def test_edge_without_provenance_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    # 绕过 pydantic 的非空校验，模拟历史脏数据入库（provenance 缺失）
    edge = make_edge("e1", "n1", "n2")
    object.__setattr__(edge.provenance, "__dict__", {**edge.provenance.__dict__, "chunk_uid": ""})
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, cited_edges=[edge]))
    assert result.blocked
    assert GateCheck.PROVENANCE in result.failed_checks


def test_edge_with_valid_provenance_passes(gateway: OutputGateway, variant: Variant) -> None:
    edge = make_edge("e1", "n1", "n2")
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, cited_edges=[edge]))
    assert result.status is GateStatus.PASS


# ---------- ⑥ 推断标注 ----------
def test_inferred_edge_without_label_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    edge = make_edge("e1", "n1", "n2", RelationType.INFERRED_LINK, edge_type=EdgeType.INFERRED)
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, cited_edges=[edge]))
    assert result.blocked
    assert GateCheck.INFERENCE_LABELING in result.failed_checks


def test_inferred_edge_with_label_passes(gateway: OutputGateway, variant: Variant) -> None:
    edge = make_edge("e1", "n1", "n2", RelationType.INFERRED_LINK, edge_type=EdgeType.INFERRED)
    answer = Answer(
        text="扭矩为 25 N·m。",
        variant=variant,
        inference_statement=INFERENCE_STATEMENT,
    )
    result = gateway.check(answer, base_ctx(variant, cited_edges=[edge]))
    assert result.status is GateStatus.PASS


def test_fact_edge_needs_no_inference_label(gateway: OutputGateway, variant: Variant) -> None:
    edge = make_edge("e1", "n1", "n2")
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, cited_edges=[edge]))
    assert GateCheck.INFERENCE_LABELING not in result.failed_checks


# ---------- ⑦ 社区摘要拦截（G-RAG-6） ----------
def test_community_summary_citation_is_blocked(gateway: OutputGateway, variant: Variant) -> None:
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    result = gateway.check(answer, base_ctx(variant, cites_community_summary=True))
    assert result.blocked
    assert GateCheck.COMMUNITY_SUMMARY in result.failed_checks


# ---------- 网关不可用 ----------
def test_gateway_unavailable_closes_step_and_relation(gateway: OutputGateway) -> None:
    result = gateway.unavailable()
    assert result.blocked
    assert GateCheck.STEP_COMPLETENESS in result.failed_checks
    assert GateCheck.PROVENANCE in result.failed_checks


# ---------- 性能预算：出口网关 ≤60ms ----------
def test_gateway_is_fast() -> None:
    import time

    gw = OutputGateway()
    variant = Variant(
        brand="星河", model="X5", model_year=2022, variant="旗舰", powertrain="纯电", market="中国"
    )
    answer = Answer(text="扭矩为 25 N·m。", variant=variant)
    ctx = base_ctx(variant)
    start = time.perf_counter()
    for _ in range(200):
        gw.check(answer, ctx)
    elapsed_ms = (time.perf_counter() - start) / 200 * 1000
    assert elapsed_ms < 60.0, f"出口网关单次耗时 {elapsed_ms:.3f}ms，超出 60ms 预算"
