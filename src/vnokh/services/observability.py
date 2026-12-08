"""可观测性基础设施（FR-13 / PRD 第 11 章 / SEC-8 审计）。

两个职责：

1. **指标**（Prometheus 文本格式，无外部依赖）——通用指标 + 图谱专属指标。
2. **审计**（SEC-8 必记字段）——提问/答案原文、意图、命中文档、命中图谱路径与边型、
   用户、时间、IP、trace_id、权限判定、脱敏记录。

设计取舍：**不引入 prometheus_client 依赖**。PRD 只要求指标可被采集，
Prometheus 的 scrape 端点接受文本格式；自实现 40 行即可，避免为一个 M0
骨架引入额外运行时依赖与版本兼容负担（M1 若需 Histogram/标签体系再切换）。

审计日志**持久化**（SEC-8）：``AuditLog`` 支持挂载 ``AuditStore`` 后端
（SQLite / PostgreSQL），记录双写，进程重启后仍可查；
保留期按 180 天清理，个保法可按用户整删。详见 ``domain/audit.py`` 与
``adapters/audit_store.py``。
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from vnokh.domain.audit import AUDIT_RETENTION_DAYS, AuditRecord

#: 审计日志保留条数（内存态环形缓冲；持久化态不受此限制）
DEFAULT_AUDIT_CAPACITY = 1000


# ============================ 指标 ============================
@dataclass
class _Series:
    """单个指标序列。"""

    name: str
    help: str
    type: str = "gauge"
    labels: dict[str, str] = field(default_factory=dict)
    value: float = 0.0

    def render(self) -> str:
        labels = ""
        if self.labels:
            inner = ",".join(f'{k}="{v}"' for k, v in sorted(self.labels.items()))
            labels = "{" + inner + "}"
        return f"{self.name}{labels} {self.value}"


class MetricsRegistry:
    """极简 Prometheus 文本格式指标注册表（线程安全）。

    只提供 M0 需要的四种类型：``gauge`` / ``counter`` / ``histogram``（简化为分桶计数）
    与 ``summary``（简化为 sum + count）。足够 PRD 11.1 的指标清单。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], _Series] = {}
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], _Series] = {}
        self._histograms: dict[str, dict[str, Any]] = {}
        self._help: dict[str, str] = {}

    # ---------- 声明 ----------
    def describe(self, name: str, help_text: str) -> None:
        with self._lock:
            self._help[name] = help_text

    # ---------- 写入 ----------
    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        key = (name, _label_key(labels))
        with self._lock:
            self._gauges[key] = _Series(name, self._help.get(name, ""), "gauge", dict(labels), value)

    def inc_counter(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, _label_key(labels))
        with self._lock:
            existing = self._counters.get(key)
            if existing is None:
                self._counters[key] = _Series(name, self._help.get(name, ""), "counter", dict(labels), value)
            else:
                existing.value += value

    def observe(self, name: str, value: float, **labels: str) -> None:
        """观测一个值（延迟/成本），记入 histogram。"""
        label_key = _label_key(labels)
        with self._lock:
            bucket = self._histograms.setdefault(
                name, {"help": self._help.get(name, ""), "series": {}, "buckets": _default_buckets()}
            )
            series = bucket["series"].setdefault(
                label_key, {"labels": dict(labels), "counts": dict.fromkeys(bucket["buckets"], 0), "sum": 0.0, "count": 0}
            )
            for edge in bucket["buckets"]:
                if value <= edge:
                    series["counts"][edge] += 1
            series["sum"] += value
            series["count"] += 1

    # ---------- 渲染 ----------
    def render(self) -> str:
        """渲染为 Prometheus 文本格式。

        已 ``describe`` 但尚无样本的指标也会输出 HELP/TYPE 头
        （Prometheus 语义：指标存在但值为空）。
        """
        with self._lock:
            lines: list[str] = []
            emitted: set[str] = set()

            # 先输出所有已声明但尚无样本的指标
            for name, help_text in sorted(self._help.items()):
                if name not in emitted:
                    lines.append(f"# HELP {name} {help_text}")
                    lines.append(f"# TYPE {name} gauge")
                    emitted.add(name)

            for (name, _), series in sorted(self._gauges.items()):
                if name not in emitted:
                    if name in self._help:
                        lines.append(f"# HELP {name} {self._help[name]}")
                    lines.append(f"# TYPE {name} gauge")
                    emitted.add(name)
                lines.append(series.render())

            for (name, _), series in sorted(self._counters.items()):
                if name not in emitted:
                    if name in self._help:
                        lines.append(f"# HELP {name} {self._help[name]}")
                    lines.append(f"# TYPE {name} counter")
                    emitted.add(name)
                lines.append(series.render())

            for name, bucket in sorted(self._histograms.items()):
                if name not in emitted:
                    if bucket.get("help"):
                        lines.append(f"# HELP {name} {bucket['help']}")
                    lines.append(f"# TYPE {name} histogram")
                    emitted.add(name)
                for _key, series in sorted(bucket["series"].items()):
                    for edge, count in series["counts"].items():
                        labels = ",".join(
                            [f'le="{edge}"', *[f'{k}="{v}"' for k, v in sorted(series["labels"].items())]]
                        )
                        lines.append(f"{name}_bucket{{{labels}}} {count}")
                    base = ",".join(f'{k}="{v}"' for k, v in sorted(series["labels"].items()))
                    suffix = f"{{{base}}}" if base else ""
                    lines.append(f"{name}_sum{suffix} {series['sum']}")
                    lines.append(f"{name}_count{suffix} {series['count']}")

            return "\n".join(lines) + "\n"


