"""Integration helpers to drive RAGAnything on top of a LightRAG instance.

This module lets RAGAnything reuse the project's LightRAG (same storages,
LLM and embedding functions) for multimodal document processing.

Phase 1 scope: reuse an existing LightRAG, process documents with the MinerU
parser, insert into the same LightRAG storage, and query. Vision (image)
processing is only enabled when a vision-capable model is configured via
environment variables.
"""

from __future__ import annotations

import base64
import binascii
import os
import sys
import tempfile
from functools import partial
from typing import Callable, Optional

from lightrag import LightRAG
from lightrag.utils import EmbeddingFunc, logger


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _ensure_venv_scripts_on_path() -> None:
    """Prepend the running interpreter's Scripts dir to PATH.

    RAGAnything shells out to the ``mineru`` CLI by name (parser.py), which
    relies on PATH. When launched directly (e.g. an IDE run button) the venv is
    not activated, so ``mineru`` is not on PATH. Prepending the dir that holds
    this python.exe (== where mineru.exe lives in a venv) mirrors activation.
    """
    scripts_dir = os.path.dirname(sys.executable)
    if not scripts_dir:
        return
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if os.path.normcase(scripts_dir) in {os.path.normcase(p) for p in parts if p}:
        return
    os.environ["PATH"] = scripts_dir + (os.pathsep + current if current else "")


_IMAGE_MIME_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def _detect_image_mime(header: bytes) -> str:
    for signature, mime in _IMAGE_MIME_SIGNATURES:
        if header.startswith(signature):
            return mime
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return "image/jpeg"


def _image_data_url(image_data: str) -> str:
    """Wrap a base64 image payload in a data URL with its real MIME type.

    RAGAnything passes bare base64 with no MIME, and images may be PNG/JPEG/etc,
    so a hardcoded ``image/jpeg`` would mislabel non-JPEG payloads. We sniff the
    magic bytes from the decoded header instead.
    """
    if image_data.startswith("data:"):
        return image_data
    seed = image_data[:24]
    seed += "=" * (-len(seed) % 4)
    try:
        header = base64.b64decode(seed, validate=False)
    except (ValueError, binascii.Error):
        header = b""
    return f"data:{_detect_image_mime(header)};base64,{image_data}"


def _downscale_base64(image_b64: str, max_dim: int) -> str:
    """Downscale a bare base64 image so its longest side <= max_dim.

    Best-effort: returns the input unchanged when Pillow is unavailable, the
    image already fits, or decode/encode fails. Downscaling cuts VLM prefill
    cost and VRAM on small GPUs; it does not change the token text budget.
    """
    if max_dim <= 0 or not image_b64:
        return image_b64
    try:
        import io

        from PIL import Image
    except ImportError:
        return image_b64
    try:
        raw = base64.b64decode(image_b64)
        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            if max(width, height) <= max_dim:
                return image_b64
            scale = max_dim / float(max(width, height))
            new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
            resized = img.convert("RGB").resize(new_size, Image.LANCZOS)
            out = io.BytesIO()
            resized.save(out, format="JPEG", quality=85)
        return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return image_b64


def _downscale_data_url(url: str, max_dim: int) -> str:
    """Downscale the base64 payload inside a ``data:...;base64,`` URL."""
    if not url.startswith("data:"):
        return url
    header, sep, b64 = url.partition(",")
    if not sep or ";base64" not in header:
        return url
    return f"{header},{_downscale_base64(b64, max_dim)}"


def _cap_and_downscale_messages(messages, max_images: int, max_dim: int):
    """Keep at most ``max_images`` image parts and downscale those kept.

    RAGAnything encodes every image referenced in the retrieval prompt with no
    cap or dedup, so a drawing-heavy query can ship dozens of full-resolution
    images to the VLM. Capping bounds VRAM/prefill; ``max_images <= 0`` means no
    cap. Dropped images leave their ``[VLM_IMAGE_n]`` text placeholders in the
    prompt but no image payload (harmless).
    """
    if not messages:
        return messages
    remaining = max_images if max_images and max_images > 0 else None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        kept = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                if remaining is not None and remaining <= 0:
                    continue
                if remaining is not None:
                    remaining -= 1
                image_url = part.get("image_url") or {}
                if isinstance(image_url, dict) and image_url.get("url"):
                    image_url["url"] = _downscale_data_url(image_url["url"], max_dim)
            kept.append(part)
        msg["content"] = kept
    return messages


