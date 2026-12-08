"""FR-14 反馈回流：工单记录 + 重复失败简单聚类。"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any


def normalize_feedback_query(text: str) -> str:
    """归一化问句：去空白标点、小写，供聚类哈希。"""
    if not text:
        return ""
    lowered = text.strip().lower()
    lowered = re.sub(r"[\s\W_]+", "", lowered, flags=re.UNICODE)
    return lowered


def cluster_id_for(query: str) -> str:
    norm = normalize_feedback_query(query)
    if not norm:
        return "empty"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


@dataclass
class FeedbackTicket:
    ticket_id: str
    priority: str
    sla_hours: int
    session_id: str = ""
    query: str = ""
    answer: str = ""
    rating: int = 0
    comment: str = ""
    safety_related: bool = False
    cluster_id: str = ""
    created_at: float = field(default_factory=time.time)


@dataclass
class FeedbackCluster:
    cluster_id: str
    normalized_query: str
    count: int = 0
    sample_ticket_ids: list[str] = field(default_factory=list)
    last_rating: int = 0
    last_priority: str = "P3"
    last_query: str = ""


class FeedbackStore:
    """进程内反馈库（演示/local）；可替换为 PG。"""

    def __init__(self, *, max_sample: int = 8) -> None:
        self._lock = threading.Lock()
        self._tickets: dict[str, FeedbackTicket] = {}
        self._clusters: dict[str, FeedbackCluster] = {}
        self._max_sample = max_sample
        self._seq = 0

    def record(
        self,
        *,
        priority: str,
        sla_hours: int,
        session_id: str = "",
        query: str = "",
        answer: str = "",
        rating: int = 0,
        comment: str = "",
        safety_related: bool = False,
        ticket_id: str | None = None,
    ) -> FeedbackTicket:
        cid = cluster_id_for(query)
        with self._lock:
            self._seq += 1
            tid = ticket_id or f"fb-{self._seq:05d}"
            ticket = FeedbackTicket(
                ticket_id=tid,
                priority=priority,
                sla_hours=sla_hours,
                session_id=session_id,
                query=query,
                answer=answer,
                rating=rating,
                comment=comment,
                safety_related=safety_related,
                cluster_id=cid,
            )
            self._tickets[tid] = ticket
            cluster = self._clusters.get(cid)
            if cluster is None:
                cluster = FeedbackCluster(
                    cluster_id=cid,
                    normalized_query=normalize_feedback_query(query),
                )
                self._clusters[cid] = cluster
            cluster.count += 1
            cluster.last_rating = rating
            cluster.last_priority = priority
            cluster.last_query = query
            if tid not in cluster.sample_ticket_ids:
                cluster.sample_ticket_ids.append(tid)
                if len(cluster.sample_ticket_ids) > self._max_sample:
                    cluster.sample_ticket_ids = cluster.sample_ticket_ids[-self._max_sample :]
            return ticket

    def get_cluster(self, cluster_id: str) -> FeedbackCluster | None:
        with self._lock:
            return self._clusters.get(cluster_id)

    def list_clusters(self, *, limit: int = 50, min_count: int = 1) -> list[FeedbackCluster]:
        with self._lock:
            items = [c for c in self._clusters.values() if c.count >= min_count]
            items.sort(key=lambda c: (-c.count, c.cluster_id))
            return items[: max(0, limit)]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tickets": len(self._tickets),
                "clusters": len(self._clusters),
                "repeat_clusters": sum(1 for c in self._clusters.values() if c.count >= 2),
            }


__all__ = [
    "FeedbackCluster",
    "FeedbackStore",
    "FeedbackTicket",
    "cluster_id_for",
    "normalize_feedback_query",
]
