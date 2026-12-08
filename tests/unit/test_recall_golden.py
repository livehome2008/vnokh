"""FR-10 召回金标。"""

from __future__ import annotations

from vnokh.services.recall_golden import (
    RecallGoldenStore,
    recall_at_k,
    seed_default_golden,
)


def test_recall_at_k() -> None:
    assert recall_at_k(["a", "b", "c"], ["a", "x"], k=2) == 0.5
    assert recall_at_k(["a", "b"], ["a", "b"], k=10) == 1.0
    assert recall_at_k([], [], k=5) == 1.0


def test_golden_crud_and_seed() -> None:
    store = RecallGoldenStore()
    assert seed_default_golden(store) == 2
    assert seed_default_golden(store) == 0
    case = store.create(
        query="火花塞间隙",
        expected_chunk_uids=["c1"],
        tags=["unit"],
    )
    assert store.get(case.case_id) is not None
    assert store.delete(case.case_id) is True
    assert store.stats()["cases"] == 2