def _label_key(labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((k, str(v)) for k, v in labels.items()))


def _default_buckets() -> list[float]:
    """默认延迟分桶（ms）。"""
    return [5, 10, 25, 50, 100, 200, 300, 500, 1000, 2000, 5000]


# ============================ 审计 ============================
class AuditLog:
    """审计日志 —— 内存环形缓冲 + **持久化后端**（SEC-8）。

    **M1 变化（2026-12-07）**：SEC-8 要求"独立存储只读保留 180 天"。
    此前本类只做进程内环形缓冲，进程重启即全部丢失。现在：

    - ``store`` 参数传入一个 ``AuditStore`` 实现（SQLite / Postgres）→
      记录**双写**（内存 + 持久化），进程重启后仍可查；
    - 不传 ``store`` → 退化为纯内存态（测试与临时调试用）。

    **内存态仍是环形缓冲**（只保留最近 N 条用于快速查询/导出），
    但**持久化态不受容量限制** —— 保留期由 ``store.purge_expired()`` 按
    180 天控制，不靠环形缓冲截断。

    **只读性**：``AuditStore`` 端口刻意不提供 update 方法 —— 审计记录
    写入后不可修改（append-only）。唯一的删除入口是
    :meth:`purge_user`（个保法可删除）与 :meth:`purge_expired`（保留期到期）。
    """

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_AUDIT_CAPACITY,
        sink: Any | None = None,
        store: Any | None = None,
    ) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=capacity)
        self._sink = sink
        self._store = store
        self._lock = threading.Lock()

    def record(self, record: AuditRecord) -> None:
        """写入一条审计记录（内存 + 持久化双写）。"""
        with self._lock:
            self._records.append(record)
        if self._sink is not None:
            self._sink(record)
        if self._store is not None:
            self._store.append(record)

    def records(self) -> list[AuditRecord]:
        """内存态记录（最近 N 条）。

        若配置了持久化后端，**优先从后端读回**（进程重启后内存为空，
        但持久化数据必须能查）。
        """
        if self._store is not None:
            return self._store.query(limit=self._capacity())
        with self._lock:
            return list(self._records)

    def _capacity(self) -> int:
        return self._records.maxlen or DEFAULT_AUDIT_CAPACITY

    def export_jsonl(self) -> str:
        """导出为 JSONL（每行一条）。"""
        return "\n".join(r.to_json() for r in self.records())

    def query(
        self,
        *,
        user_id: str | None = None,
        category: str | None = None,
        trace_id: str | None = None,
        since: dt.datetime | None = None,
        until: dt.datetime | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[AuditRecord]:
        """按条件查询（需持久化后端；纯内存态返回全部匹配项）。"""
        if self._store is not None:
            return self._store.query(
                user_id=user_id,
                category=category,
                trace_id=trace_id,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
            )
        records = self.records()
        if user_id is not None:
            records = [r for r in records if r.user_id == user_id]
        if category is not None:
            records = [r for r in records if r.category == category]
        if trace_id is not None:
            records = [r for r in records if r.trace_id == trace_id]
        if since is not None:
            records = [r for r in records if r.timestamp >= since]
        if until is not None:
            records = [r for r in records if r.timestamp <= until]
        return records[offset : offset + limit]

    def purge_user(self, user_id: str) -> int:
        """个保法可删除：整用户删除。"""
        if self._store is None:
            with self._lock:
                kept = deque(
                    (r for r in self._records if r.user_id != user_id),
                    maxlen=self._records.maxlen,
                )
                self._records = kept
            return 0
        return self._store.purge_user(user_id)

    def purge_expired(self, *, retention_days: int = AUDIT_RETENTION_DAYS) -> int:
        """保留期到期清理（SEC-8：180 天）。"""
        if self._store is None:
            return 0
        return self._store.purge_expired(retention_days=retention_days)

    def clear(self) -> None:
        """清空内存态（**不动持久化后端** —— 那需要显式 purge）。"""
        with self._lock:
            self._records.clear()

    @property
    def persistent(self) -> bool:
        """是否配置了持久化后端。"""
        return self._store is not None

    def __len__(self) -> int:
        if self._store is not None:
            return self._store.count()
        with self._lock:
            return len(self._records)


# ============================ 组合 ============================
@dataclass
class Observability:
    """指标 + 审计的组合根（装配层注入）。"""

    metrics: MetricsRegistry = field(default_factory=MetricsRegistry)
    audit: AuditLog = field(default_factory=AuditLog)
    #: 全局 trace 计数器
    _seq: int = 0

    def next_trace_id(self) -> str:
        with self._lock:
            self._seq += 1
            return f"trace-{self._seq:08d}-{int(time.time() * 1000):x}"

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, record: AuditRecord) -> None:
        self.audit.record(record)