def build_vision_model_func_from_env() -> Optional[Callable]:
    """Build a vision-capable model function if VISION_MODEL is configured.

    Returns None when no vision model is configured (image processing should
    then be disabled). The function accepts either a pre-built ``messages``
    list or a base64 ``image_data`` string, matching RAGAnything's contract.
    """
    vision_model = _env("VISION_MODEL")
    if not vision_model:
        return None

    from lightrag.llm.openai import openai_complete_if_cache

    vision_host = _env("VISION_BINDING_HOST", _env("LLM_BINDING_HOST"))
    vision_key = _env("VISION_BINDING_API_KEY", _env("LLM_BINDING_API_KEY"))

    max_images = int(_env("RAGANYTHING_VLM_MAX_IMAGES", "4"))
    max_dim = int(_env("RAGANYTHING_VLM_IMAGE_MAX_DIM", "1024"))

    async def vision_model_func(
        prompt,
        system_prompt=None,
        history_messages=None,
        image_data=None,
        messages=None,
        **kwargs,
    ):
        if messages is not None:
            messages = _cap_and_downscale_messages(messages, max_images, max_dim)
            return await openai_complete_if_cache(
                vision_model,
                "",
                system_prompt=None,
                history_messages=[],
                messages=messages,
                base_url=vision_host,
                api_key=vision_key,
                **kwargs,
            )
        if image_data:
            if image_data.startswith("data:"):
                image_data_url = _downscale_data_url(image_data, max_dim)
            else:
                image_data_url = _image_data_url(
                    _downscale_base64(image_data, max_dim)
                )
            built = []
            if system_prompt:
                built.append({"role": "system", "content": system_prompt})
            built.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": image_data_url},
                        },
                    ],
                }
            )
            return await openai_complete_if_cache(
                vision_model,
                "",
                system_prompt=None,
                history_messages=[],
                messages=built,
                base_url=vision_host,
                api_key=vision_key,
                **kwargs,
            )
        return await openai_complete_if_cache(
            vision_model,
            prompt,
            system_prompt=system_prompt,
            history_messages=history_messages or [],
            base_url=vision_host,
            api_key=vision_key,
            **kwargs,
        )

    return vision_model_func


def _default_parser_output_dir(working_dir: str) -> str:
    """Pick a parser output dir that stays under Windows MAX_PATH (260).

    MinerU repeats the file stem under the output dir
    (``<stem>_<hash>/<stem>/<method>/images/<sha256>.jpg``), so a deep
    ``working_dir`` can push the image path over 260 chars on Windows, making
    ``open()`` raise ``FileNotFoundError`` mid-parse. Use a short temp-based
    dir there; keep the ``working_dir`` location on other platforms.
    """
    if os.name == "nt":
        return os.path.join(tempfile.gettempdir(), "raganything_output")
    return os.path.join(working_dir, "raganything_output")


def build_rag_anything(
    rag: LightRAG,
    *,
    parser: str = "mineru",
    enable_image: Optional[bool] = None,
    parser_output_dir: Optional[str] = None,
):
    """Wrap an existing, ready-to-use LightRAG instance with RAGAnything.

    The LLM and embedding functions are inherited from ``rag`` so the
    embeddings stay consistent with the LightRAG index. Only the vision
    function must be supplied explicitly (RAGAnything does not inherit it).
    """
    _ensure_venv_scripts_on_path()
    from raganything import RAGAnything, RAGAnythingConfig

    working_dir = getattr(rag, "working_dir", "./rag_storage")
    vision_func = build_vision_model_func_from_env()

    if enable_image is None:
        enable_image = vision_func is not None
    elif enable_image and vision_func is None:
        logger.warning(
            "Image processing requested but VISION_MODEL is not configured; "
            "disabling image processing (text/table/equation still enabled)."
        )
        enable_image = False

    effective_parser_output_dir = parser_output_dir or _default_parser_output_dir(
        working_dir
    )
    logger.info("RAGAnything parser_output_dir: %s", effective_parser_output_dir)

    config = RAGAnythingConfig(
        working_dir=working_dir,
        parser=parser,
        parse_method="auto",
        parser_output_dir=effective_parser_output_dir,
        enable_image_processing=bool(enable_image),
        enable_table_processing=True,
        enable_equation_processing=True,
        enable_audio_processing=False,
        enable_video_processing=False,
    )

    return RAGAnything(
        lightrag=rag,
        vision_model_func=vision_func,
        config=config,
    )


