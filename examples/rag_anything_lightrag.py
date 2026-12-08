#!/usr/bin/env python
"""Process a document with RAGAnything on top of this project's LightRAG.

Unlike ``raganything_example.py`` (a self-contained demo with hardcoded
OpenAI settings), this script reuses the LightRAG instance built from the
same ``.env`` the API server uses, so parsed content lands in the same
storages and embeddings stay consistent.

Run it through ``uv run`` so the ``.venv\\Scripts`` directory (which holds
the ``mineru`` executable) is on PATH:

    uv run python examples/rag_anything_lightrag.py --file sample.pdf \
        --query "文档讲了什么？"
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

# Add project root to import the in-tree lightrag package.
sys.path.append(str(Path(__file__).parent.parent))

from dotenv import load_dotenv

from lightrag.api.raganything_integration import (
    build_lightrag_from_env,
    build_rag_anything,
)
from lightrag.utils import logger


async def run(args) -> None:
    load_dotenv(dotenv_path=os.getenv("ENV_FILE", ".env"), override=False)

    # Point Neo4j/Milvus at the requested databases. These are read by the storage
    # classes at init time (NEO4J_DATABASE / MILVUS_DB_NAME). Process-local only,
    # so the shared .env the server reads is left untouched.
    if args.neo4j_database:
        os.environ["NEO4J_DATABASE"] = args.neo4j_database
    if args.milvus_database:
        os.environ["MILVUS_DB_NAME"] = args.milvus_database

    rag = build_lightrag_from_env(working_dir=args.working_dir)
    await rag.initialize_storages()

    # Default (None) auto-enables images when a vision model is configured.
    enable_image = False if args.no_image else (True if args.use_image else None)
    rag_anything = build_rag_anything(
        rag,
        parser=args.parser,
        enable_image=enable_image,
    )
    # RAGAnything returns False (and warns) if the parser is missing.
    if not rag_anything.check_parser_installation():
        raise RuntimeError(
            f"Parser '{args.parser}' is not installed or not on PATH. "
            "Run this script with 'uv run' so .venv/Scripts is available."
        )

    try:
        if args.file:
            logger.info(f"Processing document: {args.file}")
            await rag_anything.process_document_complete(file_path=args.file)
            logger.info("Document processed and inserted into LightRAG storage.")

        if args.query:
            # vlm_enhanced only makes sense when a vision model is configured.
            vlm_enhanced = rag_anything.vision_model_func is not None
            logger.info(f"Querying: {args.query}")
            answer = await rag_anything.aquery(
                args.query,
                mode=args.mode,
                vlm_enhanced=vlm_enhanced,
            )
            print("\n=== Answer ===")
            print(answer)
    finally:
        await rag_anything.finalize_storages()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Process a document with RAGAnything reusing this project's LightRAG."
        )
    )
    parser.add_argument(
        "--file", "-f", help="Path to the document to process (e.g. a PDF)."
    )
    parser.add_argument(
        "--query", "-q", help="Question to ask after (or instead of) processing."
    )
    parser.add_argument(
        "--working_dir",
        "-w",
        default=None,
        help="LightRAG working dir (defaults to WORKING_DIR env or ./rag_storage).",
    )
    parser.add_argument(
        "--neo4j-database",
        default="lightrag-raganything-test",
        help="Neo4j database name (used when graph storage is Neo4JStorage).",
    )
    parser.add_argument(
        "--milvus-database",
        default="light_raganything_test",
        help="Milvus database name (used when vector storage is Milvus).",
    )
    parser.add_argument(
        "--parser",
        "-p",
        default="mineru",
        help="Document parser backend (mineru/docling/paddleocr). Default: mineru.",
    )
    parser.add_argument(
        "--mode",
        "-m",
        default="hybrid",
        help="Query mode: local/global/hybrid/naive/mix. Default: hybrid.",
    )
    parser.add_argument(
        "--use-image",
        action="store_true",
        help="Force-enable image processing (needs VISION_MODEL configured).",
    )
    parser.add_argument(
        "--no-image",
        action="store_true",
        help="Disable image processing even if a vision model is configured.",
    )
    args = parser.parse_args()

    if not args.file and not args.query:
        parser.error("Provide at least one of --file or --query.")

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
