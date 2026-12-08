"""FR-14 反馈聚类。"""

from __future__ import annotations

from vnokh.services.feedback_store import FeedbackStore, cluster_id_for, normalize_feedback_query


def test_normalize_and_cluster_hash() -> None:
    assert normalize_feedback_query("  扭矩？？ ") == normalize_feedback_query("扭矩")
    assert cluster_id_for("前制动盘扭矩") == cluster_id_for("前制动盘 扭矩!!!")


def test_repeat_feedback_increments_cluster() -> None:
    store = FeedbackStore()
    a = store.record(priority="P2", sla_hours=72, query="扭矩不准", rating=-1)
    b = store.record(priority="P2", sla_hours=72, query="扭矩 不准！！", rating=-1)
    assert a.cluster_id == b.cluster_id
    cluster = store.get_cluster(a.cluster_id)
    assert cluster is not None
    assert cluster.count == 2
    repeats = store.list_clusters(min_count=2)
    assert len(repeats) == 1
    assert store.stats()["repeat_clusters"] == 1
