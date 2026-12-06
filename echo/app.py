"""FastAPI application server for TRACE."""

from __future__ import annotations

from collections import defaultdict
import hashlib
import hmac
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .adaption_chat import AdaptionAPIError, AdaptionChatService
from .document_pipeline import DocumentProcessor, DocumentValidationError, MAX_UPLOAD_BYTES
from .document_rag import DocumentRAGService
from .intelligence import OrganizationalIntelligence
from .llm import HybridLLMClient
from .models import (
    ActionStatusUpdate,
    ChatRequest,
    DocumentChatRequest,
    DocumentInput,
    ForgottenDiscoveryRequest,
    LibraryCategoryCreate,
    LibraryDocumentUpdate,
    LibrarySessionRequest,
    LLMConfigRequest,
    QueryRequest,
    ROLE_PROFILES,
    ResolveConflictRequest,
    UserRole,
)
from .search import HybridRetriever
from .seed_data import seed_organization_memory
from .store import MemoryStore


BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def _detect_serverless() -> bool:
    return bool(
        os.getenv("VERCEL")
        or os.getenv("VERCEL_ENV")
        or os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        or not os.access(BASE_DIR, os.W_OK)
    )


IS_SERVERLESS = _detect_serverless()
RUNTIME_DATA_DIR = Path(
    os.getenv("TRACE_DATA_DIR")
    or (str(Path(tempfile.gettempdir()) / "trace_runtime") if IS_SERVERLESS else str(BASE_DIR))
)
if IS_SERVERLESS:
    RUNTIME_DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = RUNTIME_DATA_DIR / "echo_memory.db"
STORAGE_DIR = RUNTIME_DATA_DIR / "private_storage"
SECRET_PATH = RUNTIME_DATA_DIR / ".session_secret"

AUTH_USERS: list[dict[str, str]] = [
    {"user_id": "jose_kenin", "name": "Jose Kenin", "role": "engineering_lead", "team": "Platform"},
    {"user_id": "mahindra_baabuji", "name": "Mahindra Baabuji", "role": "data_architect", "team": "Data"},
    {"user_id": "akshitha", "name": "Akshitha", "role": "product_manager", "team": "Product"},
    {"user_id": "samrithika", "name": "Samrithika", "role": "security_officer", "team": "Security"},
]


