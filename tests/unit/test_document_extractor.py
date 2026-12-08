"""FR-2 文档前端（PDF / 纯文本抽取）单元测试。

**PDF 夹具是真实构造的最小 PDF**（含 FlateDecode 压缩流），
不是"假装能跑"的桩 —— 这样断言才有意义。

覆盖三类关键行为：

1. **抽取正确性** —— 文本层内容能正确抽出（含转义与十六进制字符串）。
2. **失败要显式** —— 扫描件 / 非法文件必须抛错，**不得返回空串**
   （空串会被当成"文档没有内容"静默入库）。
3. **安全边界** —— 解压炸弹有上限；不执行任何嵌入脚本。
"""

from __future__ import annotations

import zlib

import pytest

from vnokh.adapters.document_extractor import (
    CompositeExtractor,
    DocumentExtractionError,
    PdfTextExtractor,
    PlainTextExtractor,
)
from vnokh.ports.protocols import DocumentExtractor


# ---------- 最小 PDF 构造 ----------
def _make_pdf(text: str, *, compress: bool = True) -> bytes:
    """构造一个最小但合法的 PDF（含文本层）。

    结构：header → 对象(1: Catalog, 2: Pages, 3: Page, 4: Contents) → xref → trailer
    """
    # 内容流：BT / (文本) Tj / ET
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    if compress:
        body = zlib.compress(content)
        extra = "/Filter /FlateDecode "
    else:
        body = content
        extra = ""

    objects: list[bytes] = []
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objects.append(
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
    )
    objects.append(
        b"<< " + extra.encode("latin-1") + b"/Length " + str(len(body)).encode() + b" >>\nstream\n"
        + body
        + b"\nendstream"
    )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"

    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)


# ============================ 纯文本抽取 ============================
def test_plain_text_extractor_reads_utf8() -> None:
    extractor = PlainTextExtractor()
    assert extractor.extract("制动系统异响".encode(), filename="a.txt") == "制动系统异响"


def test_plain_text_extractor_falls_back_to_gb18030() -> None:
    """中文文档常见 GB18030 —— 解不了就该报错，而不是乱码入库。"""
    extractor = PlainTextExtractor()
    assert extractor.extract("制动".encode("gb18030"), filename="a.txt") == "制动"


def test_plain_text_extractor_raises_on_undecodable() -> None:
    extractor = PlainTextExtractor()
    with pytest.raises(DocumentExtractionError):
        extractor.extract(b"\xff\xfe\x00\x00\x80", filename="a.bin")


def test_plain_text_extractor_raises_on_empty() -> None:
    with pytest.raises(DocumentExtractionError):
        PlainTextExtractor().extract(b"", filename="a.txt")


# ============================ PDF 抽取 ============================
def test_pdf_extractor_reads_text_layer() -> None:
    pdf = _make_pdf("Brake system noise")
    result = PdfTextExtractor().extract_document(pdf, filename="a.pdf")
    assert "Brake system noise" in result.text
    assert not result.is_scanned


def test_pdf_extractor_handles_uncompressed_stream() -> None:
    pdf = _make_pdf("Plain stream text", compress=False)
    assert "Plain stream text" in PdfTextExtractor().extract(pdf, filename="a.pdf")


def test_pdf_extractor_handles_escaped_parentheses() -> None:
    """PDF 字面量里的 ``\\(`` / ``\\)`` 必须还原成括号。

    注意 PDF 里的字面量字符串**必须**把括号转义 —— 未转义的 ``(``
    会提前结束字符串（真实 PDF 也因此是无效的）。
    """
    pdf = _make_pdf(r"Value \(100\) and \\ backslash")
    text = PdfTextExtractor().extract(pdf, filename="a.pdf")
    assert "(100)" in text
    assert "\\" in text


def test_pdf_extractor_handles_hex_strings() -> None:
    """十六进制字符串 ``<48656C6C6F>`` → "Hello"。"""
    content = b"BT /F1 12 Tf 72 720 Td <48656C6C6F> Tj ET"
    body = zlib.compress(content)
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n"
        b"4 0 obj\n<< /Filter /FlateDecode /Length " + str(len(body)).encode() + b" >>\nstream\n"
        + body
        + b"\nendstream\nendobj\n"
        b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    )
    assert "Hello" in PdfTextExtractor().extract(pdf, filename="a.pdf")


def test_pdf_extractor_rejects_non_pdf() -> None:
    with pytest.raises(DocumentExtractionError, match="PDF"):
        PdfTextExtractor().extract(b"this is not a pdf", filename="a.txt")


def test_pdf_extractor_rejects_empty() -> None:
    with pytest.raises(DocumentExtractionError):
        PdfTextExtractor().extract(b"", filename="a.pdf")


def test_pdf_extractor_rejects_scanned_pdf_explicitly() -> None:
    """扫描件（无文本层）必须**明确报错**。

    静默返回空文本 = 把一份没解析成功的文档当成合法文档入库，
    而且这个错误会一直躲在知识库里，直到某天有人发现"这份规程查不到"。
    """
    scanned = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"
    with pytest.raises(DocumentExtractionError, match="扫描件"):
        PdfTextExtractor().extract(scanned, filename="scan.pdf")


def test_pdf_extractor_enforces_inflate_limit() -> None:
    """解压炸弹：解压量超上限直接拒绝，不继续解。"""
    big = zlib.compress(b"BT " + b"A" * (2 * 1024 * 1024) + b" Tj ET")
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Filter /FlateDecode /Length " + str(len(big)).encode() + b" >>\nstream\n"
        + big
        + b"\nendstream\nendobj\ntrailer\n<< >>\n%%EOF\n"
    )
    extractor = PdfTextExtractor(max_inflate_bytes=64 * 1024)
    with pytest.raises(DocumentExtractionError, match="解压"):
        extractor.extract(pdf, filename="bomb.pdf")


def test_pdf_extractor_does_not_execute_embedded_scripts() -> None:
    """只做只读解析 —— PDF 里的 JavaScript 不该被执行。"""
    pdf = _make_pdf("safe text")
    # 注入一段"脚本" —— 抽取器不应解释它，只应无视
    injected = pdf.replace(b"trailer", b"/OpenAction << /S /JavaScript /JS (app.alert(1)) >>\ntrailer")
    text = PdfTextExtractor().extract(injected, filename="a.pdf")
    assert "safe text" in text
    assert "app.alert" not in text


# ============================ 组合分发 ============================
def test_composite_dispatches_by_extension() -> None:
    extractor = CompositeExtractor()
    assert extractor.extract(b"hello", filename="a.md") == "hello"
    assert "Brake" in extractor.extract(_make_pdf("Brake"), filename="a.pdf")


def test_composite_falls_back_to_plain_text_for_unknown_extension() -> None:
    """文件名不可靠时（很多服务上传时丢扩展名）仍能工作。"""
    extractor = CompositeExtractor()
    assert extractor.extract("纯文本内容".encode(), filename="noext") == "纯文本内容"


def test_composite_lists_supported_extensions() -> None:
    exts = CompositeExtractor().supported_extensions()
    assert ".pdf" in exts
    assert ".md" in exts
    assert ".docx" in exts
    assert ".xlsx" in exts
    assert ".png" in exts


def test_extractors_satisfy_protocol() -> None:
    for extractor in (PdfTextExtractor(), PlainTextExtractor(), CompositeExtractor()):
        assert isinstance(extractor, DocumentExtractor)
