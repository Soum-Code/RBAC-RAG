import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import OperationalError
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rbac_rag.auth import Principal, current_principal
from rbac_rag.config import Settings
from rbac_rag.retrieval import insert_chunks, make_pool, search

# The largest valid upload, 100 chunks of 4,000 characters written as 12-byte JSON escapes, is just over 4.8 MB.
MAX_BODY = 5_000_000
MAX_UPLOADS = 4  # at once: an upload keeps a worker thread busy, and searches and health checks need the others
Embedder = Callable[[list[str]], list[list[float]]]
log = logging.getLogger("rbac_rag")


class TextTooLong(ValueError):
    """The model would silently ignore the end of this text."""


def no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")
    return value


Text = Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(no_nul)]
DocId = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(no_nul)]


class StrictBody(BaseModel):
    # forbid: a tenant_id or role in the body is an error, never silently ignored
    model_config = ConfigDict(extra="forbid")


class SearchRequest(StrictBody):
    query: Text
    top_k: int = Field(default=10, ge=1, le=50)


class Hit(BaseModel):
    id: int
    doc_id: str
    content: str
    min_role: int
    score: float


class SearchResponse(BaseModel):
    hits: list[Hit]


class ChunkIn(StrictBody):
    content: Text
    min_role: int = Field(strict=True, ge=1, le=4)  # strict: true must not become level 1


class DocumentRequest(StrictBody):
    doc_id: DocId
    chunks: list[ChunkIn] = Field(min_length=1, max_length=100)


class DocumentResponse(BaseModel):
    inserted: int


class LimitBody:
    """Keep an oversized body out of memory. FastAPI reads the whole body before it checks the token."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        size = 0

        async def limited() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > MAX_BODY:
                raise HTTPException(413, "request body is too large")
            return message

        await self.app(scope, limited, send)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"time": self.formatTime(record), "level": record.levelname, "event": record.getMessage()}
        entry.update(getattr(record, "fields", {}))
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def load_embedder(model_name: str) -> Embedder:
    from sentence_transformers import SentenceTransformer  # slow import, not needed by the tests

    model = SentenceTransformer(model_name, device="cpu")
    limit = model.max_seq_length or model.tokenizer.model_max_length
    lock = threading.Lock()  # the tokenizer must not be used from two threads at once

    def embed(texts: list[str]) -> list[list[float]]:
        with lock:
            tokens = model.tokenizer(texts, truncation=False, verbose=False)["input_ids"]
            if max(map(len, tokens)) > limit:
                raise TextTooLong(f"text is longer than the model's limit of {limit} tokens")
        vectors: list[list[float]] = []
        for start in range(0, len(texts), 4):  # small batches, so a search does not wait for a whole upload
            with lock:
                batch = model.encode(texts[start : start + 4], normalize_embeddings=True, show_progress_bar=False)
            vectors += batch.tolist()
            time.sleep(0.001)  # lets a waiting thread take the lock
        return vectors

    return embed


def create_app(settings: Settings | None = None, embedder: Embedder | None = None) -> FastAPI:
    config = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.embed = embedder or load_embedder(config.model_name)
        with make_pool(config.database_url.get_secret_value(), config.pool_size) as pool:
            app.state.pool = pool
            yield

    app = FastAPI(title="RBAC-RAG", version="0.1.0", lifespan=lifespan)
    app.state.settings = config
    uploads = threading.BoundedSemaphore(MAX_UPLOADS)
    app.add_middleware(LimitBody)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # The default handler echoes the input, which fails on text that is not valid Unicode.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(TextTooLong)
    async def text_too_long(request: Request, exc: TextTooLong) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(OperationalError)  # includes pool and statement timeouts
    async def database_unavailable(request: Request, exc: OperationalError) -> JSONResponse:
        log.error("database unavailable", extra={"fields": {"reason": type(exc).__name__}})
        return JSONResponse({"detail": "database unavailable"}, status_code=503)

    Caller = Annotated[Principal, Depends(current_principal)]

    @app.get("/healthz")
    def healthz(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection(timeout=2) as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.post("/v1/search")
    def search_chunks(body: SearchRequest, caller: Caller, request: Request) -> SearchResponse:
        started = time.perf_counter()
        vector = request.app.state.embed([body.query])[0]
        embedded = time.perf_counter()
        rows = search(request.app.state.pool, caller, vector, body.top_k)
        fields: dict[str, Any] = {
            "tenant_id": caller.tenant_id,
            "role_level": caller.role_level,
            "sub": caller.sub,
            "hits": len(rows),
            "embed_ms": round((embedded - started) * 1000, 2),
            "sql_ms": round((time.perf_counter() - embedded) * 1000, 2),
        }
        log.info("search", extra={"fields": fields})
        return SearchResponse(hits=[Hit(**row) for row in rows])

    @app.post("/v1/documents", status_code=201)
    def add_document(body: DocumentRequest, caller: Caller, request: Request) -> DocumentResponse:
        if any(chunk.min_role > caller.role_level for chunk in body.chunks):
            raise HTTPException(403, "min_role is above your own role level")
        if not uploads.acquire(blocking=False):
            raise HTTPException(503, "too many uploads at once, try again", headers={"Retry-After": "1"})
        try:
            vectors = request.app.state.embed([chunk.content for chunk in body.chunks])
            chunks = [(chunk.content, chunk.min_role) for chunk in body.chunks]
            inserted = insert_chunks(request.app.state.pool, caller, body.doc_id, chunks, vectors)
        finally:
            uploads.release()
        fields = {"tenant_id": caller.tenant_id, "sub": caller.sub, "inserted": inserted}
        log.info("ingest", extra={"fields": fields})
        return DocumentResponse(inserted=inserted)

    return app


def app_factory() -> FastAPI:
    """Entry point: uvicorn --factory rbac_rag.main:app_factory"""
    configure_logging()
    return create_app()