def _get_session_secret() -> bytes:
    env_secret = os.getenv("TRACE_SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if SECRET_PATH.exists():
        raw = SECRET_PATH.read_text(encoding="utf-8").strip()
        if raw:
            return raw.encode("utf-8")
    token = secrets.token_hex(32)
    try:
        SECRET_PATH.write_text(token, encoding="utf-8")
    except OSError:
        pass
    return token.encode("utf-8")


def create_app(db_path: str | Path = DB_PATH, storage_dir: str | Path | None = None) -> FastAPI:
    app = FastAPI(
        title="TRACE — AI Organizational Memory System",
        version="0.1.0",
        description="TRACE centralized, role-aware organizational memory with Knowledge Graph, Memory Evolution, Conflict Detection, Decision Intelligence, Proactive Discovery, TRACE AI, and TRACE Knowledge Library.",
    )

    resolved_storage = Path(storage_dir) if storage_dir else (Path(db_path).parent / "private_storage" if str(db_path) != str(DB_PATH) else STORAGE_DIR)
    store = MemoryStore(db_path=db_path)
    llm = HybridLLMClient()
    intelligence = OrganizationalIntelligence(store=store, llm=llm)
    retriever = HybridRetriever(store=store, llm=llm)
    chat_service = AdaptionChatService(store=store, retriever=retriever)
    doc_processor = DocumentProcessor(store=store, storage_dir=resolved_storage)
    doc_rag = DocumentRAGService(store=store)
    session_secret = _get_session_secret()

    seed_organization_memory(intelligence, force=False)

    app.state.store = store
    app.state.llm = llm
    app.state.intelligence = intelligence
    app.state.retriever = retriever
    app.state.chat_service = chat_service
    app.state.doc_processor = doc_processor
    app.state.doc_rag = doc_rag

    def _sign_user(user_id: str) -> str:
        sig = hmac.new(session_secret, user_id.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{user_id}:{sig}"

    def _verify_signed_cookie(cookie_val: str | None) -> str | None:
        if not cookie_val or ":" not in cookie_val:
            return None
        user_id, sig = cookie_val.rsplit(":", 1)
        expected = hmac.new(session_secret, user_id.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return user_id
        return None

    def _require_user(request: Request) -> str:
        hdr_user = (request.headers.get("X-Echo-User") or "").strip()
        if hdr_user and re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", hdr_user):
            return hdr_user
        cookie_user = _verify_signed_cookie(request.cookies.get("echo_session"))
        if cookie_user:
            return cookie_user
        raise HTTPException(status_code=401, detail="Authentication required. Establish session or provide X-Echo-User.")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def no_cache_ui_assets(request, call_next):
        response = await call_next(request)
        if request.url.path in ("/", "/login") or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.get("/", include_in_schema=False)
    @app.get("/login", include_in_schema=False)
    def serve_ui() -> FileResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail="UI assets not found")
        return FileResponse(str(index_file))

    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon() -> FileResponse:
        fav = STATIC_DIR / "favicon.ico"
        if fav.exists():
            return FileResponse(str(fav), media_type="image/x-icon")
        svg = STATIC_DIR / "trace-icon.svg"
        if svg.exists():
            return FileResponse(str(svg), media_type="image/svg+xml")
        raise HTTPException(status_code=404, detail="Favicon not found")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "brand": "TRACE",
            "runtime": "vercel-serverless" if IS_SERVERLESS else "local",
            "ephemeral_storage": IS_SERVERLESS,
            "max_upload_mb": 4 if IS_SERVERLESS else MAX_UPLOAD_BYTES // (1024 * 1024),
            "documents": store.document_count(),
            "llm": llm.status(),
        }

    @app.get("/api/roles")
    def list_roles() -> list[dict[str, Any]]:
        return [p.model_dump() for p in ROLE_PROFILES.values()]

    @app.get("/api/overview")
    def overview(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        docs, redacted_docs = store.list_documents(role)
        decisions, redacted_decs = store.list_decisions(role)
        claims, _ = store.list_claims(role)
        conflicts, redacted_confs = store.list_conflicts(role)
        nodes, edges, _ = store.get_graph(role)
        discoveries = intelligence.discover_insights(role)
        actions, _ = store.list_action_items(role)

        open_conflicts = [c for c in conflicts if c.status == "open"]
        superseded_claims = [c for c in claims if c.status == "superseded"]
        open_actions = [a for a in actions if a.status == "open"]

        return {
            "role": ROLE_PROFILES[role].model_dump(),
            "metrics": {
                "documents_visible": len(docs),
                "documents_redacted": redacted_docs,
                "graph_nodes": len(nodes),
                "graph_edges": len(edges),
                "decisions_count": len(decisions),
                "decisions_redacted": redacted_decs,
                "claims_active": len([c for c in claims if c.status == "active"]),
                "claims_superseded": len(superseded_claims),
                "open_conflicts": len(open_conflicts),
                "conflicts_redacted": redacted_confs,
                "discoveries_count": len(discoveries),
                "open_actions": len(open_actions),
            },
            "memory_health": intelligence.compute_memory_health(role),
            "llm": llm.status(),
        }

    @app.get("/api/documents")
    def get_documents(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        docs, redacted = store.list_documents(role)
        return {
            "documents": [d.model_dump() for d in docs],
            "redacted_count": redacted,
        }

    @app.post("/api/documents")
    def ingest_document(payload: DocumentInput) -> dict[str, Any]:
        result = intelligence.ingest_document(payload, allow_llm_extract=True)
        return {
            "document": result["document"].model_dump(),
            "entities_extracted": result["entities_extracted"],
            "claims_extracted": [c.model_dump() for c in result["claims_extracted"]],
            "decision_extracted": result["decision_extracted"].model_dump()
            if result["decision_extracted"]
            else None,
            "actions_extracted": [a.model_dump() for a in result["actions_extracted"]],
            "evolution_events": result["evolution_events"],
            "conflicts_detected": [cf.model_dump() for cf in result["conflicts_detected"]],
        }

    @app.post("/api/query")
    def query_memory(payload: QueryRequest) -> dict[str, Any]:
        resp = retriever.query(
            question=payload.question,
            role=payload.role,
            include_superseded=payload.include_superseded,
        )
        return resp.model_dump()

    @app.get("/api/chat/config")
    def get_chat_config() -> dict[str, Any]:
        return chat_service.config_status(llm_client=llm)

    @app.get("/api/conversations")
    def list_conversations(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        return {"conversations": store.list_conversations(role=role)}

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation_detail(conversation_id: str) -> dict[str, Any]:
        conv = store.get_conversation(conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {
            "conversation": conv,
            "messages": store.list_chat_messages(conversation_id),
        }

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: str) -> dict[str, Any]:
        deleted = store.delete_conversation(conversation_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {"deleted": True, "conversation_id": conversation_id}

    @app.post("/api/chat")
    def chat_with_adaption(payload: ChatRequest) -> dict[str, Any]:
        try:
            return chat_service.send_chat(
                message=payload.message,
                conversation_id=payload.conversation_id,
                role=payload.role,
                include_superseded=payload.include_superseded,
                use_memory_context=payload.use_memory_context,
                llm_client=llm,
            )
        except AdaptionAPIError as exc:
            status = exc.status_code if 400 <= exc.status_code < 600 else 502
            raise HTTPException(status_code=status, detail=exc.message) from exc

    @app.post("/api/chat/stream")
    def stream_chat_with_adaption(payload: ChatRequest) -> StreamingResponse:
        return StreamingResponse(
            chat_service.stream_chat(
                message=payload.message,
                conversation_id=payload.conversation_id,
                role=payload.role,
                include_superseded=payload.include_superseded,
                use_memory_context=payload.use_memory_context,
                llm_client=llm,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/graph")
    def get_graph(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        nodes, edges, redacted = store.get_graph(role)
        return {
            "nodes": [n.model_dump() for n in nodes],
            "edges": [e.model_dump() for e in edges],
            "redacted_count": redacted,
        }

    @app.get("/api/graph/neighbors/{node_id:path}")
    def get_graph_neighbors(
        node_id: str,
        hops: int = Query(default=1, ge=1, le=3),
        role: UserRole = Query(default=UserRole.ENGINEERING_LEAD),
    ) -> dict[str, Any]:
        sub = store.get_neighbors(node_id=node_id, hops=hops, role=role)
        if not sub["center"]:
            raise HTTPException(status_code=404, detail="Node not found or restricted for your role")
        return {
            "center": sub["center"].model_dump(),
            "nodes": [n.model_dump() for n in sub["nodes"]],
            "edges": [e.model_dump() for e in sub["edges"]],
        }

    @app.get("/api/decisions")
    def get_decisions(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        decisions, redacted = store.list_decisions(role)
        return {
            "decisions": [d.model_dump() for d in decisions],
            "redacted_count": redacted,
        }

    @app.get("/api/evolution")
    def get_evolution(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        claims, redacted = store.list_claims(role)
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in claims:
            key = f"{c.subject} :: {c.predicate}"
            grouped[key].append(c.model_dump())

        tracks = []
        for topic, items in grouped.items():
            items.sort(key=lambda x: x["valid_from"])
            has_evolution = len(items) > 1 or any(i["status"] == "superseded" for i in items)
            tracks.append(
                {
                    "topic": topic,
                    "subject": items[0]["subject"],
                    "predicate": items[0]["predicate"],
                    "has_evolution": has_evolution,
                    "versions": items,
                }
            )
        tracks.sort(key=lambda t: (not t["has_evolution"], -len(t["versions"]), t["topic"]))
        return {
            "tracks": tracks,
            "timeline": sorted([c.model_dump() for c in claims], key=lambda x: x["valid_from"], reverse=True),
            "redacted_count": redacted,
        }

    @app.get("/api/conflicts")
    def get_conflicts(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        conflicts, redacted = store.list_conflicts(role)
        return {
            "conflicts": [c.model_dump() for c in conflicts],
            "redacted_count": redacted,
        }

    @app.post("/api/conflicts/{conflict_id}/resolve")
    def resolve_conflict(conflict_id: str, payload: ResolveConflictRequest) -> dict[str, Any]:
        updated = intelligence.resolve_conflict(
            conflict_id=conflict_id,
            resolution=payload.resolution,
            note=payload.note,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Conflict not found")
        return {"conflict": updated.model_dump()}

    @app.get("/api/discoveries")
    def get_discoveries(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        insights = intelligence.discover_insights(role)
        return {"discoveries": [i.model_dump() for i in insights]}

    @app.post("/api/discoveries/forgotten")
    def forgotten_discovery(payload: ForgottenDiscoveryRequest) -> dict[str, Any]:
        return intelligence.rediscover_forgotten_solution(
            issue=payload.issue,
            current_project=payload.current_project,
            role=payload.role,
            retriever=retriever,
        )

    @app.get("/api/analytics")
    def get_analytics(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        return intelligence.compute_knowledge_analytics(role)

    @app.get("/api/evaluate")
    def run_evaluation(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        return intelligence.run_evaluation_suite(retriever=retriever, role=role)

    @app.get("/api/actions")
    def get_actions(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        items, redacted = store.list_action_items(role)
        return {
            "actions": [a.model_dump() for a in items],
            "redacted_count": redacted,
        }

    @app.post("/api/actions/{action_id}/status")
    def update_action_status(action_id: str, payload: ActionStatusUpdate) -> dict[str, Any]:
        updated = store.update_action_status(action_id=action_id, status=payload.status)
        if not updated:
            raise HTTPException(status_code=404, detail="Action item not found")
        return {"action": updated.model_dump()}

    @app.get("/api/briefing")
    def get_briefing(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> dict[str, Any]:
        return intelligence.generate_briefing(role).model_dump()

    @app.get("/api/audit")
    def get_audit(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
        return {"logs": store.list_audit_logs(limit=limit)}

    @app.get("/api/llm/status")
    def get_llm_status() -> dict[str, Any]:
        return llm.status()

    @app.get("/api/llm/adaption/models")
    def get_adaption_models() -> dict[str, Any]:
        return llm.list_adaption_models()

    @app.post("/api/llm/test")
    def test_llm_connection() -> dict[str, Any]:
        return llm.test_connection()

    @app.get("/api/export")
    def export_report(role: UserRole = Query(default=UserRole.ENGINEERING_LEAD)) -> PlainTextResponse:
        md = intelligence.export_memory_report(role)
        return PlainTextResponse(
            content=md,
            headers={"Content-Disposition": f'attachment; filename="trace-{role.value}-report.md"'},
        )

    @app.post("/api/llm/configure")
    def configure_llm(payload: LLMConfigRequest) -> dict[str, Any]:
        return llm.configure(
            provider=payload.provider,
            adaption_api_key=payload.adaption_api_key,
            adaption_model=payload.adaption_model,
            adaption_base_url=payload.adaption_base_url,
            gemini_api_key=payload.gemini_api_key,
            openai_api_key=payload.openai_api_key,
            gemini_model=payload.gemini_model,
            openai_model=payload.openai_model,
        )

    @app.post("/api/reset")
    def reset_demo_data() -> dict[str, Any]:
        count = seed_organization_memory(intelligence, force=True)
        return {"status": "reset", "seeded_documents": count}

    # --- Authenticated Session & Document Management / AI Knowledge Library ---
    @app.get("/api/auth/users")
    def list_auth_users() -> dict[str, Any]:
        return {"users": AUTH_USERS}

    @app.post("/api/auth/session")
    def set_auth_session(payload: LibrarySessionRequest, response: Response) -> dict[str, Any]:
        uid = payload.user_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", uid):
            raise HTTPException(status_code=400, detail="Invalid user_id format")
        response.set_cookie(
            key="echo_session",
            value=_sign_user(uid),
            httponly=True,
            samesite="lax",
            max_age=86400 * 7,
        )
        return {"authenticated": True, "user_id": uid, "role": payload.role.value}

    @app.get("/api/library/overview")
    def library_overview(request: Request) -> dict[str, Any]:
        owner_id = _require_user(request)
        return {
            "owner_id": owner_id,
            "overview": store.get_library_overview(owner_id),
            "categories": store.list_categories(owner_id),
        }

    @app.get("/api/library/categories")
    def library_categories(request: Request) -> dict[str, Any]:
        owner_id = _require_user(request)
        return {"categories": store.list_categories(owner_id)}

    @app.post("/api/library/categories")
    def create_library_category(payload: LibraryCategoryCreate, request: Request) -> dict[str, Any]:
        owner_id = _require_user(request)
        cat = store.create_category(payload.name, owner_id=owner_id)
        return {"category": cat}

    @app.get("/api/library/documents")
    def list_library_documents(
        request: Request,
        search: str = Query(default=""),
        category: str = Query(default="all"),
        file_type: str = Query(default="all"),
        status: str = Query(default="all"),
        sort_by: str = Query(default="upload_desc"),
    ) -> dict[str, Any]:
        owner_id = _require_user(request)
        docs = store.list_uploaded_documents(
            owner_id,
            search=search,
            category=category,
            file_type=file_type,
            status=status,
            sort_by=sort_by,
        )
        return {"owner_id": owner_id, "documents": docs, "overview": store.get_library_overview(owner_id)}

    @app.post("/api/library/upload")
    async def upload_library_documents(
        request: Request,
        background_tasks: BackgroundTasks,
        files: list[UploadFile] = File(...),
        category: str = Form(default="Other"),
        display_title: str = Form(default=""),
        description: str = Form(default=""),
        tags: str = Form(default=""),
        async_process: bool = Form(default=False),
    ) -> dict[str, Any]:
        owner_id = _require_user(request)
        if not files:
            raise HTTPException(status_code=400, detail="No files provided.")

        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        results: list[dict[str, Any]] = []
        any_ok = False
        first_error_status = 400

        for idx, up in enumerate(files):
            fname = up.filename or f"upload_{idx+1}"
            try:
                # Stream read with size cap check
                chunks: list[bytes] = []
                total = 0
                while True:
                    block = await up.read(1024 * 512)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_UPLOAD_BYTES:
                        raise DocumentValidationError(
                            413,
                            f"File '{fname}' exceeds maximum limit of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                        )
                    chunks.append(block)
                raw = b"".join(chunks)

                custom_title = display_title.strip() if len(files) == 1 else ""
                doc_rec, job_id = doc_processor.stage_upload(
                    owner_id=owner_id,
                    filename=fname,
                    content_type=up.content_type,
                    raw=raw,
                    category=category,
                    display_title=custom_title,
                    description=description,
                    tags=tag_list,
                )
                if async_process and not IS_SERVERLESS:
                    background_tasks.add_task(doc_processor.process_document, doc_rec["id"], job_id)
                else:
                    doc_rec = doc_processor.process_document(doc_rec["id"], job_id)
                any_ok = True
                results.append({"filename": fname, "ok": True, "document": doc_rec})
            except DocumentValidationError as exc:
                first_error_status = exc.status_code
                results.append({"filename": fname, "ok": False, "error": exc.message, "status_code": exc.status_code})
            except Exception as exc:
                results.append({"filename": fname, "ok": False, "error": str(exc), "status_code": 500})
            finally:
                await up.close()

        if len(files) == 1 and not any_ok:
            raise HTTPException(status_code=first_error_status, detail=results[0]["error"])

        return {
            "owner_id": owner_id,
            "uploaded_count": sum(1 for r in results if r["ok"]),
            "failed_count": sum(1 for r in results if not r["ok"]),
            "results": results,
        }

    def _get_owned_doc_or_403(doc_id: str, actor_id: str, action: str, include_text: bool = False, include_storage_ref: bool = False) -> dict:
        doc = store.get_uploaded_document(doc_id, include_text=include_text, include_storage_ref=include_storage_ref)
        if not doc:
            raise HTTPException(status_code=404, detail="Document not found")
        if doc["owner_id"] != actor_id:
            store.log_document_access(doc_id, doc["owner_id"], actor_id, action, False, f"Unauthorized {action} blocked")
            raise HTTPException(status_code=403, detail="Access denied: you do not own this document.")
        store.log_document_access(doc_id, doc["owner_id"], actor_id, action, True, f"Authorized {action}")
        return doc

    @app.get("/api/library/documents/{doc_id}")
    def get_library_document_detail(doc_id: str, request: Request) -> dict[str, Any]:
        actor_id = _require_user(request)
        doc = _get_owned_doc_or_403(doc_id, actor_id, "view_detail", include_text=True)
        chunks = store.list_document_chunks(doc_id, owner_id=actor_id)
        jobs = store.list_document_jobs(doc_id)
        return {
            "document": doc,
            "chunks": [
                {
                    "id": c["id"],
                    "chunk_index": c["chunk_index"],
                    "page_number": c["page_number"],
                    "slide_number": c["slide_number"],
                    "sheet_name": c["sheet_name"],
                    "section_label": c["section_label"],
                    "content": c["content"],
                }
                for c in chunks
            ],
            "jobs": jobs,
        }

    @app.get("/api/library/documents/{doc_id}/preview")
    def preview_library_document(doc_id: str, request: Request):
        actor_id = _require_user(request)
        doc = _get_owned_doc_or_403(doc_id, actor_id, "preview", include_text=True, include_storage_ref=True)
        if doc["file_type"] == "pdf":
            path = doc_processor.resolve_safe_path(doc["storage_ref"])
            if not path.exists():
                raise HTTPException(status_code=404, detail="Stored PDF file not found")
            return FileResponse(
                str(path),
                media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{doc["original_filename"]}"'},
            )
        chunks = store.list_document_chunks(doc_id, owner_id=actor_id)
        return {
            "document_id": doc["id"],
            "file_type": doc["file_type"],
            "display_title": doc["display_title"],
            "extracted_text": doc.get("extracted_text", ""),
            "chunks": [
                {
                    "section_label": c["section_label"],
                    "page_number": c["page_number"],
                    "slide_number": c["slide_number"],
                    "sheet_name": c["sheet_name"],
                    "content": c["content"],
                }
                for c in chunks
            ],
        }

    @app.get("/api/library/documents/{doc_id}/download")
    def download_library_document(doc_id: str, request: Request) -> FileResponse:
        actor_id = _require_user(request)
        doc = _get_owned_doc_or_403(doc_id, actor_id, "download", include_storage_ref=True)
        path = doc_processor.resolve_safe_path(doc["storage_ref"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="Stored file not found on disk")
        return FileResponse(
            str(path),
            media_type=doc.get("mime_type") or "application/octet-stream",
            filename=doc["original_filename"],
        )

    @app.patch("/api/library/documents/{doc_id}")
    def update_library_document(doc_id: str, payload: LibraryDocumentUpdate, request: Request) -> dict[str, Any]:
        actor_id = _require_user(request)
        _get_owned_doc_or_403(doc_id, actor_id, "edit_metadata")
        if payload.category:
            store.create_category(payload.category, owner_id=actor_id)
        updated = store.update_uploaded_document_metadata(
            doc_id,
            display_title=payload.display_title,
            description=payload.description,
            category=payload.category,
            tags=payload.tags,
        )
        return {"document": updated}

    @app.post("/api/library/documents/{doc_id}/retry")
    def retry_library_document(doc_id: str, request: Request) -> dict[str, Any]:
        actor_id = _require_user(request)
        _get_owned_doc_or_403(doc_id, actor_id, "retry_processing")
        updated = doc_processor.process_document(doc_id)
        return {"document": updated}

    @app.delete("/api/library/documents/{doc_id}")
    def delete_library_document(doc_id: str, request: Request) -> dict[str, Any]:
        actor_id = _require_user(request)
        try:
            doc_processor.delete_document(doc_id, actor_id)
        except DocumentValidationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return {"deleted": True, "document_id": doc_id}

    @app.post("/api/library/ask")
    def ask_library_documents(payload: DocumentChatRequest, request: Request) -> dict[str, Any]:
        actor_id = _require_user(request)
        try:
            return doc_rag.ask_documents(
                owner_id=actor_id,
                question=payload.question,
                mode=payload.mode,
                document_id=payload.document_id,
                conversation_id=payload.conversation_id,
                role=payload.role,
                llm_client=llm,
            )
        except AdaptionAPIError as exc:
            status = exc.status_code if 400 <= exc.status_code < 600 else 502
            raise HTTPException(status_code=status, detail=exc.message) from exc

    @app.post("/api/library/ask/stream")
    def stream_ask_library_documents(payload: DocumentChatRequest, request: Request) -> StreamingResponse:
        actor_id = _require_user(request)
        return StreamingResponse(
            doc_rag.stream_ask_documents(
                owner_id=actor_id,
                question=payload.question,
                mode=payload.mode,
                document_id=payload.document_id,
                conversation_id=payload.conversation_id,
                role=payload.role,
                llm_client=llm,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


app = create_app()
