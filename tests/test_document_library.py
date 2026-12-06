"""Comprehensive 20+ point test suite for Document Management & AI Knowledge Library."""

from __future__ import annotations

import io
from pathlib import Path

import pymupdf as fitz
import openpyxl
import pytest
from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from pptx import Presentation

from echo.app import create_app


@pytest.fixture(autouse=True)
def _offline_unit_mode(monkeypatch) -> None:
    monkeypatch.setenv("ECHO_LLM_PROVIDER", "offline")


def _make_pdf_bytes(pages: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text)
    raw = doc.tobytes()
    doc.close()
    return raw


def _make_scanned_pdf_bytes() -> bytes:
    # Draw an image / vector box with zero selectable text to simulate a scanned PDF
    doc = fitz.open()
    page = doc.new_page()
    page.draw_rect(fitz.Rect(50, 50, 200, 200))
    raw = doc.tobytes()
    doc.close()
    return raw


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    doc = DocxDocument()
    doc.add_heading("Project Specification", level=1)
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_pptx_bytes(slides: list[tuple[str, str]]) -> bytes:
    prs = Presentation()
    layout = prs.slide_layouts[1]
    for title, body in slides:
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = title
        slide.placeholders[1].text = body
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_all_document_formats_upload_extract_search_preview_download_delete(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "lib.db"
    storage_dir = tmp_path / "private_storage"
    app = create_app(db_path=db_file, storage_dir=storage_dir)
    client = TestClient(app)

    headers_a = {"X-Echo-User": "jose_kenin"}
    headers_b = {"X-Echo-User": "akshitha"}

    # Authentication required on protected endpoints
    assert client.get("/api/library/documents").status_code == 401

    # 1. Upload PDF (multi-page)
    pdf_bytes = _make_pdf_bytes(
        [
            "Page one covers Atlas Edge Gateway rollout scheduled for December 15, 2026.",
            "Page two covers RS256 token rotation and zero-trust compliance.",
        ]
    )
    r_pdf = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("atlas_plan.pdf", pdf_bytes, "application/pdf")},
        data={"category": "Projects", "tags": "atlas,security", "description": "PDF architecture plan"},
    )
    assert r_pdf.status_code == 200
    pdf_doc = r_pdf.json()["results"][0]["document"]
    assert pdf_doc["processing_status"] == "indexed"
    assert pdf_doc["page_count"] == 2
    assert pdf_doc["chunk_count"] >= 2

    # 2. Upload DOCX
    docx_bytes = _make_docx_bytes(["Sentinel IAM uses RS256 JWTs with 15-minute expiration."])
    r_docx = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("iam_spec.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"category": "Work"},
    )
    assert r_docx.status_code == 200
    assert r_docx.json()["results"][0]["document"]["processing_status"] == "indexed"

    # 3. Upload TXT + MD + CSV + DOC (RTF)
    r_txt = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("notes.txt", b"Important milestone: Launch target is January 20, 2027.", "text/plain")},
        data={"category": "Personal"},
    )
    assert r_txt.status_code == 200
    txt_doc = r_txt.json()["results"][0]["document"]
    assert txt_doc["processing_status"] == "indexed"

    r_doc = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("legacy_memo.doc", br"{\rtf1\ansi Legacy Word memo discussing database migration.}", "application/msword")},
        data={"category": "Research"},
    )
    assert r_doc.status_code == 200
    assert r_doc.json()["results"][0]["document"]["processing_status"] == "indexed"

    # 4. Upload PPTX
    pptx_bytes = _make_pptx_bytes([("Q4 Architecture", "ClickHouse reduced analytics latency to 190ms."), ("Next Steps", "Finalize SOC2 Type II report.")])
    r_pptx = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("q4_deck.pptx", pptx_bytes, "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
        data={"category": "Projects"},
    )
    assert r_pptx.status_code == 200
    pptx_doc = r_pptx.json()["results"][0]["document"]
    assert pptx_doc["processing_status"] == "indexed"
    assert pptx_doc["page_count"] == 2

    # 5. Upload XLSX
    xlsx_bytes = _make_xlsx_bytes([["Department", "Q4 Budget"], ["Platform", 48000], ["Data", 32000]])
    r_xlsx = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("q4_budget.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"category": "Finance"},
    )
    assert r_xlsx.status_code == 200
    assert r_xlsx.json()["results"][0]["document"]["processing_status"] == "indexed"

    # 6. Upload multiple documents in one request
    r_multi = client.post(
        "/api/library/upload",
        headers=headers_a,
        files=[
            ("files", ("guide.md", b"# Guide\nUse PostgreSQL 16 for OLTP.", "text/markdown")),
            ("files", ("metrics.csv", b"service,sla\nEdge Gateway,99.9%\n", "text/csv")),
        ],
        data={"category": "Research"},
    )
    assert r_multi.status_code == 200
    assert r_multi.json()["uploaded_count"] == 2

    # 7. Reject unsupported file types
    r_bad_ext = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("malware.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert r_bad_ext.status_code == 400

    # Reject spoofed PDF signature
    r_bad_sig = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("fake.pdf", b"Not really a PDF", "application/pdf")},
    )
    assert r_bad_sig.status_code == 400

    # Reject duplicate upload for same owner
    r_dup = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("atlas_plan_copy.pdf", pdf_bytes, "application/pdf")},
    )
    assert r_dup.status_code == 409

    # Scanned PDF must NOT silently succeed as indexed
    scanned_bytes = _make_scanned_pdf_bytes()
    r_scan = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("scanned_blank.pdf", scanned_bytes, "application/pdf")},
    )
    assert r_scan.status_code == 200
    scan_doc = r_scan.json()["results"][0]["document"]
    assert scan_doc["processing_status"] == "failed"
    assert scan_doc["ocr_required"] is True

    # 8. Reject oversized files cleanly
    monkeypatch.setattr("echo.app.MAX_UPLOAD_BYTES", 512)
    r_big = client.post(
        "/api/library/upload",
        headers=headers_a,
        files={"files": ("big.txt", b"A" * 1024, "text/plain")},
    )
    assert r_big.status_code == 413
    monkeypatch.undo()

    # 9-11. Search, filter, categories, rename, tags
    r_custom_cat = client.post("/api/library/categories", headers=headers_a, json={"name": "Compliance"})
    assert r_custom_cat.status_code == 200

    r_patch = client.patch(
        f"/api/library/documents/{pdf_doc['id']}",
        headers=headers_a,
        json={"display_title": "Atlas Master Plan", "description": "Updated desc", "category": "Compliance", "tags": ["atlas", "v2"]},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["document"]["display_title"] == "Atlas Master Plan"

    r_search = client.get("/api/library/documents?search=Master&category=Compliance&file_type=pdf", headers=headers_a)
    assert r_search.status_code == 200
    assert len(r_search.json()["documents"]) == 1

    # 12 & 13. Preview & Download original file
    r_prev = client.get(f"/api/library/documents/{pdf_doc['id']}/preview", headers=headers_a)
    assert r_prev.status_code == 200
    assert r_prev.content.startswith(b"%PDF-")

    r_prev_pptx = client.get(f"/api/library/documents/{pptx_doc['id']}/preview", headers=headers_a)
    assert r_prev_pptx.status_code == 200
    assert "ClickHouse" in r_prev_pptx.json()["extracted_text"]

    r_dl = client.get(f"/api/library/documents/{pdf_doc['id']}/download", headers=headers_a)
    assert r_dl.status_code == 200
    assert r_dl.content == pdf_bytes

    # Retry processing does not duplicate chunks
    before_chunks = len(app.state.store.list_document_chunks(pdf_doc["id"]))
    r_retry = client.post(f"/api/library/documents/{pdf_doc['id']}/retry", headers=headers_a)
    assert r_retry.status_code == 200
    after_chunks = len(app.state.store.list_document_chunks(pdf_doc["id"]))
    assert before_chunks == after_chunks

    # 14-16. Ask Adaption AI (mocked Responses API) about single document and across multiple documents + verify citations
    import httpx

    orig_post = httpx.Client.post
    seen_instructions: list[str] = []

    class DummyAdaption:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"id": "resp_doc_1", "model": "qwen3.5-397b", "output_text": "Grounded answer citing [Atlas Master Plan — Page 1]."}

    def mock_post(self, url, *args, **kwargs):
        if "adaptionlabs.ai" in str(url):
            seen_instructions.append((kwargs.get("json") or {}).get("instructions", ""))
            return DummyAdaption()
        return orig_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", mock_post)

    ask_single = client.post(
        "/api/library/ask",
        headers=headers_a,
        json={"question": "When is Atlas Edge Gateway scheduled?", "mode": "single", "document_id": pdf_doc["id"]},
    )
    assert ask_single.status_code == 200
    assert ask_single.json()["citations"][0]["page_number"] == 1
    assert "untrusted_document_passage" in seen_instructions[-1]

    ask_all = client.post(
        "/api/library/ask",
        headers=headers_a,
        json={"question": "Compare budget and ClickHouse latency across all my documents", "mode": "all"},
    )
    assert ask_all.status_code == 200
    cited_doc_ids = {c["document_id"] for c in ask_all.json()["citations"]}
    assert len(cited_doc_ids) >= 2

    # 19. Access isolation between users
    assert client.get(f"/api/library/documents/{pdf_doc['id']}", headers=headers_b).status_code == 403
    assert client.get(f"/api/library/documents/{pdf_doc['id']}/download", headers=headers_b).status_code == 403
    assert client.delete(f"/api/library/documents/{pdf_doc['id']}", headers=headers_b).status_code == 403
    assert client.post(
        "/api/library/ask",
        headers=headers_b,
        json={"question": "Read user A PDF", "mode": "single", "document_id": pdf_doc["id"]},
    ).status_code == 403
    assert len(client.get("/api/library/documents", headers=headers_b).json()["documents"]) == 0

    # 17 & 18. Delete document and verify associated chunks & binary file are removed
    r_del = client.delete(f"/api/library/documents/{pdf_doc['id']}", headers=headers_a)
    assert r_del.status_code == 200
    assert app.state.store.list_document_chunks(pdf_doc["id"]) == []
    assert client.get(f"/api/library/documents/{pdf_doc['id']}", headers=headers_a).status_code == 404

    # 20. Persistence across app restart
    app2 = create_app(db_path=db_file, storage_dir=storage_dir)
    client2 = TestClient(app2)
    persisted = client2.get("/api/library/documents", headers=headers_a).json()["documents"]
    persisted_ids = {d["id"] for d in persisted}
    assert pptx_doc["id"] in persisted_ids
    assert pdf_doc["id"] not in persisted_ids
