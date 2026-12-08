"""人工复核工作台单元测试（M1 遗留闭环）。

覆盖：
- 队列聚合（分片 / 对齐 / 双人确认边 / 隔离文档）
- 处置语义（确认 / 驳回 / 修正 / 回滚）
- 幂等采集（重复采集不产生重复复核单）
- 已处置项不被重新入队
"""

from __future__ import annotations

import pytest

from vnokh.domain.enums import (
    AlignmentStatus,
    AuthorityRank,
    DocType,
    DocumentStatus,
    SecLevel,
)
from vnokh.domain.models import AlignmentRecord, Chunk, Document
from vnokh.services.alignment import EntityAlignmentService
from vnokh.services.review import (
    ReviewAction,
    ReviewItem,
    ReviewKind,
    ReviewStatus,
    ReviewWorkbench,
)
from vnokh.services.review_collector import ReviewCollector


class _MetaStub:
    """元数据库桩 —— 只提供采集器需要的两个方法。"""

    def __init__(self, documents: list[Document], chunks: list[Chunk]) -> None:
        self._documents = documents
        self._chunks = chunks

    def list_documents(self, status: str | None = None) -> list[Document]:
        if status is None:
            return list(self._documents)
        return [d for d in self._documents if d.status.value == status]

    def list_chunks(self, doc_id: str, version: int | None = None) -> list[Chunk]:
        return [
            c
            for c in self._chunks
            if c.doc_id == doc_id and (version is None or c.version == version)
        ]


def _doc(doc_id: str, status: DocumentStatus = DocumentStatus.ACTIVE) -> Document:
    return Document(
        doc_id=doc_id,
        version=1,
        title="手册",
        doc_type=DocType.REPAIR,
        authority_rank=AuthorityRank.OEM_REPAIR_MANUAL,
        sec_level=SecLevel.L1_INTERNAL,
        status=status,
    )


def _chunk(doc_id: str, confidence: float) -> Chunk:
    return Chunk(
        chunk_uid=f"{doc_id}-c1",
        doc_id=doc_id,
        version=1,
        ordinal=1,
        strategy="paragraph",
        text="分片内容",
        parse_confidence=confidence,
    )


# ============================ 队列采集 ============================
def test_low_confidence_chunk_enters_queue() -> None:
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb, meta_store=_MetaStub([_doc("d1")], [_chunk("d1", 0.5)]))
    collector.collect()
    items = wb.list(kind=ReviewKind.CHUNK)
    assert len(items) == 1
    assert "置信度" in items[0].summary
    assert items[0].context["parse_confidence"] == 0.5


def test_high_confidence_chunk_not_queued() -> None:
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb, meta_store=_MetaStub([_doc("d1")], [_chunk("d1", 0.95)]))
    collector.collect()
    assert wb.list(kind=ReviewKind.CHUNK) == []


def test_quarantined_document_enters_queue() -> None:
    wb = ReviewWorkbench()
    doc = _doc("d1", DocumentStatus.QUARANTINED)
    collector = ReviewCollector(wb, meta_store=_MetaStub([doc], []))
    collector.collect()
    items = wb.list(kind=ReviewKind.QUARANTINE)
    assert len(items) == 1
    assert items[0].target_id == "d1"


def test_pending_alignment_enters_queue() -> None:
    wb = ReviewWorkbench()
    service = EntityAlignmentService()
    service.record(
        _outcome(status=AlignmentStatus.PENDING_REVIEW, high_risk=True),
        "align-1",
    )
    collector = ReviewCollector(wb, alignment_service=service)
    collector.collect()
    items = wb.list(kind=ReviewKind.ALIGNMENT)
    assert len(items) == 1
    assert items[0].context["high_risk"] is True
    assert "双人" in items[0].reason


def test_dual_confirm_edges_registered() -> None:
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb)
    collector.register_dual_confirm_edges("d1", ["e1", "e2"])
    items = wb.list(kind=ReviewKind.DUAL_CONFIRM_EDGE)
    assert len(items) == 2
    assert all(i.reason for i in items)


def test_collection_is_idempotent() -> None:
    """重复采集不产生重复复核单。"""
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb, meta_store=_MetaStub([_doc("d1")], [_chunk("d1", 0.5)]))
    collector.collect()
    collector.collect()
    assert wb.count(kind=ReviewKind.CHUNK) == 1


def test_resolved_item_is_not_requeued() -> None:
    """已处置的复核单不被重新入队。"""
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb, meta_store=_MetaStub([_doc("d1")], [_chunk("d1", 0.5)]))
    collector.collect()
    item = wb.list(kind=ReviewKind.CHUNK)[0]
    wb.resolve(item.review_id, ReviewAction.CONFIRM, reviewer="alice")
    collector.collect()
    assert wb.count(kind=ReviewKind.CHUNK) == 1
    assert wb.get(item.review_id).status is ReviewStatus.CONFIRMED


