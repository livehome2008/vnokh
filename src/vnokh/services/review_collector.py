"""复核队列采集器 —— 把各服务产出的"待复核"信号聚合成复核单。

**采集来源**（全部是**派生数据**，随时可从源头重算）：

| 来源 | 信号 | 复核动作 |
|---|---|---|
| 元数据库 | 分片 ``parse_confidence < 0.9``（FR-2） | 确认 / 修正分片 |
| 对齐服务 | ``PENDING_REVIEW`` 的对齐记录（G-RAG-4） | 双人确认 / 驳回 / 回滚 |
| 流水线 | ``dual_confirm_edges``（SEC-2 rank ≤ 4） | 双人确认入库 / 驳回 |
| 元数据库 | 文档状态 ``QUARANTINED``（SEC-2 闸 1） | 放行 / 拒收 |

**设计要点**：采集器是**幂等**的 —— 重复采集不会产生重复复核单
（``review_id`` 确定性生成）。这很重要：采集是幂等的，处置**不是**
（处置有状态、有责任人，必须留痕）。
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from vnokh.domain.enums import DocumentStatus
from vnokh.services.review import ReviewItem, ReviewKind, ReviewWorkbench

#: 分片复核阈值（FR-2：parse_confidence < 0.9 强制人工复核）
CHUNK_REVIEW_THRESHOLD = 0.9


class ReviewCollector:
    """复核队列采集器。"""

    def __init__(
        self,
        workbench: ReviewWorkbench,
        *,
        meta_store=None,
        alignment_service=None,
        chunk_threshold: float = CHUNK_REVIEW_THRESHOLD,
    ) -> None:
        self._wb = workbench
        self._meta = meta_store
        self._align = alignment_service
        self._threshold = chunk_threshold

    def collect(self) -> dict[str, int]:
        """采集一次，返回各类型数量。"""
        counts = {
            ReviewKind.CHUNK.value: 0,
            ReviewKind.ALIGNMENT.value: 0,
            ReviewKind.DUAL_CONFIRM_EDGE.value: 0,
            ReviewKind.QUARANTINE.value: 0,
        }
        counts[ReviewKind.CHUNK.value] = self._collect_chunks()
        counts[ReviewKind.ALIGNMENT.value] = self._collect_alignments()
        counts[ReviewKind.QUARANTINE.value] = self._collect_quarantined()
        return counts

    # ---------- 低置信分片 ----------
    def _collect_chunks(self) -> int:
        if self._meta is None:
            return 0
        count = 0
        for doc in self._meta.list_documents():
            for chunk in self._meta.list_chunks(doc.doc_id, doc.version):
                if chunk.parse_confidence >= self._threshold:
                    continue
                review_id = f"chunk-{chunk.chunk_uid}"
                existing = self._wb.get(review_id)
                if existing is not None and existing.status.value != "pending":
                    continue  # 已处置 —— 不重新入队
                self._wb.submit(
                    ReviewItem(
                        review_id=review_id,
                        kind=ReviewKind.CHUNK,
                        target_id=chunk.chunk_uid,
                        summary=f"分片置信度 {chunk.parse_confidence:.2f} < {self._threshold}",
                        reason="FR-2：解析置信度不足，需人工确认分片边界与内容",
                        context={
                            "doc_id": doc.doc_id,
                            "version": doc.version,
                            "text": chunk.text,
                            "strategy": chunk.strategy,
                            "parse_confidence": chunk.parse_confidence,
                        },
                        created_at=dt.datetime.now(dt.UTC),
                    )
                )
                count += 1
        return count

    # ---------- 待确认对齐 ----------
    def _collect_alignments(self) -> int:
        if self._align is None:
            return 0
        count = 0
        for record in self._align.pending_reviews():
            review_id = f"align-{record.alignment_id}"
            existing = self._wb.get(review_id)
            if existing is not None and existing.status.value != "pending":
                continue
            self._wb.submit(
                ReviewItem(
                    review_id=review_id,
                    kind=ReviewKind.ALIGNMENT,
                    target_id=record.alignment_id,
                    summary=f"对齐待确认：{record.mention} → {record.target_node_id}",
                    reason=(
                        "G-RAG-4：高风险实体（件号/安全件），须双人确认"
                        if record.high_risk
                        else "G-RAG-4：对齐置信度不足，强制人工确认"
                    ),
                    context={
                        "mention": record.mention,
                        "target_node_id": record.target_node_id,
                        "confidence": record.confidence,
                        "high_risk": record.high_risk,
                        "candidate_set": list(record.candidate_set),
                        "alignment_id": record.alignment_id,
                    },
                    created_at=dt.datetime.now(dt.UTC),
                )
            )
            count += 1
        return count

    # ---------- 隔离文档 ----------
    def _collect_quarantined(self) -> int:
        if self._meta is None:
            return 0
        count = 0
        for doc in self._meta.list_documents(status=DocumentStatus.QUARANTINED.value):
            review_id = f"quarantine-{doc.doc_id}-v{doc.version}"
            existing = self._wb.get(review_id)
            if existing is not None and existing.status.value != "pending":
                continue
            self._wb.submit(
                ReviewItem(
                    review_id=review_id,
                    kind=ReviewKind.QUARANTINE,
                    target_id=doc.doc_id,
                    summary=f"文档 {doc.doc_id} 处于隔离区，等待投毒扫描结论",
                    reason="SEC-2 闸 1：隔离区文档需人工判定放行或拒收",
                    context={
                        "doc_id": doc.doc_id,
                        "version": doc.version,
                        "title": doc.title,
                        "doc_type": doc.doc_type.value,
                        "status": doc.status.value,
                    },
                    created_at=dt.datetime.now(dt.UTC),
                )
            )
            count += 1
        return count

    # ---------- 双人确认边（由流水线结果登记） ----------
    def register_dual_confirm_edges(
        self, doc_id: str, edge_ids: list[str], *, version: int = 1
    ) -> int:
        """登记待双人确认的边（SEC-2 rank ≤ 4）。

        由建图流水线在建图完成后调用 —— 这批边**尚未入库**，
        双人确认后才放行。
        """
        count = 0
        for edge_id in edge_ids:
            review_id = f"edge-{doc_id}-v{version}-{edge_id}"
            existing = self._wb.get(review_id)
            if existing is not None and existing.status.value != "pending":
                continue
            self._wb.submit(
                ReviewItem(
                    review_id=review_id,
                    kind=ReviewKind.DUAL_CONFIRM_EDGE,
                    target_id=edge_id,
                    summary=f"边 {edge_id} 来源效力等级 rank≤4，须双人确认后入库",
                    reason="SEC-2：法规/国标/企标的事实关系须双人确认（GraphPoisonGuard）",
                    context={"doc_id": doc_id, "version": version, "edge_id": edge_id},
                    created_at=dt.datetime.now(dt.UTC),
                )
            )
            count += 1
        return count

    def snapshot(self) -> dict[str, Any]:
        """当前队列概览。"""
        counts: dict[str, int] = {}
        for kind in ReviewKind:
            counts[kind.value] = self._wb.count(kind=kind)
        return {"total": sum(counts.values()), "by_kind": counts}


__all__ = ["CHUNK_REVIEW_THRESHOLD", "ReviewCollector"]