def declare_core_metrics(metrics: MetricsRegistry) -> None:
    """声明 PRD 11.1 的核心指标（通用 + 图谱专属）。"""
    metrics.describe("vnokh_query_total", "问答请求总数")
    metrics.describe("vnokh_query_error_total", "问答错误数（按 error_code）")
    metrics.describe("vnokh_query_latency_ms", "问答端到端延迟（ms）")
    metrics.describe("vnokh_refusal_total", "拒答数（按拒答类型）")
    metrics.describe("vnokh_danger_interrupt_total", "危险中断命中数（按 kind）")
    metrics.describe("vnokh_gateway_block_total", "出口网关拦截数（按 check）")
    metrics.describe("vnokh_llm_cost_cny", "LLM 成本累计（CNY）")
    metrics.describe("vnokh_llm_call_total", "LLM 调用次数")
    metrics.describe("vnokh_daily_budget_cny", "日预算围栏额度（CNY）")
    metrics.describe("vnokh_budget_usage_ratio", "日预算使用率（0..1+）")
    metrics.describe("vnokh_permission_denied_total", "权限拒绝数（按 reason）")
    metrics.describe("vnokh_recall_latency_ms", "各路召回耗时（ms）")
    metrics.describe("vnokh_recall_hits", "各路召回命中数")
    metrics.describe("vnokh_graph_edge_type_ratio", "图谱边分型占比")
    metrics.describe("vnokh_multihop_depth", "多跳深度分布")
    metrics.describe("vnokh_inference_decay_blocked_total", "置信衰减阻断的多跳数")
    metrics.describe("vnokh_provenance_missing_total", "缺失 provenance 的引用数")
    metrics.describe("vnokh_alignment_pending_count", "待人工确认的对齐数")
    metrics.describe("vnokh_graph_query_timeout_total", "图查询超时/熔断数")
    metrics.describe("vnokh_rate_limit_rejected_total", "限流拒绝数（按维度）")
    metrics.describe("vnokh_degraded_total", "降级次数（按原因）")
    metrics.describe("vnokh_poison_blocked_total", "投毒拦截数（按闸：upload/chunk/retrieval/generation）")
    metrics.describe("vnokh_poison_stripped_total", "投毒语句剥离数（按闸）")
    metrics.describe("vnokh_poison_quarantined_total", "投毒隔离文档数（按判定）")
    metrics.describe("vnokh_graph_poison_downgraded_total", "图谱投毒降级边数（fact→inferred）")
    metrics.describe("vnokh_graph_dual_confirm_pending_count", "待双人确认的事实关系数")
    metrics.describe("vnokh_community_summary_cite_blocked_count", "社区摘要引用拦截数（G-RAG-6）")
    metrics.describe("vnokh_community_count", "社区总数")
    metrics.describe("vnokh_community_modularity", "图谱模块度")
    # M3 图缓存（PRD 风险 6：缓存热点子图）
    metrics.describe("vnokh_graph_cache_hit_total", "图缓存命中数")
    metrics.describe("vnokh_graph_cache_miss_total", "图缓存未命中数")
    metrics.describe("vnokh_graph_cache_invalidation_total", "图缓存失效数")
    metrics.describe("vnokh_graph_cache_error_total", "图缓存后端错误数")


__all__ = [
    "AuditLog",
    "AuditRecord",
    "MetricsRegistry",
    "Observability",
    "declare_core_metrics",
]
