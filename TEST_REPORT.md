# TRACE — Document Management & AI Knowledge Library Test Report

## Summary
- **Platform Name**: **TRACE** (`TRACE AI` & `TRACE Knowledge Library`)
- **Backend Framework**: FastAPI + Uvicorn + SQLite (`echo_memory.db`)
- **AI Provider**: Adaption Labs Responses API (`https://api.prod.adaptionlabs.ai/api/v1/responses`, model `qwen3.5-397b`)
- **Automated Test Suite**: `tests/test_echo.py` (14 tests including `test_trace_rebrand_assets_and_routes`) + `tests/test_document_library.py` (1 comprehensive 20-workflow integration test) — **15 passed, 1 warning in 56.79s** (`.venv\Scripts\python.exe -m pytest -v`).
- **Live Browser & Server Verification**: Verified on `http://127.0.0.1:8000` (`uvicorn`) covering TRACE SVG/PNG/ICO brand assets (`200 OK`), Deep Violet / Metallic Gold / White / Soft Lavender UI across sidebar, header, dashboard, footer, `/login` view & auth (`POST /api/auth/session` `200 OK`), `Ask TRACE AI` streaming (`/api/chat/stream` `200 OK`), and `TRACE Knowledge Library` persistence & Q&A (`/api/library/ask/stream` `200 OK`).

## 20-Point Document Library Verification Checklist

| # | Workflow | Result | Evidence |
|---|----------|--------|----------|
| 1 | Upload PDF (multi-page) | PASS | PyMuPDF extracted 2 pages (`page_count=2`, `chunk_count>=2`, status `indexed`) |
| 2 | Upload DOCX | PASS | `python-docx` extracted paragraphs & headings (status `indexed`) |
| 3 | Upload TXT / MD / CSV / DOC | PASS | Text, Markdown sections, CSV rows, and RTF/OLE2 `.doc` extracted & indexed |
| 4 | Upload PPTX | PASS | `python-pptx` extracted slide titles & bodies preserving `slide_number` |
| 5 | Upload XLSX | PASS | `openpyxl` extracted worksheet rows preserving `sheet_name` |
| 6 | Upload multiple documents | PASS | Batch multipart upload returned `uploaded_count=2` |
| 7 | Reject unsupported file types | PASS | `.exe` and spoofed PDF signature rejected with HTTP `400` |
| 8 | Reject oversized files | PASS | Files exceeding `MAX_UPLOAD_BYTES` rejected with HTTP `413` |
| 9 | Extract document text + Scanned PDF check | PASS | Blank/scanned PDF detected as `ocr_required=True`, status `failed` (not silently indexed) |
| 10 | Process and index documents | PASS | Real lifecycle states (`uploaded -> extracting -> chunking -> indexing -> indexed`) + sparse TF chunks saved in `document_chunks` |
| 11 | Search, filter, categories & tags | PASS | Custom category creation (`Compliance`), rename/edit metadata, DB search & filter by category/file type |
| 12 | Open and preview documents | PASS | Inline PDF stream (`application/pdf`) and extracted chunk preview for non-PDF formats |
| 13 | Download original files | PASS | Exact byte-for-byte download via `/api/library/documents/{id}/download` |
| 14 | Ask Adaption AI about single document | PASS | Mode A (`single`) answered with exact `[horizon plan — Page 1]` citation using live `qwen3.5-397b` |
| 15 | Ask Adaption AI across multiple documents | PASS | Mode B (`all`) synthesized across both uploaded PDF and PPTX |
| 16 | Verify source citations & injection defense | PASS | Citations include `document_id`, `display_title`, `page_number`/`slide_number`; passages wrapped in `<untrusted_document_passage>` |
| 17 | Delete a document | PASS | Deleted DB record + removed physical file after ownership verification |
| 18 | Verify associated chunks removed | PASS | `list_document_chunks(doc_id) == []` after delete; retry does not duplicate chunks |
| 19 | Access isolation between users | PASS | User B (`akshitha`) received `403 Forbidden` on User A's (`jose_kenin`) detail, download, delete, and AI query endpoints |
| 20 | Refresh / restart persistence | PASS | Re-instantiating `create_app` against same DB & storage preserved uploaded documents and excluded deleted ones |
