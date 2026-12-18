"""HTTP routes that drive RAGAnything (multimodal) on the shared LightRAG server.

RAGAnything is built once in ``create_app`` around the same ``rag`` instance the
server already serves, so documents processed here land in the same storages
(Neo4j / Milvus / KV / doc_status) as the native ``/documents`` endpoints.
"""

import asyncio
import json
import shutil
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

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
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from lightrag.api.utils_api import get_combined_auth_dependency
from lightrag.base import DocStatus
from lightrag.utils import compute_mdhash_id, generate_track_id, logger

from ..config import global_args
from .document_routes import (
    DocumentManager,
    InsertResponse,
    get_unique_filename_in_enqueued,
    sanitize_filename,
)

# AI: 本模块全部端点都挂在此 router 上，按用途分三组：
# AI: 1) 完整流程：/upload（上传即解析+入库）、/query、/info、/ui
# AI: 2) 仅解析：/parse、/parse/content_list、/parse/{parse_id} 及其资产下载
# AI: 3) 审核后入库：/ingest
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


# AI: 查询请求：query 必填；mode 为 LightRAG 检索模式；
# AI: vlm_enhanced / chunk_top_k 为可选覆盖项，None 表示沿用服务端默认策略。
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
    metadata_filter: dict | None = Field(
        default=None,
        description=(
            "Optional filter on filterable document metadata (source_company/"
            "product_model/doc_type/doc_version), e.g. {\"source_company\": "
            "[\"A公司\"]}."
        ),
    )

    @field_validator("metadata_filter")
    @classmethod
    def metadata_filter_check(cls, value):
        if value is None:
            return value
        from lightrag.constants import METADATA_FILTER_KEYS

        for key, raw in value.items():
            if key not in METADATA_FILTER_KEYS:
                raise ValueError(
                    f"Unsupported metadata_filter key '{key}'. "
                    f"Allowed: {', '.join(METADATA_FILTER_KEYS)}"
                )
            values = raw if isinstance(raw, list) else [raw]
            if not values or not all(
                isinstance(v, (str, int, float, bool)) for v in values
            ):
                raise ValueError(
                    f"metadata_filter['{key}'] must be a scalar or a non-empty "
                    "list of scalars"
                )
        return value


# AI: 查询响应：仅返回最终答案文本。
class RAGAnythingQueryResponse(BaseModel):
    answer: str


# AI: 能力探测响应：解析器类型与是否安装、视觉能力、图片处理、并发上限。
class RAGAnythingInfoResponse(BaseModel):
    enabled: bool
    parser: str
    parser_installed: bool
    vision_enabled: bool
    image_processing: bool
    max_concurrent: int


# AI: 解析提交响应：异步任务只回 parse_id 与初始状态，后续靠轮询。
class ParseSubmitResponse(BaseModel):
    """Returned by the parse-only submit endpoints (no ingestion)."""

    parse_id: str
    status: str


# AI: 解析轮询响应：completed 时附带完整 content_list，失败时带 error。
class ParseResultResponse(BaseModel):
    """Returned by GET /raganything/parse/{parse_id}."""

    status: str
    doc_id: str | None = None
    source_name: str | None = None
    content_list: list[dict] | None = None
    error: str | None = None


# AI: 直接提交已解析结果：跳过解析，仅把 content_list 登记为已完成任务。
class ContentListSubmitRequest(BaseModel):
    """Accept an already-parsed content_list verbatim (skip parsing)."""

    content_list: list[dict] = Field(
        min_length=1, description="Pre-parsed content_list blocks"
    )


