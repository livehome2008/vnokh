"""FR-2 文档前端 —— API 集成测试（``POST /v1/docs/extract``）。

覆盖：
- 上传 PDF → 抽出纯文本 → 建图
- ``build=false`` → 仅抽取预览，不写库
- 扫描件 → 422（**不是**静默入库）
- L3 机密 → 422 拒收（AUTO-6 / SEC-9）
"""

from __future__ import annotations

import io
import zlib

import pytest
from fastapi.testclient import TestClient

from vnokh.api.app import build_app, register_routes


def _pdf_bytes(text: str) -> bytes:
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    body = zlib.compress(content)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
        b"<< /Filter /FlateDecode /Length "
        + str(len(body)).encode()
        + b" >>\nstream\n"
        + body
        + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("VNOKH_PROFILE", "local")
    app = build_app()
    register_routes(app)
    # 必须用 `with` —— 应用状态在 lifespan 里装配
    with TestClient(app) as c:
        yield c


def _upload(
    client: TestClient,
    *,
    filename: str,
    content: bytes,
    doc_id: str = "doc-1",
    build: bool = True,
    sec_level: int = 0,
) -> dict:
    return client.post(
        "/v1/docs/extract",
        files={"file": (filename, io.BytesIO(content), "application/pdf")},
        data={
            "doc_id": doc_id,
            "version": "1",
            "title": "测试文档",
            "doc_type": "repair",
            "authority_rank": "1",
            "sec_level": str(sec_level),
            "build": "true" if build else "false",
        },
    )


def test_extract_pdf_builds_graph(client: TestClient) -> None:
    resp = _upload(
        client,
        filename="manual.pdf",
        content=_pdf_bytes("Brake pad replacement torque is 25 Nm"),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["built"] is True
    assert "25 Nm" in body["content"]
    assert body["char_count"] > 0


def test_extract_preview_does_not_write(client: TestClient) -> None:
    resp = _upload(
        client,
        filename="manual.pdf",
        content=_pdf_bytes("Preview only content"),
        doc_id="doc-preview",
        build=False,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["built"] is False
    assert "Preview only content" in body["content"]
    # 预览模式应给出切分结果供左右对照
    assert body["chunks"]


def test_extract_scanned_pdf_is_rejected(client: TestClient) -> None:
    """扫描件 → 422 —— 不能静默入库。"""
    scanned = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"
    resp = _upload(client, filename="scan.pdf", content=scanned, doc_id="doc-scan")
    assert resp.status_code == 422
    assert "扫描件" in resp.json()["detail"]


def test_extract_rejects_l3_secret(client: TestClient) -> None:
    """L3 机密默认不索引（AUTO-6 / SEC-9）。"""
    resp = _upload(
        client,
        filename="secret.pdf",
        content=_pdf_bytes("secret"),
        doc_id="doc-l3",
        sec_level=3,
    )
    assert resp.status_code == 422
    assert "L3" in resp.json()["detail"]


def test_extract_markdown_is_supported(client: TestClient) -> None:
    resp = _upload(
        client,
        filename="doc.md",
        content="# 制动系统\n\n制动片扭矩 25 Nm。".encode(),
        doc_id="doc-md",
        build=False,
    )
    assert resp.status_code == 200, resp.text
    assert "制动片扭矩 25 Nm" in resp.json()["content"]


def test_extract_invalid_file_is_422(client: TestClient) -> None:
    resp = _upload(
        client, filename="bad.pdf", content=b"not a pdf at all", doc_id="doc-bad"
    )
    assert resp.status_code == 422
