"""文档前端 —— PDF 文本层抽取（FR-2 解析器前端）。

**为什么自己写而不是引 pypdf**：PDF 文本抽取看着简单，实际上要处理
压缩流、字体编码、跨行拼接。`pypdf` 能做得更好，但它是一个**新依赖**
—— 而本仓的 local 形态刻意保持零新增依赖（`pyproject.toml` 里
只有 fastapi/pydantic/networkx/numpy 这些基础件）。

但这里有个更重要的理由：**纯文本 PDF 的抽取结果必须是可验证的**。
自研实现能直接用最小 PDF 夹具做断言；引第三方库则只能靠"跑得通"验收。

**能力边界（诚实说明）**：本实现只抽 **PDF 文本层**，
即"电子版 PDF"。**扫描件（纯图片）抽不出文本** —— 那需要 OCR。
扫描件会被明确识别并**报错**，而不是静默返回空文本
（静默返回空文本 = 把一份没解析成功的文档当成合法文档入库）。

**安全**（SEC-6 / SEC-9）：
- 只做**只读**解析，不执行任何嵌入的 JavaScript / 宏；
- 不跟随 PDF 里的外部链接去取资源（避免 SSRF）；
- ZIP 解压有**解压炸弹上限**（`max_inflate_bytes`）。
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass

from vnokh.ports.protocols import DocumentExtractor

#: FlateDecode 后的最大解压字节数（解压炸弹上限）
DEFAULT_MAX_INFLATE_BYTES = 64 * 1024 * 1024  # 64 MiB

#: PDF 文本操作符：``(...) Tj`` / ``[(...) ...] TJ`` / ``'`` / ``"``
_TEXT_OP_RE = re.compile(rb"(\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>)\s*(Tj|TJ|'|\")")

#: PDF 字符串转义
_ESCAPES = {
    b"n": b"\n",
    b"r": b"\r",
    b"t": b"\t",
    b"b": b"\b",
    b"f": b"\f",
    b"(": b"(",
    b")": b")",
    b"\\": b"\\",
}


class DocumentExtractionError(RuntimeError):
    """文档抽取失败。"""


@dataclass(frozen=True, slots=True)
class ExtractedDocument:
    """抽取结果。"""

    text: str
    #: 页数（无法确定时为 0）
    page_count: int = 0
    #: 是否为扫描件（无文本层）
    is_scanned: bool = False
    #: 警告（如"疑似扫描件"）
    warnings: tuple[str, ...] = ()


class PdfTextExtractor(DocumentExtractor):
    """PDF 文本层抽取器（纯标准库）。

    **只支持文本层**。扫描件（纯图片 PDF）会抛
    :class:`DocumentExtractionError` —— 明确的失败优于静默的空文本。
    """

    def __init__(self, *, max_inflate_bytes: int = DEFAULT_MAX_INFLATE_BYTES) -> None:
        self._max_inflate_bytes = max_inflate_bytes

    # ---------- 端口实现 ----------
    def extract(self, data: bytes, *, filename: str = "") -> str:
        return self.extract_document(data, filename=filename).text

    def supported_extensions(self) -> tuple[str, ...]:
        return (".pdf",)

    # ---------- 详细抽取 ----------
    def extract_document(self, data: bytes, *, filename: str = "") -> ExtractedDocument:
        """抽取 PDF 文本层。"""
        if not data:
            raise DocumentExtractionError("PDF 内容为空。")
        if not data.lstrip()[:5].startswith(b"%PDF-"):
            raise DocumentExtractionError(
                f"不是合法的 PDF 文件（缺少 %PDF- 头）{'：' + filename if filename else ''}。"
            )

        streams = self._iter_content_streams(data)
        if not streams:
            raise DocumentExtractionError(
                "PDF 中未找到内容流；该文件可能是扫描件（无文本层），"
                "需要先经 OCR 处理。"
            )

        texts: list[str] = []
        for raw in streams:
            decoded = self._decode_stream(raw)
            if decoded is None:
                continue
            texts.append(self._text_from_content(decoded))

        text = "\n".join(t for t in texts if t.strip()).strip()
        # 页数：`/Type /Page` 会同时匹配 `/Type /Pages`（父节点），故排除后者
        page_count = max(
            0,
            data.count(b"/Type /Page ") + data.count(b"/Type /Page/") + data.count(b"/Type/Page "),
        )

        if not text:
            raise DocumentExtractionError(
                "PDF 文本层为空 —— 该文件很可能是扫描件（无文本层），"
                "需要先经 OCR 处理。"
            )
        return ExtractedDocument(text=text, page_count=page_count, is_scanned=False)

    # ---------- 流处理 ----------
    def _iter_content_streams(self, data: bytes) -> list[bytes]:
        """取出所有 ``stream ... endstream`` 之间的原始字节。"""
        out: list[bytes] = []
        marker = b"stream"
        pos = 0
        while True:
            idx = data.find(marker, pos)
            if idx < 0:
                break
            start = idx + len(marker)
            # 跳过 stream 后的 EOL
            if data[start : start + 2] == b"\r\n":
                start += 2
            elif data[start : start + 1] in (b"\n", b"\r"):
                start += 1
            end = data.find(b"endstream", start)
            if end < 0:
                break
            out.append(data[start:end])
            pos = end + len(b"endstream")
        return out

    def _decode_stream(self, raw: bytes) -> bytes | None:
        """解压流内容；非 Flate 或解压失败时返回 None（跳过）。"""
        # 未经压缩的流直接用（罕见但存在）
        stripped = raw.strip(b"\r\n")
        if not stripped.startswith(b"\x78") and b"FlateDecode" not in raw[:0]:
            # 尝试直接当纯文本处理
            if b"Tj" in raw or b"TJ" in raw:
                return raw
        try:
            out = zlib.decompressobj().decompress(raw, self._max_inflate_bytes)
        except zlib.error:
            return None
        if not out:
            return None
        # 解压炸弹检测：实际解压量超过上限 → 拒绝
        if len(out) >= self._max_inflate_bytes:
            raise DocumentExtractionError(
                f"PDF 内容流解压后超过上限（{self._max_inflate_bytes} 字节），"
                "疑似解压炸弹，已拒绝解析。"
            )
        return out

    # ---------- 文本操作符解析 ----------
    def _text_from_content(self, content: bytes) -> str:
        """从内容流里抽文本（``Tj`` / ``TJ`` 操作符）。"""
        parts: list[str] = []
        for match in _TEXT_OP_RE.finditer(content):
            literal = match.group(1)
            op = match.group(2)
            if literal.startswith(b"("):
                text = self._decode_literal(literal[1:-1])
            else:
                text = self._decode_hex(literal[1:-1])
            if not text:
                continue
            # TJ 数组里的数值调整符：k < -100 表示词间距（空格）
            if op == b"TJ":
                parts.append(text)
            else:
                parts.append(text)
        return "".join(parts)

    @staticmethod
    def _decode_literal(raw: bytes) -> str:
        """解析 PDF 字面量字符串（含转义）。"""
        out = bytearray()
        i = 0
        while i < len(raw):
            ch = raw[i : i + 1]
            if ch == b"\\" and i + 1 < len(raw):
                nxt = raw[i + 1 : i + 2]
                if nxt in _ESCAPES:
                    out += _ESCAPES[nxt]
                    i += 2
                    continue
                # 八进制转义 \ddd
                if nxt.isdigit():
                    octal = raw[i + 1 : i + 4]
                    digits = b""
                    for d in octal:
                        if d.isdigit() and len(digits) < 3:
                            digits += d
                        else:
                            break
                    if digits:
                        out.append(int(digits, 8) & 0xFF)
                        i += 1 + len(digits)
                        continue
                # 续行（反斜杠 + 换行）
                if nxt in (b"\n", b"\r"):
                    i += 2
                    continue
                out += nxt
                i += 2
                continue
            out += ch
            i += 1
        return out.decode("latin-1", errors="replace")

    @staticmethod
    def _decode_hex(raw: bytes) -> str:
        """解析 PDF 十六进制字符串。"""
        hexed = re.sub(rb"[^0-9A-Fa-f]", b"", raw)
        if len(hexed) % 2:
            hexed += b"0"
        try:
            return bytes.fromhex(hexed.decode("ascii")).decode("latin-1", errors="replace")
        except ValueError:
            return ""


class PlainTextExtractor(DocumentExtractor):
    """纯文本 / Markdown 直通抽取器。

    存在的意义：让"文档前端"这一层对调用方是**统一的** ——
    上传 ``.md`` / ``.txt`` 与上传 ``.pdf`` 走同一条流水线，
    而不是在上层写一堆 ``if suffix == ".pdf"``。
    """

    def extract(self, data: bytes, *, filename: str = "") -> str:
        if not data:
            raise DocumentExtractionError("文档内容为空。")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            # 退而求其次：GB18030（中文文档常见）
            try:
                return data.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise DocumentExtractionError(
                    f"无法解码文档（既非 UTF-8 也非 GB18030）：{exc}"
                ) from exc

    def supported_extensions(self) -> tuple[str, ...]:
        return (".txt", ".md", ".markdown", ".csv", ".json", ".yaml", ".yml", ".xml", ".html")


#: OOXML 解压炸弹上限（单条目）
_OOXML_MAX_MEMBER_BYTES = 32 * 1024 * 1024
#: OOXML 允许的最大成员数
_OOXML_MAX_MEMBERS = 512

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _safe_zip_read(data: bytes, member: str, *, max_bytes: int = _OOXML_MAX_MEMBER_BYTES) -> bytes:
    """只读解压指定成员；拒绝路径穿越与解压炸弹。"""
    import io
    import zipfile

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise DocumentExtractionError(f"不是合法的 OOXML/ZIP 包：{exc}") from exc

    if len(zf.namelist()) > _OOXML_MAX_MEMBERS:
        raise DocumentExtractionError(
            f"压缩包成员数超过上限（{_OOXML_MAX_MEMBERS}），已拒绝解析。"
        )
    # 规范化：禁止绝对路径与 ``..``
    norm = member.replace("\\", "/")
    if norm.startswith("/") or ".." in norm.split("/"):
        raise DocumentExtractionError(f"非法压缩包路径：{member}")
    try:
        info = zf.getinfo(member)
    except KeyError as exc:
        raise DocumentExtractionError(f"压缩包缺少必要成员：{member}") from exc
    if info.file_size > max_bytes:
        raise DocumentExtractionError(
            f"压缩包成员 {member} 解压后超过上限（{max_bytes} 字节），已拒绝。"
        )
    raw = zf.read(member)
    if len(raw) > max_bytes:
        raise DocumentExtractionError(
            f"压缩包成员 {member} 解压后超过上限（{max_bytes} 字节），已拒绝。"
        )
    return raw


class DocxTextExtractor(DocumentExtractor):
    """Word ``.docx`` 文本抽取（标准库 zip+xml，零新增依赖）。

    **不执行宏 / VBA / OLE** —— 只读 ``word/document.xml`` 的段落文本。
    旧版 ``.doc``（OLE 复合文档）不支持，需先转 docx。
    """

    def extract(self, data: bytes, *, filename: str = "") -> str:
        return self.extract_document(data, filename=filename).text

    def supported_extensions(self) -> tuple[str, ...]:
        return (".docx",)

    def extract_document(self, data: bytes, *, filename: str = "") -> ExtractedDocument:
        if not data:
            raise DocumentExtractionError("Word 文档内容为空。")
        if data[:2] != b"PK":
            raise DocumentExtractionError(
                f"不是合法的 .docx（缺少 ZIP 头）{'：' + filename if filename else ''}。"
                "旧版 .doc 请先转换为 .docx。"
            )
        from xml.etree import ElementTree as ET

        xml = _safe_zip_read(data, "word/document.xml")
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise DocumentExtractionError(f"docx XML 解析失败：{exc}") from exc

        paragraphs: list[str] = []
        for para in root.iter(f"{{{_W_NS}}}p"):
            runs: list[str] = []
            for node in para.iter(f"{{{_W_NS}}}t"):
                if node.text:
                    runs.append(node.text)
            if runs:
                paragraphs.append("".join(runs))
        text = "\n".join(paragraphs).strip()
        if not text:
            raise DocumentExtractionError("Word 文档未抽出文本（可能是纯图片页）。")
        return ExtractedDocument(text=text, page_count=0, is_scanned=False)


class XlsxTextExtractor(DocumentExtractor):
    """Excel ``.xlsx`` 文本抽取（标准库 zip+xml）。

    读 sharedStrings + 各 sheet 单元格；**不执行公式**（只取缓存值 / 字面量）。
    旧版 ``.xls`` 不支持。
    """

    def extract(self, data: bytes, *, filename: str = "") -> str:
        return self.extract_document(data, filename=filename).text

    def supported_extensions(self) -> tuple[str, ...]:
        return (".xlsx",)

    def extract_document(self, data: bytes, *, filename: str = "") -> ExtractedDocument:
        if not data:
            raise DocumentExtractionError("Excel 文档内容为空。")
        if data[:2] != b"PK":
            raise DocumentExtractionError(
                f"不是合法的 .xlsx（缺少 ZIP 头）{'：' + filename if filename else ''}。"
                "旧版 .xls 请先转换为 .xlsx。"
            )
        import io
        import zipfile
        from xml.etree import ElementTree as ET

        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise DocumentExtractionError(f"不是合法的 .xlsx：{exc}") from exc
        if len(zf.namelist()) > _OOXML_MAX_MEMBERS:
            raise DocumentExtractionError(
                f"压缩包成员数超过上限（{_OOXML_MAX_MEMBERS}），已拒绝解析。"
            )

        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_xml = _safe_zip_read(data, "xl/sharedStrings.xml")
            try:
                ss_root = ET.fromstring(ss_xml)
            except ET.ParseError as exc:
                raise DocumentExtractionError(f"xlsx sharedStrings 解析失败：{exc}") from exc
            for si in ss_root.iter(f"{{{_A_NS}}}si"):
                parts = [t.text or "" for t in si.iter(f"{{{_A_NS}}}t")]
                shared.append("".join(parts))

        sheet_names = [
            name
            for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        ]
        sheet_names.sort()
        rows_out: list[str] = []
        for sheet in sheet_names:
            raw = _safe_zip_read(data, sheet)
            try:
                root = ET.fromstring(raw)
            except ET.ParseError as exc:
                raise DocumentExtractionError(f"xlsx sheet 解析失败（{sheet}）：{exc}") from exc
            for row in root.iter(f"{{{_A_NS}}}row"):
                cells: list[str] = []
                for cell in row.iter(f"{{{_A_NS}}}c"):
                    cells.append(self._cell_text(cell, shared))
                line = "\t".join(c for c in cells if c is not None)
                if line.strip():
                    rows_out.append(line)
        text = "\n".join(rows_out).strip()
        if not text:
            raise DocumentExtractionError("Excel 文档未抽出文本（工作表为空）。")
        return ExtractedDocument(text=text, page_count=len(sheet_names), is_scanned=False)

    @staticmethod
    def _cell_text(cell, shared: list[str]) -> str:
        cell_type = cell.attrib.get("t", "")
        value_node = cell.find(f"{{{_A_NS}}}v")
        if value_node is None or value_node.text is None:
            # inlineStr
            is_node = cell.find(f"{{{_A_NS}}}is")
            if is_node is not None:
                return "".join(t.text or "" for t in is_node.iter(f"{{{_A_NS}}}t"))
            return ""
        raw = value_node.text
        if cell_type == "s":
            try:
                idx = int(raw)
            except ValueError:
                return raw
            if 0 <= idx < len(shared):
                return shared[idx]
            return raw
        return raw


class ImageDocumentExtractor(DocumentExtractor):
    """图片占位抽取器 —— **仓内无 OCR 引擎**，明确失败并指向 ``/v1/ocr/ingest``。

    识别常见图片魔数，避免被 PlainText 当成乱码静默入库。
    """

    _MAGIC: tuple[tuple[bytes, str], ...] = (
        (b"\xff\xd8\xff", "JPEG"),
        (b"\x89PNG\r\n\x1a\n", "PNG"),
        (b"GIF87a", "GIF"),
        (b"GIF89a", "GIF"),
        (b"RIFF", "WEBP"),  # 需再验 WEBP；下方二次检查
        (b"BM", "BMP"),
    )

    def extract(self, data: bytes, *, filename: str = "") -> str:
        return self.extract_document(data, filename=filename).text

    def supported_extensions(self) -> tuple[str, ...]:
        return (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff")

    def extract_document(self, data: bytes, *, filename: str = "") -> ExtractedDocument:
        if not data:
            raise DocumentExtractionError("图片内容为空。")
        kind = self._detect(data)
        label = kind or (filename or "image")
        raise DocumentExtractionError(
            f"检测到图片文件（{label}），本服务不内置 OCR 引擎。"
            "请先用外部 OCR（如 PaddleOCR/MinerU）抽出文本后调用 "
            "POST /v1/ocr/ingest，或上传已含文本层的 PDF/Word/Excel。"
        )

    def _detect(self, data: bytes) -> str | None:
        for magic, name in self._MAGIC:
            if data.startswith(magic):
                if name == "WEBP" and data[8:12] != b"WEBP":
                    continue
                return name
        # TIFF
        if data[:4] in (b"II*\x00", b"MM\x00*"):
            return "TIFF"
        return None


class CompositeExtractor(DocumentExtractor):
    """按扩展名分发到各抽取器。"""

    def __init__(self, extractors: list[DocumentExtractor] | None = None) -> None:
        self._extractors = extractors or [
            PdfTextExtractor(),
            DocxTextExtractor(),
            XlsxTextExtractor(),
            ImageDocumentExtractor(),
            PlainTextExtractor(),
        ]

    def extract(self, data: bytes, *, filename: str = "") -> str:
        suffix = _suffix_of(filename)
        for extractor in self._extractors:
            if suffix in extractor.supported_extensions():
                return extractor.extract(data, filename=filename)
        # 无扩展名：按魔数识别图片 / OOXML，再回退纯文本
        if data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")):
            return ImageDocumentExtractor().extract(data, filename=filename or "image.bin")
        if data[:4] in (b"II*\x00", b"MM\x00*"):
            return ImageDocumentExtractor().extract(data, filename=filename or "image.tif")
        if data[:2] == b"PK":
            # 试 docx → xlsx
            try:
                return DocxTextExtractor().extract(data, filename=filename or "a.docx")
            except DocumentExtractionError:
                try:
                    return XlsxTextExtractor().extract(data, filename=filename or "a.xlsx")
                except DocumentExtractionError:
                    pass
        return PlainTextExtractor().extract(data, filename=filename)

    def supported_extensions(self) -> tuple[str, ...]:
        out: list[str] = []
        for extractor in self._extractors:
            out.extend(extractor.supported_extensions())
        return tuple(sorted(set(out)))


def _suffix_of(filename: str) -> str:
    if not filename or "." not in filename:
        return ""
    return "." + filename.rsplit(".", 1)[-1].lower()


__all__ = [
    "CompositeExtractor",
    "DocxTextExtractor",
    "DocumentExtractionError",
    "ExtractedDocument",
    "ImageDocumentExtractor",
    "PdfTextExtractor",
    "PlainTextExtractor",
    "XlsxTextExtractor",
]
