"""结构化精确路（FR-6 / TA-70 / SEC-6）。

**设计铁律**：
- LLM **不生成** SQL；只走白名单模板 + 绑定参数；
- 命中是 **token 精确相等**（含 OCR 易错纠正），不是全文子串；
- 模板是逻辑查询描述，实际落在 ``ExactTokenIndex`` 上，
  避免引入 sqlglot 新依赖的同时仍满足「模板化 + 只读」语义。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from vnokh.domain.models import Chunk, RetrievalHit

#: 白名单模板名 → 逻辑查询（仅文档/审计用，不拼接执行）
ALLOWED_TEMPLATES: dict[str, str] = {
    "exact_token": (
        "SELECT chunk_uid FROM exact_token_index "
        "WHERE token = :token AND kind IN (:kinds) LIMIT :limit"
    ),
}

#: DTC 主码（P0xxx / C1234 / B0001 / U0100 等）
_DTC_RE = re.compile(r"\b[PCBU]\d{4}\b", re.IGNORECASE)
#: OCR 易错近 DTC（含 O/I/l/S/B 混入）
_NEAR_DTC_RE = re.compile(r"\b[PCBU][0-9OILSBio]{4}\b", re.IGNORECASE)
#: 件号形态：ABC-12345 / AB-1234-C / 12345-ABC
_PART_RE = re.compile(r"\b[A-Z]{1,4}[-/]?\d{3,8}(?:[-/][A-Z0-9]{1,6})?\b", re.IGNORECASE)
#: OCR 易错映射（仅用于码值纠正，不改原文）
_OCR_CONFUSABLES = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "I": "1",
        "l": "1",
        "S": "5",
        "B": "8",
    }
)


class SqlRecallError(ValueError):
    """模板或参数不合法（SEC-6）。"""


@dataclass(frozen=True, slots=True)
class ExactToken:
    """从查询或分片中抽出的精确 token。"""

    value: str
    kind: str  # "dtc" | "part"
    raw: str


def normalize_code(token: str) -> str:
    """规范化码值：大写 + 去空白。"""
    return re.sub(r"\s+", "", token).upper()


def ocr_variants(token: str) -> tuple[str, ...]:
    """OCR 易错纠正变体（自身 + 混淆字符替换）。"""
    base = normalize_code(token)
    alt = base.translate(_OCR_CONFUSABLES)
    out = {base}
    if alt != base:
        out.add(alt)
    return tuple(sorted(out))


def extract_exact_tokens(text: str) -> list[ExactToken]:
    """从文本抽取 DTC / 件号（确定性，无 LLM）。"""
    if not text:
        return []
    found: list[ExactToken] = []
    seen: set[str] = set()
    for match in _DTC_RE.finditer(text):
        raw = match.group(0)
        value = normalize_code(raw)
        if value in seen:
            continue
        seen.add(value)
        found.append(ExactToken(value=value, kind="dtc", raw=raw))
    for match in _NEAR_DTC_RE.finditer(text):
        raw = match.group(0)
        # 纠正后再判定是否成为合法 DTC
        for variant in ocr_variants(raw):
            if not _DTC_RE.fullmatch(variant):
                continue
            if variant in seen:
                continue
            seen.add(variant)
            found.append(ExactToken(value=variant, kind="dtc", raw=raw))
    for match in _PART_RE.finditer(text):
        raw = match.group(0)
        value = normalize_code(raw)
        # 已被 DTC 吃掉的跳过（P0123 同时像件号）
        if value in seen:
            continue
        # 过短纯字母不要（避免把 "ABS" 当件号）
        if not re.search(r"\d", value):
            continue
        seen.add(value)
        found.append(ExactToken(value=value, kind="part", raw=raw))
    return found


def validate_template(name: str, params: dict[str, Any]) -> None:
    """SEC-6：只允许白名单模板；参数必须是标量/短列表。"""
    if name not in ALLOWED_TEMPLATES:
        raise SqlRecallError(f"拒绝非白名单模板：{name}")
    if not isinstance(params, dict):
        raise SqlRecallError("模板参数必须是对象。")
    for key, value in params.items():
        if not re.fullmatch(r"[a-z_]{1,32}", key):
            raise SqlRecallError(f"非法参数名：{key}")
        if isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, str) and len(value) > 64:
                raise SqlRecallError(f"参数过长：{key}")
            if isinstance(value, str) and re.search(r"[;'\"\\]|--|/\*", value):
                raise SqlRecallError(f"参数含非法字符：{key}")
            continue
        if isinstance(value, (list, tuple)):
            if len(value) > 16:
                raise SqlRecallError(f"参数列表过长：{key}")
            for item in value:
                if not isinstance(item, str) or len(item) > 32:
                    raise SqlRecallError(f"参数列表元素非法：{key}")
                if re.search(r"[;'\"\\]|--|/\*", item):
                    raise SqlRecallError(f"参数列表含非法字符：{key}")
            continue
        raise SqlRecallError(f"参数类型非法：{key}")


class ExactTokenIndex:
    """分片码值倒排：token → chunk_uid 列表。

    入库时从 chunk 文本（及 metadata 中的 dtc/part_number）建索引；
    查询时只做 **精确键查找**。
    """

    def __init__(self) -> None:
        self._by_token: dict[str, dict[str, str]] = {}  # token → {chunk_uid → kind}

    def clear(self) -> None:
        self._by_token.clear()

    def index_chunk(self, chunk: Chunk) -> int:
        """索引一个分片，返回新写入的 token 数。"""
        added = 0
        tokens = extract_exact_tokens(chunk.text or "")
        meta = chunk.metadata or {}
        for key, kind in (("dtc", "dtc"), ("part_number", "part"), ("part", "part")):
            raw = meta.get(key)
            if isinstance(raw, str) and raw.strip():
                tokens.append(ExactToken(value=normalize_code(raw), kind=kind, raw=raw))
        for tok in tokens:
            for variant in ocr_variants(tok.value):
                bucket = self._by_token.setdefault(variant, {})
                if chunk.chunk_uid not in bucket:
                    bucket[chunk.chunk_uid] = tok.kind
                    added += 1
        return added

    def index_chunks(self, chunks: Iterable[Chunk]) -> int:
        return sum(self.index_chunk(c) for c in chunks)

    def lookup(
        self,
        token: str,
        *,
        kinds: Sequence[str] = ("dtc", "part"),
        limit: int = 50,
    ) -> list[tuple[str, str]]:
        """返回 ``(chunk_uid, kind)``，精确匹配。"""
        validate_template(
            "exact_token",
            {"token": normalize_code(token), "kinds": list(kinds), "limit": int(limit)},
        )
        key = normalize_code(token)
        kind_set = set(kinds)
        hits: list[tuple[str, str]] = []
        for variant in ocr_variants(key):
            for uid, kind in self._by_token.get(variant, {}).items():
                if kind in kind_set:
                    hits.append((uid, kind))
            if hits:
                break
        # 去重保序
        seen: set[str] = set()
        out: list[tuple[str, str]] = []
        for uid, kind in hits:
            if uid in seen:
                continue
            seen.add(uid)
            out.append((uid, kind))
            if len(out) >= limit:
                break
        return out


def build_sql_recall(
    *,
    index: ExactTokenIndex,
    get_chunk: Callable[[str], Chunk | None],
    limit: int = 50,
) -> Callable[[str], list[RetrievalHit]]:
    """装配 HybridRetriever 用的 ``sql_recall(query)`` 回调。"""

    def sql_recall(query: str) -> list[RetrievalHit]:
        out: list[RetrievalHit] = []
        seen: set[str] = set()
        for tok in extract_exact_tokens(query):
            for uid, kind in index.lookup(tok.value, kinds=(tok.kind,), limit=limit):
                if uid in seen:
                    continue
                chunk = get_chunk(uid)
                if chunk is None:
                    continue
                seen.add(uid)
                meta = dict(chunk.metadata)
                meta["exact_kind"] = kind
                meta["exact_token"] = tok.value
                out.append(
                    RetrievalHit(
                        chunk_uid=chunk.chunk_uid,
                        doc_id=chunk.doc_id,
                        version=chunk.version,
                        score=1.0,
                        source="sql",
                        text=chunk.text,
                        metadata=meta,
                    )
                )
        return out

    return sql_recall


__all__ = [
    "ALLOWED_TEMPLATES",
    "ExactToken",
    "ExactTokenIndex",
    "SqlRecallError",
    "build_sql_recall",
    "extract_exact_tokens",
    "normalize_code",
    "ocr_variants",
    "validate_template",
]