# AI: 入库请求：content_list 与 markdown 二选一；unique_id 为业务主键，
# AI: file_source 用于引用溯源；mode 控制重复时跳过或先删后写；
# AI: extra="forbid" 拒绝未知字段，避免参数拼错被静默忽略。
class RAGAnythingIngestRequest(BaseModel):
    """Ingest reviewed content. Provide exactly one of content_list/markdown/bom."""

    content_list: list[dict] | None = Field(
        default=None, description="Reviewed content_list blocks"
    )
    markdown: str | None = Field(
        default=None,
        description="Reviewed markdown body (text-only path)",
    )
    bom: dict | None = Field(
        default=None,
        description=(
            "Structured BOM tree: {nodes[], edges[], metadata?}. "
            "Ingested via insert_custom_kg -> Neo4j (nodes with unique_id/"
            "description; edges with position preserved as graph properties)."
        ),
    )
    unique_id: str = Field(
        min_length=1, description="Business document id (e.g. drawing_no_revision)"
    )
    file_source: str = Field(
        min_length=1, description="Citation source id used for tracing"
    )
    mode: Literal["append", "replace"] = Field(
        default="append",
        description="append (skip if exists) or replace (delete old unique_id first)",
    )
    metadata: dict[str, str | int | float | bool] | None = Field(
        default=None,
        description=(
            "Optional source metadata (scalar values only), e.g. source_company/"
            "product_model/doc_type/doc_version. Merged into chunk records, graph "
            "properties and doc_status; the keys listed in METADATA_FILTER_KEYS "
            "are also searchable via query metadata_filter."
        ),
    )
    model_config = ConfigDict(extra="forbid")

    @field_validator("metadata")
    @classmethod
    def metadata_keys_not_empty(cls, value):
        if value is None:
            return value
        for key in value:
            if not isinstance(key, str) or not key.strip():
                raise ValueError("metadata keys must be non-empty strings")
        return value


# AI: 入库响应：success / duplicated / failure 三态，均带 track_id 便于追踪。
class RAGAnythingIngestResponse(BaseModel):
    status: Literal["success", "duplicated", "failure"]
    message: str
    track_id: str
    unique_id: str


# AI: 后台任务：解析并入库单个文件，受共享信号量限制并发。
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
        # AI: 信号量限制同时运行的任务数，避免 MinerU / VLM 并发争抢资源。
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
            # AI: 取消异常已在上面原样抛出；这里只处理真实失败并补充失败记录。
            logger.error(f"[raganything] failed {file_name}: {e}")
            logger.error(traceback.format_exc())
            try:
                # AI: 额外以本任务的 track_id 写一条失败记录，供 /documents/track_status 查询。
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


# --- Parse-only staging helpers -------------------------------------------
# A parse-only job writes its result under <staging_root>/<parse_id>/ and never
# touches the graph/vector stores. A later /raganything/ingest call is what
# actually inserts content, after the third party has reviewed it.

# AI: 解析任务状态机：pending -> running -> completed / failed，
# AI: 状态持久化在 <stage_dir>/status.json，进程重启后仍可轮询。
_PARSE_PENDING = "pending"
_PARSE_RUNNING = "running"
_PARSE_COMPLETED = "completed"
_PARSE_FAILED = "failed"


# AI: 计算解析暂存根目录：优先用配置项，否则落在 working_dir/parse_staging；
# AI: expanduser/resolve 统一相对路径与 ~ 写法。
def _parse_staging_root(rag) -> Path:
    configured = getattr(global_args, "raganything_parse_staging_dir", None)
    if configured:
        return Path(configured).expanduser().resolve()
    working_dir = getattr(rag, "working_dir", ".") or "."
    return (Path(working_dir) / "parse_staging").resolve()