def build_lightrag_from_env(working_dir: Optional[str] = None) -> LightRAG:
    """Construct a LightRAG instance mirroring the server's effective config.

    Reads the same .env variables the API server uses (LLM/EMBEDDING bindings).
    Used by standalone scripts; the caller is responsible for the async
    lifecycle (RAGAnything will initialize storages/pipeline automatically,
    or call ``await rag.initialize_storages()`` yourself).
    """
    llm_model = _env("LLM_MODEL", "gpt-4o-mini")
    llm_host = _env("LLM_BINDING_HOST")
    llm_key = _env("LLM_BINDING_API_KEY")

    from lightrag.llm.openai import openai_complete_if_cache

    async def llm_model_func(
        prompt, system_prompt=None, history_messages=None, **kwargs
    ):
        return await openai_complete_if_cache(
            llm_model,
            prompt,
            system_prompt=system_prompt,
            history_messages=history_messages or [],
            base_url=llm_host,
            api_key=llm_key,
            **kwargs,
        )

    emb_binding = _env("EMBEDDING_BINDING", "ollama")
    emb_model = _env("EMBEDDING_MODEL", "bge-m3:latest")
    emb_host = _env("EMBEDDING_BINDING_HOST", "http://localhost:11434")
    emb_key = _env("EMBEDDING_BINDING_API_KEY")
    emb_dim = int(_env("EMBEDDING_DIM", "1024"))

    if emb_binding == "ollama":
        from lightrag.llm.ollama import ollama_embed

        embedding_func = EmbeddingFunc(
            embedding_dim=emb_dim,
            max_token_size=8192,
            func=partial(ollama_embed.func, embed_model=emb_model, host=emb_host),
        )
    elif emb_binding in ("openai", "azure_openai"):
        from lightrag.llm.openai import openai_embed

        embedding_func = EmbeddingFunc(
            embedding_dim=emb_dim,
            max_token_size=8192,
            func=partial(
                openai_embed.func,
                model=emb_model,
                base_url=emb_host,
                api_key=emb_key,
            ),
        )
    else:
        raise ValueError(f"Unsupported EMBEDDING_BINDING: {emb_binding}")

    # Mirror the server's storage selection (LIGHTRAG_*_STORAGE env vars), so
    # the standalone script uses the same backends (e.g. Neo4j graph + Milvus
    # vector) that lightrag_server.py would. Defaults match the local JSON/Nano
    # setup used when those env vars are unset.
    kv_storage = _env("LIGHTRAG_KV_STORAGE", "JsonKVStorage")
    doc_status_storage = _env("LIGHTRAG_DOC_STATUS_STORAGE", "JsonDocStatusStorage")
    graph_storage = _env("LIGHTRAG_GRAPH_STORAGE", "NetworkXStorage")
    vector_storage = _env("LIGHTRAG_VECTOR_STORAGE", "NanoVectorDBStorage")
    cosine_threshold = float(_env("COSINE_THRESHOLD", "0.2"))

    return LightRAG(
        working_dir=working_dir or _env("WORKING_DIR", "./rag_storage"),
        llm_model_func=llm_model_func,
        embedding_func=embedding_func,
        kv_storage=kv_storage,
        doc_status_storage=doc_status_storage,
        graph_storage=graph_storage,
        vector_storage=vector_storage,
        vector_db_storage_cls_kwargs={
            "cosine_better_than_threshold": cosine_threshold
        },
    )
