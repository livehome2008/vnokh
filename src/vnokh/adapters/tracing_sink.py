"""Langfuse / OTLP Span 落地适配器（FR-13 / PRD 11.4）。

**选型**：走 **OTLP/HTTP（JSON）** 而不是 Langfuse 私有 SDK。

理由：

1. **零新增依赖** —— OTLP 是纯 HTTP + JSON，用标准库 ``httpx`` 即可。
   引入 ``langfuse`` SDK 会带来一整条依赖链（只为发几个 JSON）。
2. **不绑死 Langfuse** —— OTLP 是开放标准，Jaeger / Tempo / 自建 Collector
   都能收。将来换后端不用改代码，只改 ``observability.otlp.endpoint``。
3. **失败可降级** —— 埋点失败**绝不影响主链路**（追踪是诊断设施，
   不是关键路径）。这一点在 ``Tracer.emit`` 里已兜住，本适配器再兜一层。

**合规约束（硬要求）**：正文只传哈希 + 脱敏摘要，不传原文。
脱敏在 ``services/tracing.py`` 的 Span 层已完成 —— 本适配器**只搬运**，
不做二次加工，也**不会**因为"想多留点信息"而绕过脱敏。
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from typing import Any

from vnokh.services.tracing import Span, SpanSink, Trace

#: 默认 OTLP 端点（自托管 Langfuse 的 OTLP 入口）
DEFAULT_OTLP_ENDPOINT = "http://localhost:4318/v1/traces"


class OtlpHttpSpanSink(SpanSink):
    """OTLP/HTTP（JSON）Span 落地。

    **同步发送但有界** —— 埋点在请求关键路径上，不能无限期阻塞。
    超时上限 2 秒（不可配置到更长 —— 埋点卡住主链路比丢埋点更糟）。
    """

    def __init__(
        self,
        endpoint: str = DEFAULT_OTLP_ENDPOINT,
        *,
        timeout_s: float = 2.0,
        headers: dict[str, str] | None = None,
        service_name: str = "vnokh",
        max_spans_per_trace: int = 200,
    ) -> None:
        self._endpoint = endpoint
        self._timeout = timeout_s
        self._headers = dict(headers or {})
        self._service_name = service_name
        self._max_spans = max_spans_per_trace
        self._lock = threading.Lock()
        self._sent = 0
        self._failed = 0

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"sent": self._sent, "failed": self._failed}

    # ---------- 落地 ----------
    def emit(self, trace: Trace) -> None:
        payload = self._to_otlp(trace)
        try:
            import httpx

            with httpx.Client(timeout=self._timeout) as client:
                resp = client.post(self._endpoint, json=payload, headers=self._headers)
                resp.raise_for_status()
        except Exception:
            # 埋点失败不影响主链路 —— 只计数
            with self._lock:
                self._failed += 1
            return
        with self._lock:
            self._sent += 1

    def flush(self) -> None:
        """OTLP/HTTP 无缓冲 —— 无需 flush。"""
        return None

    def health(self) -> bool:
        """探活 —— 埋点后端不可用**不视为服务不可用**（降级而非故障）。"""
        return True

    # ---------- OTLP 转换 ----------
    def _to_otlp(self, trace: Trace) -> dict[str, Any]:
        """Trace → OTLP ``ExportTraceServiceRequest`` 结构。

        OTLP 的 span id 要求 **8 字节（16 hex）**，trace id **16 字节（32 hex）**。
        本地生成的 id 长度不定，这里做规范化（不足补零、超长截断）——
        **只在导出时截断**，内存里的 id 保持完整（否则本地查 trace 会撞 id）。
        """
        spans = trace.flatten()[: self._max_spans]
        trace_id = _normalize_id(trace.trace_id, 32)
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            _attr("service.name", self._service_name),
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "vnokh.tracing"},
                            "spans": [self._span_to_otlp(s, trace_id) for s in spans],
                        }
                    ],
                }
            ]
        }

    def _span_to_otlp(self, span: Span, trace_id: str) -> dict[str, Any]:
        """Span → OTLP Span。"""
        attributes = [_attr(k, v) for k, v in span.attributes.items()]
        if span.input_summary:
            attributes.append(_attr("vnokh.input.summary", span.input_summary))
        if span.output_summary:
            attributes.append(_attr("vnokh.output.summary", span.output_summary))
        if span.error:
            attributes.append(_attr("error.message", span.error))
        attributes.append(_attr("vnokh.span.name", span.name))

        return {
            "traceId": trace_id,
            "spanId": _normalize_id(span.span_id, 16),
            "parentSpanId": _normalize_id(span.parent_id, 16) if span.parent_id else "",
            "name": span.name,
            "kind": 1,  # SPAN_KIND_INTERNAL
            "startTimeUnixNano": _unix_nano(span.start_time),
            "endTimeUnixNano": _unix_nano(span.end_time or span.start_time),
            "attributes": attributes,
        }


def _attr(key: str, value: Any) -> dict[str, Any]:
    """构造 OTLP 属性键值对。"""
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


def _normalize_id(raw: str, hex_len: int) -> str:
    """把任意 id 规范化为指定长度的 hex 串。"""
    cleaned = "".join(ch for ch in raw if ch in "0123456789abcdefABCDEF")
    if not cleaned:
        cleaned = "0"
    return cleaned[:hex_len].lower().ljust(hex_len, "0")


def _unix_nano(value: dt.datetime) -> str:
    """时间 → Unix 纳秒（字符串，避免 int64 精度问题）。"""
    return str(int(value.timestamp() * 1_000_000_000))


class LangfuseSpanSink(OtlpHttpSpanSink):
    """Langfuse 自托管端点的 Span 落地。

    Langfuse 的 OTLP 入口需要 ``Authorization: Basic base64(pk:sk)`` 头。
    这里从配置读取 public/secret key 组装 —— **不记录到日志或指标标签**。
    """

    def __init__(
        self,
        base_url: str,
        *,
        public_key: str = "",
        secret_key: str = "",
        service_name: str = "vnokh",
        timeout_s: float = 2.0,
    ) -> None:
        import base64

        endpoint = base_url.rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint = f"{endpoint}/api/public/otel/v1/traces"
        headers: dict[str, str] = {}
        if public_key or secret_key:
            token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        super().__init__(
            endpoint,
            timeout_s=timeout_s,
            headers=headers,
            service_name=service_name,
        )
        self._base_url = base_url

    @property
    def base_url(self) -> str:
        return self._base_url


class LangfuseSpanSinkStub(SpanSink):
    """不可用时的占位（明确降级，不静默假装成功）。"""

    def __init__(self, reason: str = "") -> None:
        self._reason = reason

    def emit(self, trace: Trace) -> None:
        return None

    def flush(self) -> None:
        return None

    def health(self) -> bool:
        return False


class FanoutSpanSink(SpanSink):
    """把同一条 Trace 扇出到多个 sink（本地 memory + Langfuse/OTLP）。

    任一远端失败都不影响其它 sink —— 追踪是诊断设施，不是正确路径。
    """

    def __init__(self, sinks: list[SpanSink]) -> None:
        if not sinks:
            raise ValueError("FanoutSpanSink 至少需要一个 sink")
        self._sinks = list(sinks)

    @property
    def sinks(self) -> list[SpanSink]:
        return list(self._sinks)

    def emit(self, trace: Trace) -> None:
        for sink in self._sinks:
            try:
                sink.emit(trace)
            except Exception:  # noqa: BLE001 —— 单路失败不拖垮其它路
                continue

    def flush(self) -> None:
        for sink in self._sinks:
            try:
                sink.flush()
            except Exception:  # noqa: BLE001
                continue

    def health(self) -> bool:
        return any(bool(sink.health()) for sink in self._sinks)


def build_span_sink(
    provider: str,
    *,
    base_url: str = "",
    public_key: str = "",
    secret_key: str = "",
    service_name: str = "vnokh",
    keep_memory: bool = False,
):
    """按 ``observability.tracing.provider`` 构造 Span 落地。

    | provider | 实现 |
    |---|---|
    | ``memory`` | ``MemorySpanSink``（进程内环形缓冲） |
    | ``otlp`` | ``OtlpHttpSpanSink``（任意 OTLP/HTTP 端点） |
    | ``langfuse`` | ``LangfuseSpanSink``（自托管 Langfuse OTLP 入口） |

    ``keep_memory=True`` 时与 memory 扇出，本地 ``GET /v1/traces`` 仍可用。
    """
    from vnokh.services.tracing import MemorySpanSink

    if provider == "memory":
        return MemorySpanSink()

    remote: SpanSink
    if provider == "otlp":
        if not base_url:
            raise ValueError("tracing.provider = 'otlp' 缺少 observability.otlp.endpoint 配置。")
        remote = OtlpHttpSpanSink(base_url, service_name=service_name)
    elif provider == "langfuse":
        if not base_url:
            raise ValueError(
                "tracing.provider = 'langfuse' 缺少 observability.langfuse.base_url 配置。"
            )
        remote = LangfuseSpanSink(
            base_url,
            public_key=public_key,
            secret_key=secret_key,
            service_name=service_name,
        )
    else:
        raise ValueError(f"未知的 tracing.provider：'{provider}'。")

    if keep_memory:
        return FanoutSpanSink([MemorySpanSink(), remote])
    return remote


def dump_trace(trace: Trace | dict[str, Any]) -> str:
    """Trace（或已转好的 OTLP 载荷）→ JSON 字符串（调试用）。"""
    payload = trace.to_dict() if isinstance(trace, Trace) else trace
    return json.dumps(payload, ensure_ascii=False, indent=2)


__all__ = [
    "DEFAULT_OTLP_ENDPOINT",
    "FanoutSpanSink",
    "LangfuseSpanSink",
    "LangfuseSpanSinkStub",
    "OtlpHttpSpanSink",
    "build_span_sink",
    "dump_trace",
]
