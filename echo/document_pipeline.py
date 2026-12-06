"""Secure multi-format document storage, validation, text extraction, chunking, and indexing pipeline."""

from __future__ import annotations

import csv
import hashlib
import html
import io
import math
import re
import shutil
import time
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf as fitz
import olefile
import openpyxl
from docx import Document as DocxDocument
from pptx import Presentation

from .store import MemoryStore


MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB limit
ALLOWED_EXTENSIONS = {"pdf", "docx", "doc", "txt", "md", "pptx", "xlsx", "csv"}

ALLOWED_MIME_PREFIXES: dict[str, set[str]] = {
    "pdf": {"application/pdf", "application/x-pdf", "application/octet-stream"},
    "docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/zip",
        "application/octet-stream",
    },
    "doc": {"application/msword", "application/rtf", "text/rtf", "text/plain", "text/html", "application/octet-stream"},
    "txt": {"text/plain", "application/octet-stream"},
    "md": {"text/markdown", "text/x-markdown", "text/plain", "application/octet-stream"},
    "pptx": {
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/zip",
        "application/octet-stream",
    },
    "xlsx": {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/zip",
        "application/octet-stream",
    },
    "csv": {"text/csv", "application/csv", "application/vnd.ms-excel", "text/plain", "application/octet-stream"},
}

STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "in", "on", "at", "to", "for", "of", "with", "by", "from", "and", "or",
    "that", "this", "it", "as", "do", "does", "did", "we", "our", "you",
}


class DocumentValidationError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class ScannedPDFError(Exception):
    """Raised when a PDF contains insufficient selectable text and OCR is unavailable or yields nothing."""


