"""Word / Excel / 图片抽取器单元测试（FR-2）。"""

from __future__ import annotations

import io
import zipfile
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest

from vnokh.adapters.document_extractor import (
    CompositeExtractor,
    DocumentExtractionError,
    DocxTextExtractor,
    ImageDocumentExtractor,
    XlsxTextExtractor,
)


def _docx_bytes(paragraphs: list[str]) -> bytes:
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    document = Element(f"{{{w}}}document")
    body = SubElement(document, f"{{{w}}}body")
    for text in paragraphs:
        p = SubElement(body, f"{{{w}}}p")
        r = SubElement(p, f"{{{w}}}r")
        t = SubElement(r, f"{{{w}}}t")
        t.text = text
    xml = tostring(document, encoding="utf-8", xml_declaration=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
    return buf.getvalue()


def _xlsx_bytes(rows: list[list[str]]) -> bytes:
    a = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    shared = Element(f"{{{a}}}sst", count=str(sum(len(r) for r in rows)), uniqueCount="0")
    strings: list[str] = []
    for row in rows:
        for cell in row:
            strings.append(cell)
            si = SubElement(shared, f"{{{a}}}si")
            t = SubElement(si, f"{{{a}}}t")
            t.text = cell
    shared.set("uniqueCount", str(len(strings)))

    sheet = Element(f"{{{a}}}worksheet")
    sheet_data = SubElement(sheet, f"{{{a}}}sheetData")
    idx = 0
    for r_i, row in enumerate(rows, start=1):
        row_el = SubElement(sheet_data, f"{{{a}}}row", r=str(r_i))
        for _c_i, _ in enumerate(row):
            cell = SubElement(row_el, f"{{{a}}}c", t="s", r=f"A{r_i}")
            v = SubElement(cell, f"{{{a}}}v")
            v.text = str(idx)
            idx += 1

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", tostring(shared, encoding="utf-8", xml_declaration=True))
        zf.writestr("xl/worksheets/sheet1.xml", tostring(sheet, encoding="utf-8", xml_declaration=True))
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
    return buf.getvalue()


def test_docx_extractor_reads_paragraphs() -> None:
    data = _docx_bytes(["前制动盘紧固扭矩", "140 N·m"])
    text = DocxTextExtractor().extract(data, filename="a.docx")
    assert "前制动盘紧固扭矩" in text
    assert "140" in text


def test_xlsx_extractor_reads_cells() -> None:
    data = _xlsx_bytes([["DTC", "说明"], ["P0300", "随机缺火"]])
    text = XlsxTextExtractor().extract(data, filename="codes.xlsx")
    assert "P0300" in text
    assert "随机缺火" in text


def test_image_extractor_refuses_without_ocr() -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    with pytest.raises(DocumentExtractionError, match="OCR"):
        ImageDocumentExtractor().extract(png, filename="plate.png")


def test_composite_dispatches_office_and_image() -> None:
    ex = CompositeExtractor()
    assert ".docx" in ex.supported_extensions()
    assert ".xlsx" in ex.supported_extensions()
    assert ".png" in ex.supported_extensions()
    assert "扭矩" in ex.extract(_docx_bytes(["扭矩表"]), filename="t.docx")
    with pytest.raises(DocumentExtractionError, match="OCR"):
        ex.extract(b"\xff\xd8\xff\xe0" + b"\x00" * 8, filename="a.jpg")
