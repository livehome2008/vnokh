"""FR-10 召回金标集（进程内 CRUD + Recall@k 跑批）。"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RecallGoldenCase:
    case_id: str
    query: str
    expected_chunk_uids: list[str]
    modes: list[str] = field(
        default_factory=lambda: ["graph", "vector", "bm25", "sql", "hybrid"]
    )
    top_k: int = 10
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class RecallGoldenStore:
    """金标用例内存库。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cases: dict[str, RecallGoldenCase] = {}

    def upsert(self, case: RecallGoldenCase) -> RecallGoldenCase:
        with self._lock:
            existing = self._cases.get(case.case_id)
            if existing is not None:
                case.created_at = existing.created_at
            case.updated_at = time.time()
            self._cases[case.case_id] = case
            return case

    def create(
        self,
        *,
        query: str,
        expected_chunk_uids: list[str],
        modes: list[str] | None = None,
        top_k: int = 10,
        tags: list[str] | None = None,
        notes: str = "",
        case_id: str | None = None,
    ) -> RecallGoldenCase:
        cid = case_id or f"rg-{uuid.uuid4().hex[:10]}"
        case = RecallGoldenCase(
            case_id=cid,
            query=query,
            expected_chunk_uids=list(expected_chunk_uids),
            modes=list(modes or ["graph", "vector", "bm25", "sql", "hybrid"]),
            top_k=top_k,
            tags=list(tags or []),
            notes=notes,
        )
        return self.upsert(case)

    def get(self, case_id: str) -> RecallGoldenCase | None:
        with self._lock:
            return self._cases.get(case_id)

    def delete(self, case_id: str) -> bool:
        with self._lock:
            return self._cases.pop(case_id, None) is not None

    def list(self, *, tag: str | None = None, limit: int = 200) -> list[RecallGoldenCase]:
        with self._lock:
            items = list(self._cases.values())
        if tag:
            items = [c for c in items if tag in c.tags]
        items.sort(key=lambda c: c.updated_at, reverse=True)
        return items[: max(0, limit)]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"cases": len(self._cases)}


def recall_at_k(retrieved: list[str], expected: list[str], *, k: int) -> float:
    """Recall@k：期望 uid 中落入 Top-k 的比例。"""
    if not expected:
        return 1.0
    top = set(retrieved[:k])
    hit = sum(1 for uid in expected if uid in top)
    return hit / len(expected)


def seed_default_golden(store: RecallGoldenStore) -> int:
    """写入演示金标（不绑定真实语料 uid，仅作 CRUD/跑批骨架）。"""
    samples = [
        (
            "rg-demo-torque",
            "前制动盘紧固扭矩是多少？",
            ["demo-chunk-torque"],
            ["hybrid", "bm25", "vector"],
        ),
        (
            "rg-demo-dtc",
            "故障码 P0300 是什么意思",
            ["demo-chunk-p0300"],
            ["sql", "bm25", "hybrid"],
        ),
    ]
    n = 0
    for cid, query, uids, modes in samples:
        if store.get(cid) is None:
            store.create(
                case_id=cid,
                query=query,
                expected_chunk_uids=uids,
                modes=modes,
                tags=["demo"],
                notes="演示金标；入库后请改成真实 chunk_uid",
            )
            n += 1
    return n


__all__ = [
    "RecallGoldenCase",
    "RecallGoldenStore",
    "recall_at_k",
    "seed_default_golden",
]