class SlidingWindowRateLimiter:
    """Thread-safe in-memory per-user sliding window rate limiter."""

    def __init__(self, max_requests: int = 40, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        recent = [ts for ts in self._hits[key] if ts >= cutoff]
        if len(recent) >= self.max_requests:
            self._hits[key] = recent
            return False
        recent.append(now)
        self._hits[key] = recent
        return True


def sanitize_filename(filename: str) -> str:
    base = Path(filename or "document.txt").name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned[:140] or "document.txt"


def tokenize_for_index(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9_.-]+", text.lower()) if len(t) > 1 and t not in STOPWORDS]


def build_sparse_vector(text: str) -> dict[str, float]:
    tokens = tokenize_for_index(text)
    if not tokens:
        return {}
    counts = Counter(tokens)
    norm = math.sqrt(sum(v * v for v in counts.values())) or 1.0
    return {k: round(v / norm, 5) for k, v in counts.most_common(96)}


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_rtf(rtf_text: str) -> str:
    # Remove RTF destinations like {\fonttbl ...}, {\colortbl ...}, {\stylesheet ...}
    cleaned = re.sub(r"\{\\(?:fonttbl|colortbl|stylesheet|info|pict|object)[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", " ", rtf_text)
    cleaned = re.sub(r"\\par\b|\\line\b", "\n", cleaned)
    cleaned = re.sub(r"\\tab\b", "\t", cleaned)
    cleaned = re.sub(r"\\'[0-9a-fA-F]{2}", " ", cleaned)
    cleaned = re.sub(r"\\[a-zA-Z]+-?\d*\s?", "", cleaned)
    cleaned = cleaned.replace("{", "").replace("}", "")
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def _extract_ole2_doc_text(raw: bytes) -> str:
    """Extract readable text runs from legacy binary OLE2 .doc streams via olefile."""
    if not olefile.isOleFile(io.BytesIO(raw)):
        return ""
    texts: list[str] = []
    with olefile.OleFileIO(io.BytesIO(raw)) as ole:
        for stream_name in ("WordDocument", "1Table", "0Table"):
            if not ole.exists(stream_name):
                continue
            data = ole.openstream(stream_name).read()
            # Extract UTF-16LE runs first (modern Word OLE2 stores Unicode runs), then ASCII/CP1252 runs
            u16_runs = re.findall(rb"(?:[\x20-\x7e\r\n\t]\x00){8,}", data)
            for run in u16_runs:
                decoded = run.decode("utf-16-le", errors="ignore").strip()
                if decoded:
                    texts.append(decoded)
            if not u16_runs and stream_name == "WordDocument":
                ascii_runs = re.findall(rb"[\x20-\x7e\r\n\t]{12,}", data)
                for run in ascii_runs:
                    decoded = run.decode("cp1252", errors="ignore").strip()
                    if decoded and not decoded.startswith(("Microsoft", "Normal.dot", "Times New Roman")):
                        texts.append(decoded)
    return "\n".join(texts).strip()


class DocumentProcessor:
    """Handles secure validation, storage, multi-format parsing, chunking, indexing, and lifecycle tracking."""

    def __init__(self, store: MemoryStore, storage_dir: Path) -> None:
        self.store = store
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.rate_limiter = SlidingWindowRateLimiter(max_requests=45, window_seconds=60)

    def resolve_safe_path(self, storage_ref: str) -> Path:
        base = self.storage_dir.resolve()
        candidate = (base / Path(storage_ref).name).resolve()
        if not candidate.is_relative_to(base):
            raise DocumentValidationError(400, "Invalid storage reference (path traversal blocked).")
        return candidate

    def validate_upload(self, filename: str, content_type: str | None, raw: bytes) -> tuple[str, str, str]:
        safe_name = sanitize_filename(filename)
        ext = Path(safe_name).suffix.lower().lstrip(".")
        if ext not in ALLOWED_EXTENSIONS:
            raise DocumentValidationError(
                400,
                f"Unsupported file type '.{ext or 'unknown'}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}.",
            )
        if len(raw) == 0:
            raise DocumentValidationError(400, f"File '{safe_name}' is empty (0 bytes).")
        if len(raw) > MAX_UPLOAD_BYTES:
            raise DocumentValidationError(
                413,
                f"File '{safe_name}' exceeds maximum size limit of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
            )

        mime = (content_type or "application/octet-stream").split(";")[0].strip().lower()
        allowed_mimes = ALLOWED_MIME_PREFIXES[ext]
        if mime and mime not in allowed_mimes and not mime.startswith("text/"):
            raise DocumentValidationError(
                400,
                f"Invalid MIME type '{mime}' for .{ext} file '{safe_name}'.",
            )

        # Signature / magic-byte validation
        if ext == "pdf":
            if not raw.lstrip().startswith(b"%PDF-"):
                raise DocumentValidationError(400, f"File '{safe_name}' failed PDF signature validation (%PDF- header missing).")
        elif ext in ("docx", "pptx", "xlsx"):
            if not raw.startswith((b"PK\x03\x04", b"PK\x05\x06")):
                raise DocumentValidationError(400, f"File '{safe_name}' is not a valid Office OpenXML archive.")
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                    names = set(zf.namelist())
                    if ext == "docx" and not any(n.startswith("word/") for n in names):
                        raise DocumentValidationError(400, f"File '{safe_name}' is missing DOCX content structure.")
                    if ext == "pptx" and not any(n.startswith("ppt/") for n in names):
                        raise DocumentValidationError(400, f"File '{safe_name}' is missing PPTX content structure.")
                    if ext == "xlsx" and not any(n.startswith("xl/") for n in names):
                        raise DocumentValidationError(400, f"File '{safe_name}' is missing XLSX content structure.")
            except zipfile.BadZipFile as exc:
                raise DocumentValidationError(400, f"File '{safe_name}' is corrupted or unreadable ZIP/Office format.") from exc
        elif ext == "doc":
            is_ole = raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
            is_rtf = raw.lstrip().startswith(b"{\\rtf")
            is_markup_or_text = b"\x00" not in raw[:2048] or raw.startswith((b"\xff\xfe", b"\xfe\xff"))
            if not (is_ole or is_rtf or is_markup_or_text):
                raise DocumentValidationError(400, f"File '{safe_name}' failed .doc signature validation.")
        elif ext in ("txt", "md", "csv"):
            has_bom_u16 = raw.startswith((b"\xff\xfe", b"\xfe\xff"))
            if not has_bom_u16 and b"\x00" in raw[:4096]:
                raise DocumentValidationError(400, f"File '{safe_name}' appears to be binary rather than valid .{ext} text.")

        return safe_name, ext, mime

    def stage_upload(
        self,
        *,
        owner_id: str,
        filename: str,
        content_type: str | None,
        raw: bytes,
        category: str = "Other",
        display_title: str = "",
        description: str = "",
        tags: list[str] | None = None,
    ) -> tuple[dict, str]:
        """Validate, deduplicate, securely store file, and create DB document + job records."""
        if not self.rate_limiter.check(f"upload:{owner_id}"):
            raise DocumentValidationError(429, "Upload rate limit exceeded. Please wait a moment and try again.")

        safe_name, ext, mime = self.validate_upload(filename, content_type, raw)
        sha256 = hashlib.sha256(raw).hexdigest()

        dup = self.store.find_duplicate_uploaded_document(owner_id, sha256)
        if dup:
            raise DocumentValidationError(
                409,
                f"Duplicate file detected: '{safe_name}' matches existing document '{dup['display_title']}' ({dup['id']}).",
            )

        doc_id = f"LIB-{uuid.uuid4().hex[:10].upper()}"
        storage_ref = f"{uuid.uuid4().hex}.{ext}"
        target_path = self.resolve_safe_path(storage_ref)
        target_path.write_bytes(raw)

        now = datetime.now(timezone.utc).isoformat()
        title = display_title.strip() or Path(safe_name).stem.replace("_", " ").strip() or safe_name
        clean_cat = category.strip() or "Other"
        self.store.create_category(clean_cat, owner_id=owner_id)

        record = self.store.create_uploaded_document(
            {
                "id": doc_id,
                "original_filename": safe_name,
                "display_title": title[:220],
                "file_type": ext,
                "mime_type": mime or "application/octet-stream",
                "file_size": len(raw),
                "sha256": sha256,
                "upload_date": now[:10],
                "last_modified_date": now[:10],
                "owner_id": owner_id,
                "category": clean_cat,
                "description": description.strip()[:2000],
                "processing_status": "uploaded",
                "extraction_status": "pending",
                "indexing_status": "pending",
                "storage_ref": storage_ref,
                "tags": tags or [],
                "created_at": now,
                "updated_at": now,
            }
        )
        job_id = f"JOB-{uuid.uuid4().hex[:8].upper()}"
        self.store.create_or_update_job(
            job_id=job_id,
            document_id=doc_id,
            owner_id=owner_id,
            status="uploaded",
            step_detail=f"Stored securely ({len(raw)} bytes). Queued for extraction.",
            attempts=1,
        )
        self.store.log_document_access(doc_id, owner_id, owner_id, "upload", True, f"Uploaded {safe_name}")
        return record, job_id

    def process_document(self, doc_id: str, job_id: str | None = None) -> dict:
        """Run real extraction, chunking, and search indexing with real DB status updates."""
        doc = self.store.get_uploaded_document(doc_id, include_storage_ref=True)
        if not doc:
            raise DocumentValidationError(404, "Document not found")
        owner_id = doc["owner_id"]
        if not job_id:
            latest = doc.get("latest_job")
            attempts = (int(latest["attempts"]) + 1) if latest else 1
            job_id = f"JOB-{uuid.uuid4().hex[:8].upper()}"
        else:
            attempts = 1

        try:
            # Stage 1: Extracting
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="extracting",
                extraction_status="running",
                error_message="",
            )
            self.store.create_or_update_job(
                job_id, doc_id, owner_id, "extracting", f"Extracting text from .{doc['file_type']} file...", attempts=attempts
            )

            file_path = self.resolve_safe_path(doc["storage_ref"])
            if not file_path.exists():
                raise FileNotFoundError("Stored original file is missing on disk.")
            raw = file_path.read_bytes()

            segments, page_count, ocr_required = self._extract_segments(doc["file_type"], raw)
            full_text = "\n\n".join(seg["text"] for seg in segments if seg["text"].strip()).strip()
            alnum_count = len(re.findall(r"[A-Za-z0-9]", full_text))
            if alnum_count < 3:
                raise ValueError("Document contains insufficient readable text to index.")

            word_count = len(full_text.split())

            # Stage 2: Chunking
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="chunking",
                extraction_status="completed",
                page_count=page_count,
                word_count=word_count,
                ocr_required=ocr_required,
                extracted_text=full_text,
            )
            self.store.create_or_update_job(
                job_id, doc_id, owner_id, "chunking", f"Splitting {word_count} words into searchable chunks...", attempts=attempts
            )

            chunks = self._chunk_segments(doc_id, owner_id, segments)
            if not chunks:
                raise ValueError("No searchable chunks were produced from document.")

            # Stage 3: Indexing
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="indexing",
                indexing_status="running",
            )
            self.store.create_or_update_job(
                job_id, doc_id, owner_id, "indexing", f"Indexing {len(chunks)} chunks into SQLite search index...", attempts=attempts
            )
            self.store.replace_document_chunks(doc_id, owner_id, chunks)

            # Stage 4: Indexed
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="indexed",
                extraction_status="completed",
                indexing_status="indexed",
            )
            self.store.create_or_update_job(
                job_id,
                doc_id,
                owner_id,
                "indexed",
                f"Indexed {len(chunks)} chunks across {page_count} page(s)/section(s).",
                attempts=attempts,
                completed=True,
            )
            return self.store.get_uploaded_document(doc_id) or doc

        except ScannedPDFError as exc:
            msg = str(exc)
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="failed",
                extraction_status="ocr_required",
                indexing_status="failed",
                ocr_required=True,
                error_message=msg,
            )
            self.store.create_or_update_job(job_id, doc_id, owner_id, "failed", "OCR required for scanned PDF", error_message=msg, attempts=attempts, completed=True)
            return self.store.get_uploaded_document(doc_id) or doc

        except Exception as exc:
            msg = str(exc)[:500]
            self.store.update_uploaded_document_status(
                doc_id,
                processing_status="failed",
                extraction_status="failed",
                indexing_status="failed",
                error_message=msg,
            )
            self.store.create_or_update_job(job_id, doc_id, owner_id, "failed", "Processing failed", error_message=msg, attempts=attempts, completed=True)
            return self.store.get_uploaded_document(doc_id) or doc

    def _extract_segments(self, file_type: str, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        if file_type == "pdf":
            return self._extract_pdf(raw)
        if file_type == "docx":
            return self._extract_docx(raw)
        if file_type == "doc":
            return self._extract_doc(raw)
        if file_type == "pptx":
            return self._extract_pptx(raw)
        if file_type == "xlsx":
            return self._extract_xlsx(raw)
        if file_type == "csv":
            return self._extract_csv(raw)
        return self._extract_text(raw, is_markdown=(file_type == "md"))

    def _extract_pdf(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        segments: list[dict[str, Any]] = []
        total_alnum = 0
        has_images = False
        tesseract_path = shutil.which("tesseract")
        ocr_used = False

        with fitz.open(stream=raw, filetype="pdf") as pdf:
            page_count = len(pdf)
            for idx, page in enumerate(pdf, start=1):
                txt = (page.get_text("text") or "").strip()
                if page.get_images(full=False):
                    has_images = True
                if len(re.findall(r"[A-Za-z0-9]", txt)) < 15 and tesseract_path:
                    try:
                        tp = page.get_textpage_ocr(language="eng", dpi=200, full=True)
                        ocr_txt = (page.get_text("text", textpage=tp) or "").strip()
                        if len(ocr_txt) > len(txt):
                            txt = ocr_txt
                            ocr_used = True
                    except Exception:
                        pass
                total_alnum += len(re.findall(r"[A-Za-z0-9]", txt))
                if txt:
                    segments.append(
                        {
                            "text": txt,
                            "page_number": idx,
                            "slide_number": None,
                            "sheet_name": None,
                            "section_label": f"Page {idx}",
                        }
                    )

        if page_count > 0 and total_alnum < 20:
            if has_images and not tesseract_path:
                raise ScannedPDFError(
                    "Scanned PDF detected with insufficient selectable text. OCR is required, and Tesseract OCR is not installed on this server."
                )
            raise ScannedPDFError(
                "PDF yielded insufficient selectable text (empty or image-only document requiring OCR)."
            )
        return segments, max(1, page_count), ocr_used

    def _extract_docx(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        doc = DocxDocument(io.BytesIO(raw))
        segments: list[dict[str, Any]] = []
        current_section = "Document Body"
        buf: list[str] = []

        for para in doc.paragraphs:
            txt = para.text.strip()
            if not txt:
                continue
            style_name = (para.style.name or "").lower() if para.style else ""
            if "heading" in style_name:
                if buf:
                    segments.append(
                        {
                            "text": "\n".join(buf),
                            "page_number": None,
                            "slide_number": None,
                            "sheet_name": None,
                            "section_label": current_section,
                        }
                    )
                    buf = []
                current_section = txt[:90]
            buf.append(txt)

        for tbl_idx, table in enumerate(doc.tables, start=1):
            rows_txt: list[str] = []
            for row in table.rows:
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                if any(cells):
                    rows_txt.append(" | ".join(cells))
            if rows_txt:
                buf.append(f"[Table {tbl_idx}]\n" + "\n".join(rows_txt))

        if buf:
            segments.append(
                {
                    "text": "\n".join(buf),
                    "page_number": None,
                    "slide_number": None,
                    "sheet_name": None,
                    "section_label": current_section,
                }
            )
        return segments, max(1, len(segments)), False

    def _extract_doc(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        text = ""
        if raw.lstrip().startswith(b"{\\rtf"):
            text = _strip_rtf(_decode_text_bytes(raw))
        elif olefile.isOleFile(io.BytesIO(raw)):
            text = _extract_ole2_doc_text(raw)
        else:
            raw_txt = _decode_text_bytes(raw)
            if "<html" in raw_txt[:400].lower() or "<?xml" in raw_txt[:200].lower():
                no_script = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_txt, flags=re.IGNORECASE | re.DOTALL)
                text = html.unescape(re.sub(r"<[^>]+>", " ", no_script))
                text = re.sub(r"[ \t]+", " ", text).strip()
            else:
                text = raw_txt.strip()

        if len(re.findall(r"[A-Za-z0-9]", text)) < 3:
            raise ValueError("Could not extract readable text from legacy .doc file (file may be encrypted or empty).")
        return (
            [
                {
                    "text": text,
                    "page_number": None,
                    "slide_number": None,
                    "sheet_name": None,
                    "section_label": "Legacy DOC Content",
                }
            ],
            1,
            False,
        )

    def _extract_pptx(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        prs = Presentation(io.BytesIO(raw))
        segments: list[dict[str, Any]] = []
        for idx, slide in enumerate(prs.slides, start=1):
            parts: list[str] = []
            title_txt = ""
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                    if t:
                        if not title_txt and shape == slide.shapes.title:
                            title_txt = t[:80]
                        parts.append(t)
                if shape.has_table:
                    for row in shape.table.rows:
                        cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                        if any(cells):
                            parts.append(" | ".join(cells))
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    parts.append(f"[Speaker Notes]: {notes}")
            slide_text = "\n".join(parts).strip()
            if slide_text:
                label = f"Slide {idx}" + (f": {title_txt}" if title_txt else "")
                segments.append(
                    {
                        "text": slide_text,
                        "page_number": None,
                        "slide_number": idx,
                        "sheet_name": None,
                        "section_label": label,
                    }
                )
        return segments, max(1, len(prs.slides)), False

    def _extract_xlsx(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        segments: list[dict[str, Any]] = []
        try:
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_out: list[str] = []
                for row in ws.iter_rows(values_only=True):
                    vals = ["" if v is None else str(v).strip() for v in row]
                    if any(vals):
                        rows_out.append(" | ".join(vals))
                if rows_out:
                    segments.append(
                        {
                            "text": f"[Sheet: {sheet_name}]\n" + "\n".join(rows_out),
                            "page_number": None,
                            "slide_number": None,
                            "sheet_name": sheet_name,
                            "section_label": f"Sheet: {sheet_name}",
                        }
                    )
        finally:
            wb.close()
        return segments, max(1, len(segments)), False

    def _extract_csv(self, raw: bytes) -> tuple[list[dict[str, Any]], int, bool]:
        text = _decode_text_bytes(raw)
        reader = csv.reader(io.StringIO(text))
        rows = [r for r in reader if any(c.strip() for c in r)]
        if not rows:
            return [], 1, False
        header = rows[0]
        formatted: list[str] = ["Headers: " + " | ".join(h.strip() for h in header)]
        for row in rows[1:]:
            if len(row) == len(header):
                pairs = [f"{header[i].strip() or f'Col{i+1}'}: {row[i].strip()}" for i in range(len(header)) if row[i].strip()]
                if pairs:
                    formatted.append(" | ".join(pairs))
            else:
                formatted.append(" | ".join(c.strip() for c in row if c.strip()))
        return (
            [
                {
                    "text": "\n".join(formatted),
                    "page_number": None,
                    "slide_number": None,
                    "sheet_name": "CSV Table",
                    "section_label": "CSV Table",
                }
            ],
            1,
            False,
        )

    def _extract_text(self, raw: bytes, is_markdown: bool = False) -> tuple[list[dict[str, Any]], int, bool]:
        text = _decode_text_bytes(raw).strip()
        if not text:
            return [], 1, False
        if not is_markdown:
            return (
                [
                    {
                        "text": text,
                        "page_number": None,
                        "slide_number": None,
                        "sheet_name": None,
                        "section_label": "Text Document",
                    }
                ],
                1,
                False,
            )

        segments: list[dict[str, Any]] = []
        current_sec = "Overview"
        buf: list[str] = []
        for line in text.splitlines():
            if re.match(r"^#{1,4}\s+", line):
                if buf:
                    segments.append(
                        {
                            "text": "\n".join(buf).strip(),
                            "page_number": None,
                            "slide_number": None,
                            "sheet_name": None,
                            "section_label": current_sec,
                        }
                    )
                    buf = []
                current_sec = re.sub(r"^#{1,4}\s+", "", line).strip()[:90]
            buf.append(line)
        if buf:
            segments.append(
                {
                    "text": "\n".join(buf).strip(),
                    "page_number": None,
                    "slide_number": None,
                    "sheet_name": None,
                    "section_label": current_sec,
                }
            )
        return segments, max(1, len(segments)), False

    def _chunk_segments(
        self, doc_id: str, owner_id: str, segments: list[dict[str, Any]], chunk_chars: int = 880, overlap_chars: int = 140
    ) -> list[dict]:
        chunks: list[dict] = []
        idx = 0
        for seg in segments:
            text = re.sub(r"\n{3,}", "\n\n", seg["text"].strip())
            if not text:
                continue
            start = 0
            while start < len(text):
                end = min(len(text), start + chunk_chars)
                if end < len(text):
                    # Try breaking cleanly on newline or sentence boundary
                    split_at = max(text.rfind("\n", start + chunk_chars // 2, end), text.rfind(". ", start + chunk_chars // 2, end))
                    if split_at > start:
                        end = split_at + 1
                piece = text[start:end].strip()
                if piece:
                    chunks.append(
                        {
                            "id": f"CHK-{doc_id}-{idx:04d}",
                            "chunk_index": idx,
                            "page_number": seg.get("page_number"),
                            "slide_number": seg.get("slide_number"),
                            "sheet_name": seg.get("sheet_name"),
                            "section_label": seg.get("section_label", ""),
                            "content": piece,
                            "token_count": len(piece.split()),
                            "vector": build_sparse_vector(piece),
                        }
                    )
                    idx += 1
                if end >= len(text):
                    break
                start = max(start + 1, end - overlap_chars)
        return chunks

    def delete_document(self, doc_id: str, actor_id: str) -> bool:
        doc = self.store.get_uploaded_document(doc_id)
        if not doc:
            raise DocumentValidationError(404, "Document not found")
        if doc["owner_id"] != actor_id:
            self.store.log_document_access(doc_id, doc["owner_id"], actor_id, "delete", False, "Unauthorized delete blocked")
            raise DocumentValidationError(403, "Access denied: you do not own this document.")

        storage_ref = self.store.delete_uploaded_document_records(doc_id, actor_id)
        if not storage_ref:
            raise DocumentValidationError(403, "Database deletion aborted: ownership verification failed.")

        self.store.log_document_access(doc_id, actor_id, actor_id, "delete", True, f"Deleted {doc['original_filename']}")
        try:
            target_path = self.resolve_safe_path(storage_ref)
            if target_path.exists():
                target_path.unlink()
        except OSError:
            pass
        return True