# AI: 写状态文件：失败只记日志，不中断后台解析任务。
def _write_parse_status(stage_dir: Path, data: dict) -> None:
    try:
        (stage_dir / "status.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:
        logger.error(f"[raganything] write parse status failed {stage_dir}: {e}")


# AI: 读状态文件：不存在或解析失败均返回 None，由调用方视为任务不存在。
def _read_parse_status(stage_dir: Path) -> dict | None:
    status_path = stage_dir / "status.json"
    if not status_path.exists():
        return None
    try:
        return json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.error(f"[raganything] read parse status failed {stage_dir}: {e}")
        return None


def _relocate_images_in_content_list(content_list, stage_dir: Path):
    """Copy referenced images into <stage_dir>/images and rewrite img_path.

    Keeps the review package self-contained so the reviewer can fetch every
    image via /raganything/parse/{parse_id}/asset/... even after the parser's
    own output directory is gone.
    """
    images_dir = stage_dir / "images"
    relocated = []
    for index, item in enumerate(content_list):
        if not isinstance(item, dict):
            relocated.append(item)
            continue
        new_item = dict(item)
        img_path = new_item.get("img_path")
        if img_path:
            src = Path(str(img_path))
            if src.exists() and src.is_file():
                images_dir.mkdir(parents=True, exist_ok=True)
                # AI: 序号前缀重命名，避免不同来源的同名图片在同一目录互相覆盖。
                safe_name = f"{index:04d}_{src.name}"
                dest = images_dir / safe_name
                try:
                    # AI: 解析器输出若已在暂存目录内，避免自己复制到自己。
                    if src.resolve() != dest.resolve():
                        shutil.copy2(src, dest)
                    new_item["img_path"] = str(dest.resolve())
                    new_item["asset"] = f"images/{safe_name}"
                except Exception as e:
                    logger.warning(f"[raganything] keep image {src} failed: {e}")
            else:
                logger.warning(
                    f"[raganything] img_path not found, leaving as-is: {img_path}"
                )
        relocated.append(new_item)
    return relocated


def _prune_parse_staging(root: Path, ttl_days: int) -> None:
    """Best-effort removal of staging dirs older than ``ttl_days``."""
    if not ttl_days or ttl_days <= 0 or not root.exists():
        return
    # AI: 按目录 mtime 判断过期（86400 是一天的秒数），仅清理目录不删文件。
    cutoff = time.time() - ttl_days * 86400
    try:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            try:
                if child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                continue
    except Exception as e:
        logger.warning(f"[raganything] prune parse staging failed: {e}")


async def _process_parse_job(
    rag_anything,
    semaphore: asyncio.Semaphore,
    stage_dir: Path,
    source_path: Path,
) -> None:
    """Background task: parse a file into content_list only (NO ingestion)."""
    async with semaphore:
        logger.info(f"[raganything] parse start {source_path} -> {stage_dir.name}")
        existing = _read_parse_status(stage_dir) or {}
        existing["status"] = _PARSE_RUNNING
        _write_parse_status(stage_dir, existing)
        try:
            # AI: 先确保底层 LightRAG（存储/embedding）初始化成功，否则解析产物无法后续入库。
            init = await rag_anything._ensure_lightrag_initialized()
            if not init or not init.get("success"):
                raise RuntimeError((init or {}).get("error", "RAGAnything init failed"))

            # AI: 仅解析不入库：解析器原始产物写入 stage_dir/mineru_output，图片随后重定位。
            content_list, doc_id = await rag_anything.parse_document(
                str(source_path), output_dir=str(stage_dir / "mineru_output")
            )
            content_list = _relocate_images_in_content_list(content_list, stage_dir)
            (stage_dir / "content_list.json").write_text(
                json.dumps(content_list, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _write_parse_status(
                stage_dir,
                {
                    "status": _PARSE_COMPLETED,
                    "doc_id": doc_id,
                    "source_name": source_path.name,
                    "created_at": existing.get("created_at", time.time()),
                },
            )
            logger.info(
                f"[raganything] parse completed {stage_dir.name}: "
                f"{len(content_list)} blocks (not ingested)"
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[raganything] parse failed {stage_dir.name}: {e}")
            logger.error(traceback.format_exc())
            _write_parse_status(
                stage_dir,
                {
                    "status": _PARSE_FAILED,
                    "error": str(e),
                    "source_name": source_path.name,
                    "created_at": existing.get("created_at", time.time()),
                },
            )


# AI: 有效 metadata：bom.metadata 打底，请求顶层 metadata 覆盖（仅标量值）。
def _effective_metadata(request: RAGAnythingIngestRequest) -> dict:
    merged: dict = {}
    if isinstance(request.bom, dict):
        bom_meta = request.bom.get("metadata")
        if isinstance(bom_meta, dict):
            merged.update(
                {
                    k: v
                    for k, v in bom_meta.items()
                    if isinstance(v, (str, int, float, bool))
                }
            )
    if request.metadata:
        merged.update(request.metadata)
    return merged


# AI: 把入库 metadata 合并进 doc_status 行（管线中途会重置 metadata 字段，终态统一回写）。
async def _set_doc_status_metadata(rag, doc_id: str, metadata: dict) -> None:
    if not metadata:
        return
    try:
        row = await rag.doc_status.get_by_id(doc_id)
        if not row:
            return
        current = row.get("metadata") if isinstance(row, dict) else None
        merged = dict(current) if isinstance(current, dict) else {}
        merged.update(metadata)
        updated = {**row, "metadata": merged}
        updated.pop("_id", None)
        await rag.doc_status.upsert({doc_id: updated})
    except Exception as e:
        logger.warning(f"[raganything] set doc_status metadata failed {doc_id}: {e}")


# AI: content_list 路径无法把 metadata 传进第三方 insert_content_list，
# AI: 入库完成后回写 chunk 记录（KV + chunks_vdb）。
async def _attach_doc_metadata(rag, doc_id: str, metadata: dict) -> None:
    if not metadata:
        return
    try:
        row = await rag.doc_status.get_by_id(doc_id)
        chunk_ids = list((row or {}).get("chunks_list") or [])
        if not chunk_ids:
            return
        records = await rag.text_chunks.get_by_ids(chunk_ids)
        updated: dict[str, dict] = {}
        for chunk_id, record in zip(chunk_ids, records):
            if not record:
                continue
            entry = {k: v for k, v in record.items() if k != "_id"}
            entry.update(metadata)
            updated[chunk_id] = entry
        if updated:
            await rag.text_chunks.upsert(updated)
            await rag.chunks_vdb.upsert(updated)
    except Exception as e:
        logger.warning(f"[raganything] attach metadata failed {doc_id}: {e}")


# AI: 入库任务（content_list 路径）：审核过的结构化块交给 RAGAnything 写入图/向量库。
async def _ingest_content_list_job(
    rag_anything,
    rag,
    content_list,
    file_source: str,
    doc_id: str,
    track_id: str,
    metadata: dict | None = None,
) -> None:
    try:
        logger.info(
            f"[raganything] ingest content_list doc_id={doc_id} track_id={track_id}"
        )
        await rag_anything.insert_content_list(
            content_list, file_path=file_source, doc_id=doc_id
        )
        await _attach_doc_metadata(rag, doc_id, metadata or {})
        await _set_doc_status_metadata(rag, doc_id, metadata or {})
        logger.info(f"[raganything] ingest content_list done doc_id={doc_id}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(
            f"[raganything] ingest content_list failed doc_id={doc_id}: {e}"
        )
        logger.error(traceback.format_exc())


# AI: 入库任务（markdown 路径）：纯文本走 LightRAG.ainsert。
async def _ingest_markdown_job(
    rag,
    markdown: str,
    file_source: str,
    doc_id: str,
    track_id: str,
    metadata: dict | None = None,
) -> None:
    try:
        logger.info(
            f"[raganything] ingest markdown doc_id={doc_id} track_id={track_id}"
        )
        await rag.ainsert(
            input=markdown,
            ids=doc_id,
            file_paths=file_source,
            metadata=metadata or None,
        )
        await _set_doc_status_metadata(rag, doc_id, metadata or {})
        logger.info(f"[raganything] ingest markdown done doc_id={doc_id}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"[raganything] ingest markdown failed doc_id={doc_id}: {e}")
        logger.error(traceback.format_exc())


# AI: BOM 树（nodes/edges/metadata）-> insert_custom_kg 所需的 custom_kg。
# AI: 每个节点落一个 chunk 保证溯源；entity/relation 的 source_id 指向唯一 chunk。
def _bom_to_custom_kg(
    bom: dict, doc_id: str, file_source: str, metadata: dict | None = None
) -> tuple[dict, list[str], list[str], list[list[str]], str, int]:
    nodes = list(bom.get("nodes") or [])
    edges = bom.get("edges") or []
    if not nodes:
        raise ValueError("bom.nodes must be a non-empty list")

    node_by_id: dict[str, dict] = {str(n["unique_id"]): n for n in nodes}

    # AI: metadata 的标量键（source_company / product_model 等）合并进
    # AI: chunk / entity / relationship，供图属性与 Milvus 过滤使用。
    meta_scalars = {
        k: v
        for k, v in (metadata or {}).items()
        if isinstance(v, (str, int, float, bool))
    }
    chunk_meta = {
        k: v
        for k, v in meta_scalars.items()
        if k
        not in {"content", "source_id", "chunk_order_index", "file_path", "full_doc_id"}
    }
    entity_meta = {
        k: v
        for k, v in meta_scalars.items()
        if k
        not in {"entity_name", "entity_type", "description", "source_id", "file_path"}
    }
    relation_meta = {
        k: v
        for k, v in meta_scalars.items()
        if k
        not in {
            "src_id",
            "tgt_id",
            "description",
            "keywords",
            "weight",
            "source_id",
            "file_path",
            "position",
        }
    }

    chunks: list[dict] = []
    entities: list[dict] = []
    chunk_ids: list[str] = []
    entity_names: list[str] = []
    summary_parts: list[str] = []

    for idx, node in enumerate(nodes):
        node_id = str(node["unique_id"])
        desc = str(node.get("description") or node_id)
        ntype = str(node.get("type", "UNKNOWN"))
        attrs = node.get("attrs") or {}
        attrs_text = json.dumps(attrs, ensure_ascii=False) if attrs else ""
        # 用 doc_id 前缀保证不同文档的同名节点 chunk_id 不冲突（删除按块生效）。
        content = f"[{doc_id}] {node_id} {desc} ({ntype}) {attrs_text}".strip()

        chunks.append(
            {
                "content": content,
                "source_id": node_id,
                "chunk_order_index": idx,
                "file_path": file_source,
                **chunk_meta,
            }
        )
        chunk_ids.append(compute_mdhash_id(content, prefix="chunk-"))
        summary_parts.append(content)

        entity = {
            "entity_name": node_id,
            "entity_type": ntype,
            "description": f"{desc} {attrs_text}".strip(),
            "source_id": node_id,
            "file_path": file_source,
        }
        entity.update(entity_meta)
        entities.append(entity)
        entity_names.append(node_id)

    relationships: list[dict] = []
    relation_pairs: list[list[str]] = []
    for edge in edges:
        # AI: 关系方向为 子 BELONGS_TO 父（src=子节点，tgt=父节点）。
        child = str(edge["src_id"])
        parent = str(edge["tgt_id"])
        # AI: 关系名取 edge.relation，缺省为 BELONGS_TO。
        relation = str(edge.get("relation") or "BELONGS_TO")
        source_ref = (
            child
            if child in node_by_id
            else (parent if parent in node_by_id else "UNKNOWN")
        )
        rel = {
            "src_id": child,
            "tgt_id": parent,
            "description": relation,
            "keywords": relation,
            "weight": 1.0,
            "source_id": source_ref,
            "file_path": file_source,
        }
        # AI: position 原样透传，由 insert_custom_kg 落到图边属性。
        if edge.get("position") is not None:
            rel["position"] = edge["position"]
        rel.update(relation_meta)
        relationships.append(rel)
        relation_pairs.append([child, parent])

    custom_kg = {
        "chunks": chunks,
        "entities": entities,
        "relationships": relationships,
    }
    summary = "\n".join(summary_parts)
    return custom_kg, chunk_ids, entity_names, relation_pairs, summary, len(summary)


# AI: 入库任务（bom 路径）：结构化 BOM 走 insert_custom_kg；再补登记
# doc_status/full_entities/full_relations，使 append 查重与 replace 覆盖生效。
async def _ingest_bom_job(
    rag,
    bom: dict,
    doc_id: str,
    file_source: str,
    track_id: str,
    metadata: dict | None = None,
) -> None:
    try:
        (
            custom_kg,
            chunk_ids,
            entity_names,
            relation_pairs,
            summary,
            summary_len,
        ) = _bom_to_custom_kg(bom, doc_id, file_source, metadata)
        logger.info(
            f"[raganything] ingest bom doc_id={doc_id} track_id={track_id} "
            f"nodes={len(entity_names)} edges={len(relation_pairs)}"
        )
        await rag.ainsert_custom_kg(custom_kg, full_doc_id=doc_id)

        now_iso = datetime.now(timezone.utc).isoformat()
        await rag.doc_status.upsert(
            {
                doc_id: {
                    "status": DocStatus.PROCESSED,
                    "chunks_list": chunk_ids,
                    "chunks_count": len(chunk_ids),
                    "content_summary": summary,
                    "content_length": summary_len,
                    "file_path": file_source,
                    "track_id": track_id,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "metadata": dict(metadata or {}),
                }
            }
        )
        if entity_names:
            await rag.full_entities.upsert(
                {
                    doc_id: {
                        "entity_names": entity_names,
                        "count": len(entity_names),
                    }
                }
            )
        if relation_pairs:
            await rag.full_relations.upsert(
                {
                    doc_id: {
                        "relation_pairs": relation_pairs,
                        "count": len(relation_pairs),
                    }
                }
            )
        logger.info(f"[raganything] ingest bom done doc_id={doc_id}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"[raganything] ingest bom failed doc_id={doc_id}: {e}")
        logger.error(traceback.format_exc())


def create_rag_anything_routes(
    rag_anything,
    doc_manager: DocumentManager,
    api_key: str | None = None,
    semaphore: asyncio.Semaphore | None = None,
):
    """Register RAGAnything endpoints; mirror create_document_routes()."""
    combined_auth = get_combined_auth_dependency(api_key)
    # AI: 复用 RAGAnything 内部的 LightRAG 实例，与 /documents 端点共享同一套存储。
    rag = rag_anything.lightrag
    # AI: 未注入信号量时按 raganything_max_concurrent 创建，至少为 1。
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
            # AI: 清洗文件名，去掉路径分隔符与危险字符，防止目录穿越。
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
                # AI: 第一道大小校验：客户端提供 size 时先行拦截，超限直接 413。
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

            # AI: 幂等检查一：doc_status 中已有同名 file_path 视为重复提交。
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

            # AI: 幂等检查二：输入目录已存在同名文件也返回 duplicated。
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
            # AI: 第二道大小校验：按 1MB 分块流式落盘并累计字节数，避免整文件读入内存；
            # AI: 超限即停止并标记 needs_cleanup。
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
                    # AI: 超限时删除半截文件，防止被后续 /documents/scan 当作正常文档。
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

            # AI: 生成 raganything 前缀的 track_id，并把解析+入库交给后台任务执行。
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
            # AI: 只透传调用方显式给出的覆盖项，未给则让服务端默认策略生效。
            kwargs = {}
            if request.vlm_enhanced is not None:
                kwargs["vlm_enhanced"] = request.vlm_enhanced
            if request.chunk_top_k is not None:
                kwargs["chunk_top_k"] = request.chunk_top_k
            if request.metadata_filter:
                kwargs["metadata_filter"] = request.metadata_filter

            # The VLM-enhanced path feeds LightRAG's full RAG prompt (entities +
            # relations + chunks) plus images to a small-context local model.
            # Default QueryParam budgets (150k/150k/5M tokens) blow well past an
            # 8-16k window, so when the VLM path is active apply a tightened
            # profile. Explicit caller values still win; vlm_enhanced=False is
            # left completely untouched so plain text queries keep full context.
            # AI: 判定是否真正走 VLM 增强：显式 False 关闭；未指定时看是否配置了视觉模型。
            vlm_active = (
                request.vlm_enhanced is not False
                and rag_anything.vision_model_func is not None
            )
            # AI: VLM 生效时收紧实体/关系/总量 token 预算，避免小上下文模型溢出；
            # AI: setdefault 保证调用方显式传值优先。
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
        # AI: 该检查会起子进程同步执行，放入线程池以免阻塞事件循环。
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

    # AI: 静态 HTML 控制台；include_in_schema=False 表示不写入 OpenAPI 文档。
    @router.get("/ui", include_in_schema=False)
    async def ui():
        # Standalone HTML console for the RAGAnything endpoints. Served without
        # auth (the page itself is static; the JS attaches X-API-Key to calls).
        return FileResponse(
            Path(__file__).resolve().parent.parent
            / "static"
            / "raganything_ui.html"
        )

    # --- 仅解析接口（只解析，不入库）--------------------------------------
    # 第三方调用这组接口，拿到完整的 content_list 供人工审核。
    # 此处不写入图/向量存储；审核通过后才由 /raganything/ingest 执行入库。

    # AI: 解析接口的文件类型校验，规则与 /upload 一致：图片看 MIME，其它看白名单。
    def _validate_parse_filename(safe_filename: str, content_type: str | None) -> None:
        ext = Path(safe_filename).suffix.lower()
        if ext in _RAGANYTHING_IMAGE_EXTS:
            if not (content_type or "").startswith("image/"):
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

    @router.post(
        "/parse",
        response_model=ParseSubmitResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def parse_upload(
        background_tasks: BackgroundTasks, file: UploadFile = File(...)
    ):
        """仅上传文件用于解析；返回 parse_id 供轮询。

        解析器会生成完整的 content_list，写入暂存目录。
        不会向图存储/向量存储写入任何内容。
        """
        try:
            root = _parse_staging_root(rag)
            root.mkdir(parents=True, exist_ok=True)

            parse_id = generate_track_id("parse")
            stage_dir = root / parse_id
            # AI: 每个解析任务独立目录 <root>/<parse_id>/：source/ 放原件，
            # AI: images/ 放重定位图片，mineru_output/ 放解析器原始产物。
            source_dir = stage_dir / "source"
            source_dir.mkdir(parents=True, exist_ok=True)

            safe_filename = sanitize_filename(file.filename, source_dir)
            _validate_parse_filename(safe_filename, file.content_type)

            source_path = source_dir / safe_filename
            max_size = global_args.max_upload_size
            bytes_written = 0
            chunk_size = 1024 * 1024
            needs_cleanup = False
            async with aiofiles.open(source_path, "wb") as out_file:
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
                # AI: 超限时整目录删除：任务尚未登记状态，无需保留任何残留。
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"File too large. Maximum size: "
                        f"{max_size / 1024 / 1024:.1f}MB, uploaded: "
                        f"{bytes_written / 1024 / 1024:.1f}MB"
                    ),
                )

            _write_parse_status(
                stage_dir,
                {
                    # AI: 先落 pending 再排队，保证调用方拿到 parse_id 后立即可轮询。
                    "status": _PARSE_PENDING,
                    "source_name": safe_filename,
                    "created_at": time.time(),
                },
            )
            background_tasks.add_task(
                _process_parse_job, rag_anything, semaphore, stage_dir, source_path
            )
            return ParseSubmitResponse(parse_id=parse_id, status=_PARSE_PENDING)

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error /raganything/parse: {file.filename}: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))

    # AI: 不做解析，直接把外部结果落盘并登记为 completed，后续统一走 /ingest。
    @router.post(
        "/parse/content_list",
        response_model=ParseSubmitResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def parse_content_list_submit(request: ContentListSubmitRequest):
        """把外部已解析好的 content_list 原样接收，登记为已完成的任务。

        当调用方已在别处产出可信的 content_list 时，可借此跳过重复解析。
        内容原样存储（不做入库）。
        """
        try:
            root = _parse_staging_root(rag)
            root.mkdir(parents=True, exist_ok=True)
            parse_id = generate_track_id("parse")
            stage_dir = root / parse_id
            stage_dir.mkdir(parents=True, exist_ok=True)
            (stage_dir / "content_list.json").write_text(
                json.dumps(request.content_list, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            _write_parse_status(
                stage_dir,
                {
                    "status": _PARSE_COMPLETED,
                    "source_name": None,
                    "created_at": time.time(),
                },
            )
            return ParseSubmitResponse(parse_id=parse_id, status=_PARSE_COMPLETED)
        except Exception as e:
            logger.error(f"Error /raganything/parse/content_list: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))

    @router.get(
        "/parse/{parse_id}",
        response_model=ParseResultResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def get_parse(parse_id: str):
        """轮询解析任务；完成时返回完整的 content_list。"""
        root = _parse_staging_root(rag)
        stage_dir = (root / parse_id).resolve()
        # AI: 目录穿越防护：parse_id 含 ../ 时解析结果会跳出 root，直接视为不存在。
        if not stage_dir.is_relative_to(root):
            raise HTTPException(status_code=404, detail="Parse job not found")
        status_data = _read_parse_status(stage_dir)
        if status_data is None:
            raise HTTPException(status_code=404, detail="Parse job not found")

        status = status_data.get("status")
        content_list = None
        if status == _PARSE_COMPLETED:
            # AI: 仅 completed 才回读 content_list；读失败只记日志并返回 None。
            cl_path = stage_dir / "content_list.json"
            if cl_path.exists():
                try:
                    content_list = json.loads(cl_path.read_text(encoding="utf-8"))
                except Exception as e:
                    logger.error(
                        f"[raganything] read content_list failed {parse_id}: {e}"
                    )
        return ParseResultResponse(
            status=status,
            doc_id=status_data.get("doc_id"),
            source_name=status_data.get("source_name"),
            content_list=content_list,
            error=status_data.get("error"),
        )

    @router.get(
        "/parse/{parse_id}/asset/{asset_path:path}",
        dependencies=[Depends(combined_auth)],
    )
    async def get_parse_asset(parse_id: str, asset_path: str):
        """从解析暂存任务目录返回解析产物（如图片）。"""
        root = _parse_staging_root(rag)
        stage_dir = (root / parse_id).resolve()
        if not stage_dir.is_relative_to(root):
            raise HTTPException(status_code=404, detail="Parse job not found")
        # AI: 同样做穿越防护，并要求目标必须是已存在的普通文件。
        target = (stage_dir / asset_path).resolve()
        if not target.is_relative_to(stage_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        return FileResponse(target)

    # --- 入库接口（第三方审核通过后）--------------------------------------

    @router.post(
        "/ingest",
        response_model=RAGAnythingIngestResponse,
        dependencies=[Depends(combined_auth)],
    )
    async def ingest(
        background_tasks: BackgroundTasks, request: RAGAnythingIngestRequest
    ):
        """把审核后的内容写入 LightRAG（图存储 + 向量存储）。

        接受 ``content_list`` / ``markdown`` / ``bom``（三者只能给一个）。关联使用
        调用方的业务 ``unique_id``，而不是解析返回的内容哈希 id（审核过程中内容一旦被
        编辑，该哈希 id 就会变化）。``bom`` 为结构化 BOM 树，经 ``insert_custom_kg``
        写入原生图（节点 + 带 position 的边）。
        """
        try:
            # AI: 三选一校验：content_list / markdown / bom 必须恰好给一个。
            has_content_list = request.content_list is not None
            has_markdown = bool(request.markdown and request.markdown.strip())
            has_bom = request.bom is not None
            if sum([has_content_list, has_markdown, has_bom]) != 1:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Provide exactly one of 'content_list', 'markdown', "
                        "or 'bom'."
                    ),
                )

            # AI: 双路查重：按业务 unique_id 查一次，按引用来源 file_source 再查一次。
            unique_id = request.unique_id
            existing = await rag.doc_status.get_by_id(unique_id)
            existing_by_path = None
            try:
                existing_by_path = await rag.doc_status.get_doc_by_file_path(
                    request.file_source
                )
            except Exception:
                existing_by_path = None

            if request.mode == "append" and (existing or existing_by_path):
                found = existing or existing_by_path or {}
                return RAGAnythingIngestResponse(
                    status="duplicated",
                    message=(
                        f"Document '{unique_id}' already exists "
                        f"(status: {found.get('status', 'unknown')}). "
                        "Use mode='replace' to overwrite."
                    ),
                    track_id=found.get("track_id") or "",
                    unique_id=unique_id,
                )

            # AI: replace 语义：先删旧文档再入库，避免同一 unique_id 出现重复块。
            if request.mode == "replace" and existing:
                logger.info(f"[raganything] replace: deleting existing {unique_id}")
                await rag.adelete_by_doc_id(unique_id)

            try:
                # AI: 借入库时机做一次暂存目录清理（TTL 默认 7 天），失败不影响主流程。
                ttl = int(
                    getattr(global_args, "raganything_parse_staging_ttl_days", 7) or 0
                )
                _prune_parse_staging(_parse_staging_root(rag), ttl)
            except Exception as prune_error:
                logger.warning(f"[raganything] staging prune skipped: {prune_error}")

            track_id = generate_track_id("raganything")
            # AI: 有效 metadata：bom.metadata 打底 + 请求顶层 metadata 覆盖。
            metadata = _effective_metadata(request)
            # AI: 按入参类型选择后台任务：结构化 BOM 走 insert_custom_kg，
            # 结构化块走 RAGAnything，纯文本直接走 LightRAG。
            if has_content_list:
                background_tasks.add_task(
                    _ingest_content_list_job,
                    rag_anything,
                    rag,
                    request.content_list,
                    request.file_source,
                    unique_id,
                    track_id,
                    metadata,
                )
            elif has_bom:
                background_tasks.add_task(
                    _ingest_bom_job,
                    rag,
                    request.bom,
                    unique_id,
                    request.file_source,
                    track_id,
                    metadata,
                )
            else:
                background_tasks.add_task(
                    _ingest_markdown_job,
                    rag,
                    request.markdown,
                    request.file_source,
                    unique_id,
                    track_id,
                    metadata,
                )

            return RAGAnythingIngestResponse(
                status="success",
                message=(
                    f"Document '{unique_id}' queued for ingestion. "
                    "Processing continues in the background."
                ),
                track_id=track_id,
                unique_id=unique_id,
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error /raganything/ingest: {e}")
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=str(e))

    return router


def create_raganything_unavailable_routes(reason: str, api_key: str | None = None):
    """Mount 503 stubs when RAGAnything is enabled but not importable."""
    # AI: 依赖缺失时仍注册同名路由并返回 503 而不是 404，
    # AI: 让调用方明确知道功能被禁用。
    r = APIRouter(prefix="/raganything", tags=["raganything"])
    combined_auth = get_combined_auth_dependency(api_key)

    # AI: 统一的 503 处理器，detail 中携带不可用原因。
    async def _unavailable():
        raise HTTPException(
            status_code=503, detail=f"RAGAnything unavailable: {reason}"
        )

    # AI: 仅覆盖主流程三个端点；解析/入库接口在依赖缺失时本就不会挂载。
    for path, method in (("/upload", "POST"), ("/query", "POST"), ("/info", "GET")):
        r.add_api_route(
            path,
            _unavailable,
            methods=[method],
            dependencies=[Depends(combined_auth)],
        )
    return r