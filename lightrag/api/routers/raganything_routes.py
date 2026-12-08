"""HTTP routes that drive RAGAnything (multimodal) on the shared LightRAG server.

RAGAnything is built once in ``create_app`` around the same ``rag`` instance the
server already serves, so documents processed here land in the same storages
(Neo4j / Milvus / KV / doc_status) as the native ``/documents`` endpoints.
"""

import asyncio
import traceback
from pathlib import Path

import aiofiles
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    UploadFile,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from lightrag.api.utils_api import get_combined_auth_dependency
from lightrag.utils import generate_track_id, logger

from ..config import global_args
from .document_routes import (
    DocumentManager,
    InsertResponse,
    get_unique_filename_in_enqueued,
    sanitize_filename,
)

router = APIRouter(prefix="/raganything", tags=["raganything"])

# RAGAnything can ingest standalone images (vision path); DocumentManager's
# extension allow-list does not include them, so we OR this in on upload.
_RAGANYTHING_IMAGE_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".tif",
    ".tiff",
    ".webp",
)


class RAGAnythingQueryRequest(BaseModel):
    query: str = Field(min_length=1, description="User question")
    mode: str = Field(default="mix", description="local/global/hybrid/naive/mix")
    vlm_enhanced: bool | None = Field(
        default=None,
        description="Force VLM-enhanced retrieval; None = auto (on if vision model set)",
    )
    chunk_top_k: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Number of text chunks to retrieve; smaller => fewer images sent "
            "to the VLM in vlm_enhanced mode."
        ),
    )


class RAGAnythingQueryResponse(BaseModel):
    answer: str


class RAGAnythingInfoResponse(BaseModel):
    enabled: bool
    parser: str
    parser_installed: bool
    vision_enabled: bool
    image_processing: bool
    max_concurrent: int


