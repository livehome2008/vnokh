"""FR-13 可观测性 —— 链路追踪 Span 树（PRD 11.4）。

PRD 11.4 原文：

> ### 11.4 Langfuse 埋点 Span 树（自托管，正文只存哈希+脱敏摘要）
>
> ```
> query
> ├─ danger_trie
> ├─ intent_classify
> ├─ variant_extract
> ├─ prefilter
> ├─ entity_link
> ├─ graph_recall (graph_multihop)
> ├─ hybrid_recall (vector/bm25/sql)
> ├─ authority_resolve
> ├─ batch_check
> ├─ generate
> └─ output_gateway (step/authority/number/inference/provenance)
> ```

**为什么需要 Span 树（不只是指标）**：

指标只能回答"哪里慢了""哪里错了"，回答不了**"这次为什么答错"**。
PRD 18.2 的质量排查五步法第 2 步就是"看 trace span 树定位阶段" ——
没有 Span 树，这一页就是空话。

**核心设计取舍**：Span 树是**诊断设施**，不是审计设施。两者语义不同：

| | 审计（SEC-8） | Span 树（FR-13） |
|---|---|---|
| 目的 | **合规**（证明发生了什么） | **诊断**（定位为什么错） |
| 内容 | 提问/答案**原文** | 正文**只存哈希 + 脱敏摘要** |
| 保留 | 180 天，只读，不可变 | 短期，可采样 |
| 丢失后果 | **合规事故** | 丢一次诊断线索 |

**铁律：正文只存哈希 + 脱敏摘要** —— Span 会进第三方（自托管 Langfuse），
把维修手册原文、用户提问原文塞进 tracing 系统等于**扩大数据暴露面**。
本模块对所有可能含正文的字段强制脱敏。

**Provider 分发**：``memory``（本地内存，供测试与单机）/ ``langfuse``
（自托管 OTLP/HTTP）。未实现的 provider **启动即失败**（装配层 fail-fast）。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

#: Span 名称 —— 与 PRD 11.4 的树**逐一对应**（顺序即执行顺序）
SPAN_NAMES: tuple[str, ...] = (
    "danger_trie",
    "intent_classify",
    "variant_extract",
    "prefilter",
    "entity_link",
    "graph_recall",
    "hybrid_recall",
    "authority_resolve",
    "batch_check",
    "generate",
    "output_gateway",
)

#: 根 span 名
ROOT_SPAN_NAME = "query"

#: 脱敏摘要的最大长度
REDACTED_SUMMARY_MAX_LEN = 200

#: 正文哈希的盐 —— 避免裸哈希被彩虹表反查
HASH_SALT = b"vnokh-trace-v1"


def hash_content(text: str) -> str:
    """正文 → 稳定哈希（SHA-256 前 16 hex）。

    带盐 —— 裸哈希对低熵内容（如常见件号）可被彩虹表反查，
    加盐后仍可用于"同一内容是否一致"的比对，但不能反推原文。
    """
    digest = hashlib.sha256(HASH_SALT + text.encode("utf-8")).hexdigest()
    return digest[:16]


def redact_text(text: str, *, max_len: int = REDACTED_SUMMARY_MAX_LEN) -> str:
    """正文 → 脱敏摘要。

    **不返回原文的任何片段** —— 只返回长度 + 哈希 + 首尾各若干字符的
    **结构性**描述。实际上更保守：只返回长度与哈希。

    例外：短文本（如 12 字以内）不截断原样返回？—— **否**。
    即使短文本也可能是 VIN。统一只返回长度与哈希。
    """
    if not text:
        return ""
    return f"[len={len(text)} sha256={hash_content(text)}]"


@dataclass
class Span:
    """一个追踪 span。

    ``attributes`` 只放**非正文**的结构化信息（计数、耗时、判定结果）；
    正文一律走 ``redact_text`` 后放 ``redacted_*`` 字段。
    """

    name: str
    span_id: str
    parent_id: str | None = None
    trace_id: str = ""
    start_time: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.UTC))
    end_time: dt.datetime | None = None
    duration_ms: float = 0.0
    #: 结构化属性（计数 / 判定 / 标签）—— **不含正文**
    attributes: dict[str, Any] = field(default_factory=dict)
    #: 脱敏后的输入摘要（哈希 + 长度）
    input_summary: str = ""
    #: 脱敏后的输出摘要（哈希 + 长度）
    output_summary: str = ""
    #: 子 span
    children: list[Span] = field(default_factory=list)
    #: 异常信息
    error: str | None = None
    #: 是否对正文脱敏（由 Tracer 注入）
    redact: bool = True

    @property
    def is_finished(self) -> bool:
        return self.end_time is not None

    # ---------- 正文摘要 ----------
    def set_input(self, text: str) -> None:
        """记录输入摘要（**自动脱敏**）。

        正文绝不进 Span —— 只留长度与哈希。脱敏后仍可回答
        "两次请求的输入是否一致"，但不能反推原文。
        """
        self.input_summary = redact_text(text) if self.redact else text[:REDACTED_SUMMARY_MAX_LEN]

    def set_output(self, text: str) -> None:
        """记录输出摘要（**自动脱敏**）。"""
        self.output_summary = redact_text(text) if self.redact else text[:REDACTED_SUMMARY_MAX_LEN]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "span_id": self.span_id,
            "parent_id": self.parent_id,
            "trace_id": self.trace_id,
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "duration_ms": round(self.duration_ms, 3),
            "attributes": dict(self.attributes),
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "error": self.error,
            "children": [c.to_dict() for c in self.children],
        }


@dataclass
class Trace:
    """一条完整 trace（root span + 其子树）。"""

    trace_id: str
    root: Span
    user_id: str = ""
    #: trace 级属性（意图、query 哈希等）
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "user_id": self.user_id,
            "attributes": dict(self.attributes),
            "root": self.root.to_dict(),
        }

    def flatten(self) -> list[Span]:
        """展平为列表（按执行顺序）。"""
        out: list[Span] = []

        def walk(span: Span) -> None:
            out.append(span)
            for child in span.children:
                walk(child)

        walk(self.root)
        return out

    def span(self, name: str) -> Span | None:
        """按名查找 span（第一个命中）。"""
        for s in self.flatten():
            if s.name == name:
                return s
        return None


class NullSpan:
    """空 span —— 追踪关闭或无活动 trace 时的替身。

    **不分配对象**（零开销）—— 但接口与 :class:`Span` 一致，
    让埋点代码无需判断"追踪是否开启"。
    """

    __slots__ = ("attributes",)

    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}

    def set_input(self, text: str) -> None:
        return None

    def set_output(self, text: str) -> None:
        return None


#: 当前活动的 trace 上下文（ContextVar —— 天然支持并发请求隔离）
_CURRENT_TRACE: ContextVar[TraceContext | None] = ContextVar(
    "vnokh_current_trace", default=None
)


def current_trace() -> TraceContext | None:
    """当前活动 trace（无则 ``None``）。"""
    return _CURRENT_TRACE.get()


@contextmanager
def span_scope(name: str, **attributes: Any) -> Iterator[Any]:
    """开一个子 span —— 无活动 trace 时退化为 :class:`NullSpan`。

    这是**编排器埋点的推荐入口**：

    .. code-block:: python

        with span_scope("intent_classify") as sp:
            sp.attributes["intent"] = "repair"

    用它而不是 ``ctx.span(...)``，是为了让埋点代码不必关心
    "当前有没有 trace" —— 追踪关闭时零开销。
    """
    ctx = _CURRENT_TRACE.get()
    if ctx is None:
        yield NullSpan()
        return
    with ctx.span(name, **attributes) as sp:
        yield sp


class SpanSink:
    """Span 落地端口。"""

    def emit(self, trace: Trace) -> None: ...

    def flush(self) -> None: ...

    def health(self) -> bool:
        return True


class MemorySpanSink(SpanSink):
    """内存态 Span 落地（local 形态 / 测试）。

    保留最近 N 条 trace 的环形缓冲 —— 诊断用途，够用且不占盘。
    """

    def __init__(self, capacity: int = 200) -> None:
        self._traces: deque[Trace] = deque(maxlen=capacity)
        self._lock = threading.Lock()

    def emit(self, trace: Trace) -> None:
        with self._lock:
            self._traces.append(trace)

    def flush(self) -> None:
        return None

    def traces(self) -> list[Trace]:
        with self._lock:
            return list(self._traces)

    def last(self) -> Trace | None:
        with self._lock:
            return self._traces[-1] if self._traces else None


class Tracer:
    """Span 树追踪器。

    **用法**：

    .. code-block:: python

        tracer = Tracer(sink)
        with tracer.trace("trace-1", user_id="u1") as t:
            with t.span("intent_classify") as s:
                s.attributes["intent"] = "repair"
    """

    def __init__(
        self,
        sink: SpanSink | None = None,
        *,
        enabled: bool = True,
        redact: bool = True,
    ) -> None:
        self._sink = sink or MemorySpanSink()
        self._enabled = enabled
        self._redact = redact
        self._seq = 0
        self._lock = threading.Lock()

    @property
    def sink(self) -> SpanSink:
        return self._sink

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def redact_enabled(self) -> bool:
        """是否对正文脱敏（默认开 —— 这是 PRD 11.4 的硬要求）。"""
        return self._redact

    def _next_span_id(self) -> str:
        with self._lock:
            self._seq += 1
            return f"span-{self._seq:08d}"

    # ---------- trace ----------
    @contextmanager
    def trace(
        self, trace_id: str, *, user_id: str = "", **attributes: Any
    ) -> Iterator[TraceContext]:
        """开启一条 trace（root span = ``query``）。"""
        root = Span(
            name=ROOT_SPAN_NAME,
            span_id=self._next_span_id(),
            trace_id=trace_id,
            attributes=dict(attributes),
            redact=self._redact,
        )
        ctx = TraceContext(tracer=self, trace_id=trace_id, root=root, user_id=user_id)
        token = _CURRENT_TRACE.set(ctx)
        try:
            yield ctx
        finally:
            _CURRENT_TRACE.reset(token)
            ctx.close()

    def emit(self, trace: Trace) -> None:
        if not self._enabled:
            return
        try:
            self._sink.emit(trace)
        except Exception:
            # 追踪失败**绝不影响主链路** —— 埋点是辅助设施，不是关键路径
            pass



class TraceContext:
    """一条 trace 的上下文 —— 持有 root span 并提供子 span 作用域。"""

    def __init__(
        self, *, tracer: Tracer, trace_id: str, root: Span, user_id: str = ""
    ) -> None:
        self._tracer = tracer
        self._trace_id = trace_id
        self._root = root
        self._user_id = user_id
        self._stack: list[Span] = [root]
        self._closed = False

    @property
    def trace_id(self) -> str:
        return self._trace_id

    @property
    def root(self) -> Span:
        return self._root

    @property
    def user_id(self) -> str:
        return self._user_id

    @property
    def current(self) -> Span:
        """当前 span（栈顶）。"""
        return self._stack[-1]

    # ---------- 子 span ----------
    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        """开启一个子 span。

        ``name`` 必须取自 :data:`SPAN_NAMES` —— 但**不强制**（允许扩展），
        拼错名字是诊断质量问题，不是安全问题。
        """
        parent = self.current
        span = Span(
            name=name,
            span_id=self._tracer._next_span_id(),
            parent_id=parent.span_id,
            trace_id=self._trace_id,
            attributes=dict(attributes),
            redact=self._tracer.redact_enabled,
        )
        parent.children.append(span)
        self._stack.append(span)
        start = time.perf_counter()
        try:
            yield span
        except Exception as exc:
            span.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            span.duration_ms = (time.perf_counter() - start) * 1000
            span.end_time = dt.datetime.now(dt.UTC)
            self._stack.pop()

    def set_input(self, text: str) -> None:
        """记录输入摘要（**自动脱敏**）。"""
        self.current.set_input(text)

    def set_output(self, text: str) -> None:
        """记录输出摘要（**自动脱敏**）。"""
        self.current.set_output(text)

    # ---------- 关闭 ----------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._root.end_time is None:
            self._root.end_time = dt.datetime.now(dt.UTC)
        trace = Trace(
            trace_id=self._trace_id,
            root=self._root,
            user_id=self._user_id,
            attributes=dict(self._root.attributes),
        )
        self._tracer.emit(trace)


__all__ = [
    "ROOT_SPAN_NAME",
    "SPAN_NAMES",
    "MemorySpanSink",
    "NullSpan",
    "Span",
    "SpanSink",
    "Trace",
    "TraceContext",
    "Tracer",
    "current_trace",
    "hash_content",
    "redact_text",
    "span_scope",
]
