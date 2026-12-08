"""FR-2 解析与切分 —— 6 种通用策略 S1–S6 + 车联网三专道。

**M0 遗留的设计约束（本模块即其实现）**：

1. **参数/码值不被切碎**（R-19 / FR-2 三专道）——
   - 表格专道：整表一片 + 表头重复 + 双索引（原文 + 摘要）。
   - DTC 专道：码值不参与分词；OCR 易错字符（``0/O, 1/I, 8/B, 5/S``）确定性纠正。
   - 步骤专道：按编号切分但保留序列完整性标记 ``step_seq``。
2. **``parse_confidence``** —— 低于 0.9 的表格/DTC/数值区强制人工复核。
3. 切分前后左右对照所需的数据（原文偏移）必须保留。

**切分策略 S1–S6**：

| 策略 | 依据 | 适用 |
|---|---|---|
| S1 | Markdown 标题层级 | 结构化手册 |
| S2 | 章节/条款编号 | 法规、TSB |
| S3 | 空行段落 | 通用正文 |
| S4 | 表格边界 | 扭矩表/工时表 |
| S5 | 步骤编号 | 维修工序 |
| S6 | 滑动窗口（定长） | 兜底 |

**专道优先级高于通用策略**：表格/DTC/步骤区先用专道切，剩余部分才走通用策略。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from vnokh.domain.models import Chunk

# ---------- 常量 ----------

#: 低置信度强制人工复核阈值（FR-2）
PARSE_REVIEW_THRESHOLD = 0.9

#: OCR 易错字符确定性纠正表（FR-2 DTC 专道）
#: key = 易错字符，value = 正确字符。码值上下文中生效。
OCR_CONFUSABLE_MAP: dict[str, str] = {
    "O": "0",
    "o": "0",
    "I": "1",
    "i": "1",
    "l": "1",
    "L": "1",
    "B": "8",
    "S": "5",
}

#: DTC 码模式：字母 + 4 位数字（含 OCR 易错字符）+ 可选子码（FR-2）
#: 数字位允许易错字符 —— 否则 ``PO300`` 在识别阶段就被漏掉，
#: 纠正根本无从谈起（纠正必须发生在切分之前）。
_DTC_RE = re.compile(r"\b([PBCU])([0-9OoIiLlSB]{4})([A-Z]?)\b")

#: 步骤编号模式：``1.`` / ``1)`` / ``步骤 1`` / ``Step 2``
_STEP_RE = re.compile(
    r"^\s*(?:步骤\s*|Step\s*)?(\d{1,3})\s*[.)、．]\s*",
    re.IGNORECASE,
)

#: Markdown 标题
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")

#: 章节编号：``第 3 章`` / ``3.2 标题``
_CHAPTER_RE = re.compile(r"^\s*(?:第\s*[一二三四五六七八九十百\d]+\s*[章節节]\s*|[0-9]+(?:\.[0-9]+)*\s+)\S")

#: 表格分隔行（含 ``|`` 且第二行是 ``---+---`` 形态）
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")


class ChunkStrategy(StrEnum):
    """切分策略（FR-2）。"""

    HEADING = "S1_heading"
    CHAPTER = "S2_chapter"
    PARAGRAPH = "S3_paragraph"
    TABLE = "S4_table"
    STEP = "S5_step"
    FIXED_WINDOW = "S6_fixed_window"

    @property
    def is_dedicated_lane(self) -> bool:
        """是否车联网三专道之一。"""
        return self in (ChunkStrategy.TABLE, ChunkStrategy.STEP)


class ParseQuality(StrEnum):
    """解析质量等级 —— 决定是否强制人工复核。"""

    OK = "ok"
    #: 置信度 < 0.9 → 强制人工复核
    NEEDS_REVIEW = "needs_review"


@dataclass
class ParsedBlock:
    """切分前的原始块（左右对照用）。"""

    text: str
    strategy: ChunkStrategy
    start: int
    end: int
    #: 块级置信度
    confidence: float = 1.0
    #: 附加元信息（表格表头 / 步骤序号 / DTC 码 …）
    meta: dict[str, object] = field(default_factory=dict)


@dataclass
class ParseResult:
    """一次解析的完整产出。"""

    chunks: list[Chunk] = field(default_factory=list)
    blocks: list[ParsedBlock] = field(default_factory=list)
    #: 需要人工复核的分片 uid
    needs_review: list[str] = field(default_factory=list)
    #: 警告信息
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.needs_review


def normalize_dtc_code(raw: str) -> str:
    """DTC 码确定性纠正（FR-2）。

    码值**不参与分词**，因此纠正必须在切分阶段完成 —— 否则 ``P0300``
    与 ``PO300`` 会在 BM25 里分裂成两个 token。
    """
    text = raw.strip().upper()
    m = _DTC_RE.match(text)
    if not m:
        # 不符合标准码型：逐字符做易错纠正（尽力而为）
        return "".join(OCR_CONFUSABLE_MAP.get(ch, ch) for ch in text)
    letter, digits, sub = m.groups()
    # 只纠正 4 位数字位；子码位是 A–Z 字母（B/S 是合法子码，不可纠正）
    digit_part = "".join(OCR_CONFUSABLE_MAP.get(ch, ch) for ch in digits)
    # 首位字母不可纠正（P0/U0 语义不同）
    return f"{letter}{digit_part}{sub}"


def _detect_blocks(text: str) -> list[ParsedBlock]:
    """把原文切成候选块（专道优先）。"""
    lines = text.splitlines(keepends=True)
    blocks: list[ParsedBlock] = []

    # --- 先找表格区（表格专道：整表一片 + 表头重复） ---
    table_spans = _find_table_spans(lines)
    # --- 再找步骤区（步骤专道） ---
    step_spans = _find_step_spans(lines)

    covered = [(s, e) for s, e, _ in table_spans] + [(s, e) for s, e, _ in step_spans]
    covered_sorted = sorted(covered)

    # 表格块
    for start, end, header in table_spans:
        body = "".join(lines[start:end])
        blocks.append(
            ParsedBlock(
                text=body,
                strategy=ChunkStrategy.TABLE,
                start=start,
                end=end,
                confidence=0.85,
                meta={
                    "table_header": header,
                    "table_lines": end - start,
                    # 双索引：原文 + 结构化摘要（FR-4）
                    "table_summary": _table_summary(lines[start:end]),
                },
            )
        )

    # 步骤块
    for start, end, seq in step_spans:
        body = "".join(lines[start:end])
        blocks.append(
            ParsedBlock(
                text=body,
                strategy=ChunkStrategy.STEP,
                start=start,
                end=end,
                confidence=0.95,
                meta={"step_seq": seq, "step_count": end - start},
            )
        )

    # --- 剩余部分走通用策略 S1–S3 / S6 ---
    remaining = _complement(len(lines), covered_sorted)
    for start, end in remaining:
        body = "".join(lines[start:end])
        if not body.strip():
            continue
        strategy, confidence = _classify_generic(lines[start:end])
        blocks.append(
            ParsedBlock(
                text=body,
                strategy=strategy,
                start=start,
                end=end,
                confidence=confidence,
            )
        )

    blocks.sort(key=lambda b: b.start)
    return blocks


#: 表格标题行模式：``表 1-1 名称`` / ``Table 2-3 Name``
_TABLE_CAPTION_RE = re.compile(r"^\s*(?:表|Table)\s*[0-9]+(?:[-.][0-9]+)*\s*\S*")


def _find_table_spans(lines: list[str]) -> list[tuple[int, int, str]]:
    """找出表格区（连续含 ``|`` 的行 + 分隔行）。

    **表格标题行并入表格块** —— ``表 1-1 高压配电盒紧固扭矩`` 携带了表号与表名，
    是表格语义的一部分（双索引的"结构化卡"侧需要它），单独成块会割裂上下文。
    """
    spans: list[tuple[int, int, str]] = []
    i = 0
    n = len(lines)
    while i < n:
        if "|" in lines[i] and lines[i].strip():
            start = i
            # 表头行 = 表格首行
            header = lines[start].strip().strip("|").strip()
            j = start + 1
            # 跳过可选分隔行
            if j < n and _TABLE_SEP_RE.match(lines[j]) and "|" in lines[j]:
                j += 1
            while j < n and "|" in lines[j] and lines[j].strip():
                j += 1
            if j > start + 1:
                # 标题行并入（不跨越空行）
                if start > 0 and lines[start - 1].strip() and _TABLE_CAPTION_RE.match(
                    lines[start - 1]
                ):
                    start -= 1
                    header = f"{lines[start].strip()} | {header}"
                spans.append((start, j, header))
                i = j
                continue
        i += 1
    return spans


def _find_step_spans(lines: list[str]) -> list[tuple[int, int, int]]:
    """找出步骤区（连续的编号行及其续行）。"""
    spans: list[tuple[int, int, int]] = []
    i = 0
    n = len(lines)
    while i < n:
        m = _STEP_RE.match(lines[i])
        if m and lines[i].strip():
            start = i
            seq = int(m.group(1))
            j = i + 1
            # 续行：非空且不是新的编号行 → 归入本步骤
            while j < n and lines[j].strip() and not _STEP_RE.match(lines[j]):
                j += 1
            spans.append((start, j, seq))
            i = j
            continue
        i += 1
    return spans


def _complement(total: int, covered: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """求未被专道覆盖的行区间。"""
    result: list[tuple[int, int]] = []
    cursor = 0
    for start, end in covered:
        if start > cursor:
            result.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < total:
        result.append((cursor, total))
    return result


def _classify_generic(lines: list[str]) -> tuple[ChunkStrategy, float]:
    """通用块分类（优先级 S1 → S2 → S3 → S6）。"""
    for line in lines:
        if _MD_HEADING_RE.match(line):
            return ChunkStrategy.HEADING, 0.95
    for line in lines:
        if _CHAPTER_RE.match(line):
            return ChunkStrategy.CHAPTER, 0.95
    # 段落块：空行分隔
    return ChunkStrategy.PARAGRAPH, 1.0


def _table_summary(table_lines: list[str]) -> str:
    """表格结构化摘要（FR-4 双索引的"结构化卡"侧）。

    只取表头与首行数据 —— 摘要用于导航，数值仍以原文为准（AUTO-2）。
    """
    if len(table_lines) < 2:
        return ""
    header = table_lines[0].strip().strip("|").strip()
    first_row = table_lines[2].strip().strip("|").strip() if len(table_lines) > 2 else ""
    return f"{header} | {first_row}".strip(" |")


class DocumentParser:
    """文档解析器（FR-2 / FR-3 状态机的 ``parsing`` 环节）。

    **不依赖任何外部解析库** —— 输入是纯文本（由 MinerU 等前端产出），
    切分逻辑纯本地、可测、确定。
    """

    def __init__(
        self,
        *,
        review_threshold: float = PARSE_REVIEW_THRESHOLD,
        max_chunk_chars: int = 1200,
    ) -> None:
        self._review_threshold = review_threshold
        self._max_chunk_chars = max_chunk_chars

    def parse(
        self,
        text: str,
        *,
        doc_id: str,
        version: int = 1,
        strategy_prefix: str = "",
    ) -> ParseResult:
        """切分文档。

        - 专道（表格/步骤）整块保留，不切碎。
        - 通用块超长 → S6 定长窗口兜底。
        - 表格块置信度 0.85 → **强制人工复核**（FR-2：表格/数值区）。
        """
        result = ParseResult()
        blocks = _detect_blocks(text)
        result.blocks = blocks

        ordinal = 0
        for block in blocks:
            pieces = self._split_long(block)
            for piece, seq in pieces:
                ordinal += 1
                chunk_uid = f"{doc_id}-v{version}-{ordinal:04d}"
                chunk = Chunk(
                    chunk_uid=chunk_uid,
                    doc_id=doc_id,
                    version=version,
                    strategy=f"{strategy_prefix}{block.strategy.value}",
                    text=piece,
                    ordinal=ordinal,
                    step_seq=block.meta.get("step_seq") if seq is None else seq,
                    parse_confidence=block.confidence,
                )
                result.chunks.append(chunk)

                # 块级附加信息挂到 chunk 上游（双索引 / 步骤序列）
                if block.strategy is ChunkStrategy.TABLE:
                    header = str(block.meta.get("table_header") or "")
                    # 表头已在 piece 首行（表格块含表头行）→ 不重复前置
                    if header and not piece.startswith(header.split(" | ")[0]):
                        chunk.text = f"{header}\n{piece}"

                if block.confidence < self._review_threshold:
                    result.needs_review.append(chunk_uid)
                    result.warnings.append(
                        f"{chunk_uid}: parse_confidence={block.confidence:.2f} "
                        f"< {self._review_threshold}，强制人工复核"
                    )

        return result

    def _split_long(self, block: ParsedBlock) -> list[tuple[str, int | None]]:
        """超长通用块 → 定长窗口（S6）；专道**不切**。"""
        if block.strategy.is_dedicated_lane:
            return [(block.text, None)]
        if len(block.text) <= self._max_chunk_chars:
            return [(block.text, None)]
        pieces: list[tuple[str, int | None]] = []
        text = block.text
        while len(text) > self._max_chunk_chars:
            cut = text.rfind("\n", 0, self._max_chunk_chars)
            if cut <= 0:
                cut = self._max_chunk_chars
            pieces.append((text[:cut], None))
            text = text[cut:].lstrip("\n")
        if text.strip():
            pieces.append((text, None))
        return pieces

    # ---------- DTC 专道 ----------
    def extract_dtc_chunks(
        self,
        text: str,
        *,
        doc_id: str,
        version: int = 1,
    ) -> list[Chunk]:
        """DTC 专道切分（FR-2）。

        码表主键 ``(brand+model_year+code+sub_code)`` —— 本函数按
        ``doc_id + code`` 定位，``brand`` / ``model_year`` 由调用方注入
        （见 :meth:`parse_dtc_table`）。
        """
        chunks: list[Chunk] = []
        for ordinal, (code, line) in enumerate(_iter_dtc_lines(text), start=1):
            normalized = normalize_dtc_code(code)
            chunks.append(
                Chunk(
                    chunk_uid=f"{doc_id}-v{version}-dtc-{normalized}",
                    doc_id=doc_id,
                    version=version,
                    strategy="dtc_lane",
                    text=f"{normalized} {line.strip()}",
                    ordinal=ordinal,
                    parse_confidence=0.95,
                )
            )
        return chunks

    def parse_dtc_table(
        self,
        text: str,
        *,
        doc_id: str,
        version: int = 1,
        brand: str,
        model_year: int,
    ) -> list[Chunk]:
        """DTC 码表切分 —— 码值确定性质检 + OCR 纠正。

        主键 ``(brand+model_year+code+sub_code)`` 体现在 ``chunk_uid`` 中。
        """
        chunks: list[Chunk] = []
        for ordinal, (code, line) in enumerate(_iter_dtc_lines(text), start=1):
            normalized = normalize_dtc_code(code)
            chunks.append(
                Chunk(
                    chunk_uid=f"{doc_id}-v{version}-dtc-{brand}-{model_year}-{normalized}",
                    doc_id=doc_id,
                    version=version,
                    strategy="dtc_lane",
                    text=f"{normalized} {line.strip()}",
                    ordinal=ordinal,
                    parse_confidence=0.95,
                )
            )
        return chunks


def _iter_dtc_lines(text: str):
    """产出 ``(原始码值, 整行)``。"""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _DTC_RE.search(stripped.upper())
        if m:
            yield m.group(0), line


__all__ = [
    "OCR_CONFUSABLE_MAP",
    "PARSE_REVIEW_THRESHOLD",
    "ChunkStrategy",
    "DocumentParser",
    "ParseQuality",
    "ParseResult",
    "ParsedBlock",
    "normalize_dtc_code",
]