async def _process_upload_job(
    rag_anything,
    rag,
    semaphore: asyncio.Semaphore,
    file_path: Path,
    file_name: str,
    track_id: str,
) -> None:
    """Background task: parse + ingest one file, bounded by the shared semaphore.

    ``process_document_complete`` returns None on success and raises on failure
    (and already writes a FAILED doc_status row for its own doc_id). We only
    treat an exception as failure, and additionally record a FAILED row keyed by
    our ``track_id`` so ``/documents/track_status/{track_id}`` can surface it.
    """
    async with semaphore:
        logger.info(f"[raganything] start {file_name} (track_id={track_id})")
        try:
            await rag_anything.process_document_complete(
                str(file_path), file_name=file_name
            )
            # Archive the source file so a later /documents/scan does not pick it
            # up again as a plain-text document.
            try:
                enqueued_dir = file_path.parent / "__enqueued__"
                enqueued_dir.mkdir(exist_ok=True)
                unique_name = get_unique_filename_in_enqueued(enqueued_dir, file_name)
                file_path.rename(enqueued_dir / unique_name)
            except Exception as move_error:
                logger.warning(
                    f"[raganything] could not archive {file_name}: {move_error}"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[raganything] failed {file_name}: {e}")
            logger.error(traceback.format_exc())
            try:
                file_size = file_path.stat().st_size if file_path.exists() else 0
                await rag.apipeline_enqueue_error_documents(
                    [
                        {
                            "file_path": file_name,
                            "error_description": "[RAGAnything] processing failed",
                            "original_error": str(e),
                            "file_size": file_size,
                        }
                    ],
                    track_id=track_id,
                )
            except Exception:
                logger.error(traceback.format_exc())


def create_rag_anything_routes(
    rag_anything,
    doc_manager: DocumentManager,
    api_key: str | None = None,
    semaphore: asyncio.Semaphore | None = None,
):
    """Register RAGAnything endpoints; mirror create_document_routes()."""
    combined_auth = get_combined_auth_dependency(api_key)
    rag = rag_anything.lightrag
    if semaphore is None:
        semaphore = asyncio.Semaphore(
            max(1, int(getattr(global_args, "raganything_max_concurrent", 1)))
        )

    @router.post(
        "/upload", response_model=InsertResponse, dependencies=[Depends(combined_auth)]
    )
    async def upload(
        background_tasks: BackgroundTasks, file: UploadFile = File(...)
    ):
        """Upload a file for RAGAnything multimodal parsing + ingestion.

        Processing runs in the background; poll document status for progress.
        Note: on success the stored doc row carries LightRAG's internal track_id,
        so prefer filtering ``/documents/paginated`` by file_path for the final
        state. On failure a row keyed by this ``track_id`` is written.
        """
        try:
            safe_filename = sanitize_filename(file.filename, doc_manager.input_dir)
            ext = Path(safe_filename).suffix.lower()

            if ext in _RAGANYTHING_IMAGE_EXTS:
                if not (file.content_type or "").startswith("image/"):
                    raise HTTPException(
                        status_code=400,
                        detail="Image upload must have an image/* content type.",
                    )
            elif not doc_manager.is_supported_file(safe_filename):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Unsupported file type. Supported: "
                        f"{doc_manager.supported_extensions} or images "
                        f"{_RAGANYTHING_IMAGE_EXTS}"
                    ),
                )

            max_size = global_args.max_upload_size
            if max_size is not None and max_size > 0:
                file_size = getattr(file, "size", None)
                if file_size is not None and file_size > max_size:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"File too large. Maximum size: "
                            f"{max_size / 1024 / 1024:.1f}MB, uploaded: "
                            f"{file_size / 1024 / 1024:.1f}MB"
                        ),
                    )

            existing = await rag.doc_status.get_doc_by_file_path(safe_filename)
            if existing:
                return InsertResponse(
                    status="duplicated",
                    message=(
                        f"File '{safe_filename}' already exists in document storage "
                        f"(Status: {existing.get('status', 'unknown')})."
                    ),
                    track_id=existing.get("track_id") or "",
                )

            file_path = doc_manager.input_dir / safe_filename
            if file_path.exists():
                return InsertResponse(
                    status="duplicated",
                    message=(
                        f"File '{safe_filename}' already exists in the input directory."
                    ),
                    track_id="",
                )

            bytes_written = 0
            chunk_size = 1024 * 1024
            needs_cleanup = False
            async with aiofiles.open(file_path, "wb") as out_file:
                while True:
                    chunk = await file.read(chunk_size)
                    if not chunk:
                        break
                    if max_size is not None and max_size > 0:
                        bytes_written += len(chunk)
                        if bytes_written > max_size:
                            needs_cleanup = True
                            break
                    await out_file.write(chunk)

            if needs_cleanup:
                try:
                    file_path.unlink()
                except Exception as cleanup_error:
                    logger.error(
                        f"[raganything] cleanup oversized {safe_filename}: {cleanup_error}"
                    )
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"File too large. Maximum size: "
                        f"{max_size / 1024 / 1024:.1f}MB, uploaded: "
                        f"{bytes_written / 1024 / 1024:.1f}MB"
                    ),
                )

            track_id = generate_track_id("raganything")
            background_tasks.add_task(
                _process_upload_job,
                rag_anything,
                rag,
                semaphore,
                file_path,
                safe_filename,
                track_id,
            )
            return InsertResponse(
                status="success",
                message=(
                    f"File '{safe_filename}' queued for RAGAnything parsing + "
                    "ingestion. Processing continues in the background."
                ),
                track_id=track_id,
            )

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error /raganything/upload: {file.filename}: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))

    @router.post(
        "/query",
        response_model=RAGAnythingQueryResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def query(request: RAGAnythingQueryRequest):
        try:
            kwargs = {}
            if request.vlm_enhanced is not None:
                kwargs["vlm_enhanced"] = request.vlm_enhanced
            if request.chunk_top_k is not None:
                kwargs["chunk_top_k"] = request.chunk_top_k

            # The VLM-enhanced path feeds LightRAG's full RAG prompt (entities +
            # relations + chunks) plus images to a small-context local model.
            # Default QueryParam budgets (150k/150k/5M tokens) blow well past an
            # 8-16k window, so when the VLM path is active apply a tightened
            # profile. Explicit caller values still win; vlm_enhanced=False is
            # left completely untouched so plain text queries keep full context.
            vlm_active = (
                request.vlm_enhanced is not False
                and rag_anything.vision_model_func is not None
            )
            if vlm_active:
                if request.chunk_top_k is None:
                    kwargs["chunk_top_k"] = getattr(
                        global_args, "raganything_vlm_chunk_top_k", 5
                    )
                kwargs.setdefault(
                    "max_entity_tokens",
                    getattr(global_args, "raganything_vlm_max_entity_tokens", 2000),
                )
                kwargs.setdefault(
                    "max_relation_tokens",
                    getattr(global_args, "raganything_vlm_max_relation_tokens", 2000),
                )
                kwargs.setdefault(
                    "max_total_tokens",
                    getattr(global_args, "raganything_vlm_max_total_tokens", 6000),
                )

            answer = await rag_anything.aquery(
                request.query, mode=request.mode, **kwargs
            )
            return RAGAnythingQueryResponse(answer=answer)
        except Exception as e:
            logger.error(f"Error /raganything/query: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))

    @router.get(
        "/info",
        response_model=RAGAnythingInfoResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def info():
        # check_parser_installation() shells out to `mineru --version` (sync).
        installed = await run_in_threadpool(rag_anything.check_parser_installation)
        return RAGAnythingInfoResponse(
            enabled=True,
            parser=rag_anything.config.parser,
            parser_installed=bool(installed),
            vision_enabled=rag_anything.vision_model_func is not None,
            image_processing=bool(rag_anything.config.enable_image_processing),
            max_concurrent=max(
                1, int(getattr(global_args, "raganything_max_concurrent", 1))
            ),
        )

    @router.get("/ui", include_in_schema=False)
    async def ui():
        # Standalone HTML console for the RAGAnything endpoints. Served without
        # auth (the page itself is static; the JS attaches X-API-Key to calls).
        return FileResponse(
            Path(__file__).resolve().parent.parent
            / "static"
            / "raganything_ui.html"
        )

    return router


def create_raganything_unavailable_routes(reason: str, api_key: str | None = None):
    """Mount 503 stubs when RAGAnything is enabled but not importable."""
    r = APIRouter(prefix="/raganything", tags=["raganything"])
    combined_auth = get_combined_auth_dependency(api_key)

    async def _unavailable():
        raise HTTPException(
            status_code=503, detail=f"RAGAnything unavailable: {reason}"
        )

    for path, method in (("/upload", "POST"), ("/query", "POST"), ("/info", "GET")):
        r.add_api_route(
            path,
            _unavailable,
            methods=[method],
            dependencies=[Depends(combined_auth)],
        )
    return r