def test_snapshot_reports_counts_by_kind() -> None:
    wb = ReviewWorkbench()
    collector = ReviewCollector(wb, meta_store=_MetaStub([_doc("d1")], [_chunk("d1", 0.5)]))
    collector.collect()
    snap = collector.snapshot()
    assert snap["total"] == 1
    assert snap["by_kind"]["chunk"] == 1
    assert snap["by_kind"]["alignment"] == 0


# ============================ 处置 ============================
def test_confirm_action() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    resolved = wb.resolve("r1", ReviewAction.CONFIRM, reviewer="alice", note="ok")
    assert resolved.status is ReviewStatus.CONFIRMED
    assert resolved.history[0]["reviewer"] == "alice"


def test_reject_action() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    assert wb.resolve("r1", ReviewAction.REJECT, reviewer="bob").status is ReviewStatus.REJECTED


def test_correct_action_requires_correction() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    with pytest.raises(ValueError, match="correction"):
        wb.resolve("r1", ReviewAction.CORRECT, reviewer="carol")
    resolved = wb.resolve(
        "r1", ReviewAction.CORRECT, reviewer="carol", correction="修正后的分片"
    )
    assert resolved.status is ReviewStatus.CORRECTED
    assert resolved.context["corrected_text"] == "修正后的分片"


def test_rollback_action() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.ALIGNMENT))
    assert (
        wb.resolve("r1", ReviewAction.ROLLBACK, reviewer="dave").status
        is ReviewStatus.ROLLED_BACK
    )


def test_double_resolution_is_rejected() -> None:
    """复核单不可重复处置 —— 处置有责任人，必须唯一。"""
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    wb.resolve("r1", ReviewAction.CONFIRM, reviewer="alice")
    with pytest.raises(ValueError, match="已处置"):
        wb.resolve("r1", ReviewAction.REJECT, reviewer="bob")


def test_resolve_unknown_review_raises_keyerror() -> None:
    wb = ReviewWorkbench()
    with pytest.raises(KeyError):
        wb.resolve("nope", ReviewAction.CONFIRM, reviewer="alice")


def test_clear_resolved_keeps_pending() -> None:
    """清理只清已处置的 —— 未处置的是待办，不能丢。"""
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    wb.submit(ReviewItem(review_id="r2", kind=ReviewKind.CHUNK))
    wb.resolve("r1", ReviewAction.CONFIRM, reviewer="alice")
    removed = wb.clear_resolved()
    assert removed == 1
    assert wb.count() == 1
    assert wb.list()[0].review_id == "r2"


def test_filter_by_status() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    wb.submit(ReviewItem(review_id="r2", kind=ReviewKind.ALIGNMENT))
    wb.resolve("r1", ReviewAction.CONFIRM, reviewer="alice")
    assert wb.count(status=ReviewStatus.CONFIRMED) == 1
    assert wb.count(status=ReviewStatus.PENDING) == 1


def test_pagination() -> None:
    wb = ReviewWorkbench()
    for i in range(5):
        wb.submit(ReviewItem(review_id=f"r{i}", kind=ReviewKind.CHUNK))
    assert len(wb.list(limit=2)) == 2
    assert wb.list(limit=2, offset=2)[0].review_id == "r2"


def test_item_to_dict_is_json_safe() -> None:
    wb = ReviewWorkbench()
    wb.submit(ReviewItem(review_id="r1", kind=ReviewKind.CHUNK))
    payload = wb.get("r1").to_dict()
    assert payload["kind"] == "chunk"
    assert payload["status"] == "pending"
    assert isinstance(payload["context"], dict)


def _outcome(status: AlignmentStatus, high_risk: bool):
    from vnokh.services.alignment import AlignmentOutcome

    return AlignmentOutcome(
        mention="P-1108",
        target_node_id="Part:p-1108",
        confidence=0.95,
        status=status,
        high_risk=high_risk,
        candidates=(),
        reason="测试",
    )


def test_alignment_record_creation_is_stable() -> None:
    """对齐记录 id 稳定 → 采集幂等的基础。"""
    service = EntityAlignmentService()
    r1 = service.record(_outcome(AlignmentStatus.PENDING_REVIEW, True), "align-1")
    r2 = service.record(_outcome(AlignmentStatus.PENDING_REVIEW, True), "align-1")
    assert r1.alignment_id == r2.alignment_id
    assert isinstance(r1, AlignmentRecord)


def test_pending_reviews_lists_only_pending() -> None:
    service = EntityAlignmentService()
    service.record(_outcome(AlignmentStatus.PENDING_REVIEW, False), "a1")
    service.record(_outcome(AlignmentStatus.AUTO_CONFIRMED, False), "a2")
    assert len(service.pending_reviews()) == 1
