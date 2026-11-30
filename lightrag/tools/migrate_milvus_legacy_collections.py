#!/usr/bin/env python3
"""
Migrate legacy Milvus collections to the schema expected by current LightRAG code,
while preserving the existing vectors (no re-embedding, no LLM calls).

Legacy collections (created by older LightRAG versions) have
``enable_dynamic_field=False`` and no ``source_id`` / ``content`` columns. Current
code creates collections with ``enable_dynamic_field=True`` and requests
``source_id`` / ``content`` as dynamic fields, so queries fail with
``field source_id not exist`` and upserts into legacy collections would fail too.

For every collection the tool:
  1. creates a temp collection with the current schema (same declared columns,
     same vector dimension, dynamic fields enabled, HNSW/COSINE index from env)
  2. copies every row (id, vector, created_at and the declared metadata columns)
  3. backfills the missing dynamic fields:
       entities      <- Neo4j node description / source_id
       relationships <- Neo4j DIRECTED edge keywords / description / source_id
       chunks        <- rag_storage/kv_store_text_chunks.json content
  4. verifies the row count, then renames
       <name> -> <name>_legacy_<date>
       <temp> -> <name>
     and leaves the legacy collection behind as a backup.

Collections are processed in this order: chunks, relationships, entities.

Usage (run from the repository root, next to .env):
    python -m lightrag.tools.migrate_milvus_legacy_collections --dry-run
    python -m lightrag.tools.migrate_milvus_legacy_collections --collections chunks --yes
    python -m lightrag.tools.migrate_milvus_legacy_collections --yes
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime
from typing import Any, Optional

from dotenv import load_dotenv

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from lightrag.constants import DEFAULT_MAX_FILE_PATH_LENGTH
from lightrag.kg.milvus_impl import MilvusIndexConfig
from neo4j import GraphDatabase
from pymilvus import CollectionSchema, DataType, FieldSchema, MilvusClient

load_dotenv(".env", override=False)
load_dotenv("../.env", override=False)

logger = logging.getLogger("lightrag.migrate_milvus")

DEFAULT_COLLECTIONS = ["chunks", "relationships", "entities"]
DEFAULT_BATCH_SIZE = 500
DEFAULT_CHUNKS_KV = os.path.join("rag_storage", "kv_store_text_chunks.json")

# Dynamic (non-declared) fields the current code reads back from each collection.
DYNAMIC_FIELDS = {
    "entities": ["source_id", "content"],
    "relationships": ["source_id", "content"],
    "chunks": ["content"],
}

# Declared metadata columns per namespace (besides id / vector / created_at).
DECLARED_COLUMNS = {
    "entities": ["entity_name", "file_path"],
    "relationships": ["src_id", "tgt_id", "file_path"],
    "chunks": ["full_doc_id", "file_path"],
}

# Scalar (INVERTED) indexes created by the current code.
SCALAR_INDEX_FIELDS = {
    "entities": ["entity_name"],
    "relationships": ["src_id", "tgt_id"],
    "chunks": ["full_doc_id"],
}


class MigrationError(Exception):
    """Raised when a migration step cannot safely continue."""


def _varchar(name: str, max_length: int, nullable: bool = True) -> FieldSchema:
    return FieldSchema(
        name=name,
        dtype=DataType.VARCHAR,
        max_length=max_length,
        nullable=nullable,
    )


def build_schema(namespace: str, dimension: int) -> CollectionSchema:
    """Build the current-code schema for the given namespace."""
    fields = [
        FieldSchema(
            name="id", dtype=DataType.VARCHAR, max_length=64, is_primary=True
        ),
        FieldSchema(name="vector", dtype=DataType.FLOAT_VECTOR, dim=dimension),
        FieldSchema(name="created_at", dtype=DataType.INT64),
    ]

    if namespace == "entities":
        fields += [
            _varchar("entity_name", 512),
            _varchar("file_path", DEFAULT_MAX_FILE_PATH_LENGTH),
        ]
        description = "LightRAG entities vector storage"
    elif namespace == "relationships":
        fields += [
            _varchar("src_id", 512),
            _varchar("tgt_id", 512),
            _varchar("file_path", DEFAULT_MAX_FILE_PATH_LENGTH),
        ]
        description = "LightRAG relationships vector storage"
    elif namespace == "chunks":
        fields += [
            _varchar("full_doc_id", 64),
            _varchar("file_path", DEFAULT_MAX_FILE_PATH_LENGTH),
        ]
        description = "LightRAG chunks vector storage"
    else:
        raise MigrationError(f"Unknown namespace: {namespace}")

    # Dynamic fields are required: source_id/content are written and read
    # without being declared in the schema.
    return CollectionSchema(
        fields=fields, description=description, enable_dynamic_field=True
    )


def resolve_collection_name(namespace: str, workspace: str) -> str:
    """Mirror MilvusVectorDBStorage.final_namespace naming."""
    effective = os.environ.get("MILVUS_WORKSPACE", "").strip() or workspace or ""
    return f"{effective}_{namespace}" if effective else namespace


def resolve_neo4j_label(workspace: str) -> str:
    """Mirror Neo4JStorage._get_workspace_label (backtick-safe)."""
    effective = (
        os.environ.get("NEO4J_WORKSPACE", "").strip() or workspace or ""
    )
    return effective.replace("`", "``") if effective else "base"


def build_milvus_client(args: argparse.Namespace) -> MilvusClient:
    kwargs: dict[str, Any] = {"uri": args.milvus_uri}
    user = os.environ.get("MILVUS_USER")
    password = os.environ.get("MILVUS_PASSWORD")
    token = os.environ.get("MILVUS_TOKEN")
    if user:
        kwargs["user"] = user
    if password:
        kwargs["password"] = password
    if token:
        kwargs["token"] = token
    if args.milvus_db:
        kwargs["db_name"] = args.milvus_db
    return MilvusClient(**kwargs)


class Neo4jBackfiller:
    """Batch lookups of entity/relationship metadata from Neo4j.

    Neo4j entity_id values are frequently of the form "<id>|<display name>",
    so matching uses an exact match with a prefix fallback.
    """

    def __init__(
        self,
        uri: str,
        user: str,
        password: str,
        database: Optional[str],
        label: str,
        batch_size: int,
    ):
        self._driver = GraphDatabase.driver(uri, auth=(user, password))
        self._database = database or None
        self._label = label
        self._batch_size = batch_size
        self._entity_cache: dict[str, Optional[dict]] = {}
        self._rel_cache: dict[tuple[str, str], Optional[dict]] = {}

    def close(self):
        self._driver.close()

    def _run(self, cypher: str, **params) -> list[dict]:
        with self._driver.session(database=self._database) as session:
            return session.run(cypher, **params).data()

    def entity_count(self) -> int:
        rows = self._run(f"MATCH (n:`{self._label}`) RETURN count(n) AS c")
        return rows[0]["c"] if rows else 0

    def fetch_entities(self, names: list[str]) -> dict[str, Optional[dict]]:
        names = [n for n in names if n]
        result: dict[str, Optional[dict]] = {}
        for start in range(0, len(names), self._batch_size):
            chunk = names[start : start + self._batch_size]
            rows = self._run(
                f"""
                UNWIND $names AS x
                MATCH (n:`{self._label}`)
                WHERE n.entity_id = x
                   OR (size(x) >= 8 AND n.entity_id STARTS WITH x + '|')
                WITH x, n
                ORDER BY size(n.entity_id) ASC, id(n) ASC
                WITH x, collect(n)[0] AS n
                RETURN x AS name, n.description AS description,
                       n.source_id AS source_id, n.file_path AS file_path
                """,
                names=chunk,
            )
            found = {r["name"]: r for r in rows}
            for name in chunk:
                result[name] = found.get(name)
        return result

    def fetch_relationships(
        self, pairs: list[tuple[str, str]]
    ) -> dict[tuple[str, str], Optional[dict]]:
        pairs = [p for p in pairs if p[0] and p[1]]
        result: dict[tuple[str, str], Optional[dict]] = {}
        for start in range(0, len(pairs), self._batch_size):
            chunk = pairs[start : start + self._batch_size]
            rows = self._run(
                f"""
                UNWIND $pairs AS p
                MATCH (a:`{self._label}`)
                WHERE a.entity_id = p.src OR a.entity_id = p.tgt
                   OR (size(p.src) >= 8 AND a.entity_id STARTS WITH p.src + '|')
                   OR (size(p.tgt) >= 8 AND a.entity_id STARTS WITH p.tgt + '|')
                MATCH (a)-[e:DIRECTED]-(b:`{self._label}`)
                WITH p, a, e, b
                WHERE (
                    (a.entity_id = p.src OR (size(p.src) >= 8 AND a.entity_id STARTS WITH p.src + '|'))
                    AND (b.entity_id = p.tgt OR (size(p.tgt) >= 8 AND b.entity_id STARTS WITH p.tgt + '|'))
                ) OR (
                    (a.entity_id = p.tgt OR (size(p.tgt) >= 8 AND a.entity_id STARTS WITH p.tgt + '|'))
                    AND (b.entity_id = p.src OR (size(p.src) >= 8 AND b.entity_id STARTS WITH p.src + '|'))
                )
                WITH p, e
                ORDER BY id(e) ASC
                WITH p, collect(e)[0] AS e
                RETURN p.src AS src, p.tgt AS tgt,
                       e.description AS description, e.keywords AS keywords,
                       e.source_id AS source_id, e.file_path AS file_path
                """,
                pairs=[{"src": src, "tgt": tgt} for src, tgt in chunk],
            )
            found = {(r["src"], r["tgt"]): r for r in rows}
            for src, tgt in chunk:
                result[(src, tgt)] = found.get((src, tgt))
        return result


class MilvusLegacyMigrationTool:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.workspace = args.workspace or ""
        self.client = build_milvus_client(args)
        self.index_config = MilvusIndexConfig()
        self.neo4j: Optional[Neo4jBackfiller] = None
        self.chunks_kv: Optional[dict[str, dict]] = None
        self.stats: dict[str, dict[str, int]] = {}

    # ------------------------------------------------------------------ helpers

    def collection_name(self, namespace: str) -> str:
        return resolve_collection_name(namespace, self.workspace)

    def _neo4j(self) -> Neo4jBackfiller:
        if self.neo4j is None:
            self.neo4j = Neo4jBackfiller(
                uri=self.args.neo4j_uri,
                user=self.args.neo4j_user,
                password=self.args.neo4j_password,
                database=self.args.neo4j_database,
                label=resolve_neo4j_label(self.workspace),
                batch_size=self.args.batch_size,
            )
        return self.neo4j

    def _chunks(self) -> dict[str, dict]:
        if self.chunks_kv is None:
            path = self.args.chunks_kv
            if not os.path.exists(path):
                raise MigrationError(f"Chunk KV file not found: {path}")
            with open(path, encoding="utf-8") as f:
                self.chunks_kv = json.load(f)
            logger.info(f"Loaded {len(self.chunks_kv)} chunks from {path}")
        return self.chunks_kv

    @staticmethod
    def _vector_dimension(info: dict) -> int:
        for field in info.get("fields", []):
            if field.get("name") == "vector":
                dim = field.get("params", {}).get("dim")
                if dim is None:
                    raise MigrationError("Vector dimension missing in schema")
                return int(dim)
        raise MigrationError("No vector field found in collection schema")

    @staticmethod
    def _declared_fields(info: dict) -> list[str]:
        return [f["name"] for f in info.get("fields", [])]

    def _is_already_migrated(self, name: str, namespace: str, info: dict) -> bool:
        if not info.get("enable_dynamic_field"):
            return False
        probe_fields = ["id"] + DYNAMIC_FIELDS[namespace]
        try:
            self.client.load_collection(name)
            self.client.query(
                collection_name=name,
                filter='id != ""',
                output_fields=probe_fields,
                limit=1,
            )
            return True
        except Exception:
            return False

    def _find_existing_temp(self, name: str) -> Optional[str]:
        prefix = f"{name}__migrating_"
        candidates = sorted(c for c in self.client.list_collections() if c.startswith(prefix))
        if candidates:
            logger.warning(
                f"Found previous temp collection(s) for '{name}': {candidates}"
            )
        return candidates[-1] if candidates else None

    def _create_indexes(self, collection_name: str, namespace: str) -> None:
        try:
            index_params = self.client.prepare_index_params()
            self.index_config.build_index_params(index_params, field_name="vector")
            self.client.create_index(
                collection_name=collection_name, index_params=index_params
            )
        except Exception as e:
            raise MigrationError(f"Failed to create vector index: {e}") from e

        for field_name in SCALAR_INDEX_FIELDS[namespace]:
            try:
                scalar_params = self.client.prepare_index_params()
                scalar_params.add_index(field_name=field_name, index_type="INVERTED")
                self.client.create_index(
                    collection_name=collection_name, index_params=scalar_params
                )
            except Exception as e:
                logger.warning(
                    f"Could not create INVERTED index on {field_name}: {e}"
                )

    # --------------------------------------------------------------- row build

    def _build_entity_rows(
        self, records: list[dict], neo4j: Neo4jBackfiller
    ) -> list[dict]:
        names = [r.get("entity_name") or "" for r in records]
        lookup = neo4j.fetch_entities([n for n in names if n])
        rows = []
        for record, name in zip(records, names):
            meta = lookup.get(name) or {}
            description = meta.get("description") or ""
            content = f"{name}\n{description}" if name else description
            rows.append(
                {
                    "id": record["id"],
                    "vector": self._vector(record),
                    "created_at": int(record.get("created_at") or time.time()),
                    "entity_name": name or None,
                    "file_path": record.get("file_path")
                    or meta.get("file_path")
                    or "unknown_source",
                    "source_id": meta.get("source_id") or "",
                    "content": content,
                }
            )
        missing = sum(1 for n in names if n and not lookup.get(n))
        self.stats.setdefault("entities", {})["missing"] = (
            self.stats.setdefault("entities", {}).get("missing", 0) + missing
        )
        return rows

    def _build_relationship_rows(
        self, records: list[dict], neo4j: Neo4jBackfiller
    ) -> list[dict]:
        pairs = [(r.get("src_id") or "", r.get("tgt_id") or "") for r in records]
        lookup = neo4j.fetch_relationships([p for p in pairs if p[0] and p[1]])
        rows = []
        for record, (src, tgt) in zip(records, pairs):
            meta = lookup.get((src, tgt)) or {}
            description = meta.get("description") or ""
            keywords = meta.get("keywords")
            if isinstance(keywords, list):
                keywords = ", ".join(str(k) for k in keywords)
            keywords = keywords or ""
            content = f"{keywords}\t{src}\n{tgt}\n{description}"
            rows.append(
                {
                    "id": record["id"],
                    "vector": self._vector(record),
                    "created_at": int(record.get("created_at") or time.time()),
                    "src_id": src or None,
                    "tgt_id": tgt or None,
                    "file_path": record.get("file_path")
                    or meta.get("file_path")
                    or "unknown_source",
                    "source_id": meta.get("source_id") or "",
                    "content": content,
                }
            )
        missing = sum(1 for p in pairs if p[0] and p[1] and not lookup.get(p))
        self.stats.setdefault("relationships", {})["missing"] = (
            self.stats.setdefault("relationships", {}).get("missing", 0) + missing
        )
        return rows

    def _build_chunk_rows(self, records: list[dict]) -> list[dict]:
        kv = self._chunks()
        rows = []
        for record in records:
            meta = kv.get(record["id"]) or {}
            rows.append(
                {
                    "id": record["id"],
                    "vector": self._vector(record),
                    "created_at": int(record.get("created_at") or time.time()),
                    "full_doc_id": record.get("full_doc_id") or meta.get("full_doc_id"),
                    "file_path": record.get("file_path")
                    or meta.get("file_path")
                    or "unknown_source",
                    "content": meta.get("content") or "",
                }
            )
        missing = sum(1 for r in records if not kv.get(r["id"]))
        self.stats.setdefault("chunks", {})["missing"] = (
            self.stats.setdefault("chunks", {}).get("missing", 0) + missing
        )
        return rows

    @staticmethod
    def _vector(record: dict) -> list[float]:
        vector = record.get("vector")
        if hasattr(vector, "tolist"):
            vector = vector.tolist()
        return list(vector)

    # ------------------------------------------------------------------ migrate

    def migrate_collection(self, namespace: str) -> None:
        name = self.collection_name(namespace)
        print(f"\n=== Migrating '{name}' ({namespace}) ===")

        if not self.client.has_collection(name):
            logger.error(f"Collection '{name}' does not exist, skipping")
            return

        info = self.client.describe_collection(name)
        old_count = self.client.get_collection_stats(name).get("row_count", 0)
        dimension = self._vector_dimension(info)
        declared = self._declared_fields(info)

        if self._is_already_migrated(name, namespace, info):
            logger.info(f"Collection '{name}' already compatible, skipping")
            return

        print(
            f"rows={old_count} dim={dimension} "
            f"dynamic_field={bool(info.get('enable_dynamic_field'))} "
            f"declared_fields={declared}"
        )
        print(f"missing dynamic fields to backfill: {DYNAMIC_FIELDS[namespace]}")

        if self.args.dry_run:
            source = "kv_store_text_chunks.json" if namespace == "chunks" else "Neo4j"
            print(f"[dry-run] would copy {old_count} rows and backfill from {source}")
            if namespace != "chunks":
                count = self._neo4j().entity_count()
                print(f"[dry-run] Neo4j label has {count} nodes")
            return

        if not declared_contains_fields(declared, namespace):
            raise MigrationError(
                f"Unexpected schema for '{name}': {declared}"
            )

        temp = self._find_existing_temp(name) if self.args.resume else None
        if temp:
            print(f"Resuming into existing temp collection '{temp}'")
        else:
            temp = f"{name}__migrating_{datetime.now():%Y%m%d_%H%M%S}"
            print(f"Creating temp collection '{temp}'")
            self.client.create_collection(
                collection_name=temp, schema=build_schema(namespace, dimension)
            )
            self._create_indexes(temp, namespace)
            self.stats[namespace] = {"missing": 0}

        neo4j = self._neo4j() if namespace in ("entities", "relationships") else None

        total = 0
        iterator = None
        try:
            self.client.load_collection(name)
            iterator = self.client.query_iterator(
                collection_name=name,
                batch_size=self.args.batch_size,
                filter="",
                output_fields=declared,
            )
            while True:
                records = iterator.next()
                if not records:
                    break
                if namespace == "entities":
                    rows = self._build_entity_rows(records, neo4j)
                elif namespace == "relationships":
                    rows = self._build_relationship_rows(records, neo4j)
                else:
                    rows = self._build_chunk_rows(records)
                self.client.upsert(collection_name=temp, data=rows)
                total += len(rows)
                print(f"  copied {total}/{old_count}", flush=True)
        finally:
            if iterator is not None:
                try:
                    iterator.close()
                except Exception:
                    pass

        self.client.flush(temp)
        new_count = self._wait_for_count(temp, total)
        missing = self.stats.get(namespace, {}).get("missing", 0)
        ratio = (missing / total) if total else 0.0
        print(
            f"copied={total} expected={old_count} in_temp={new_count} "
            f"backfill_miss={missing} ({ratio:.1%})"
        )

        if new_count != total:
            raise MigrationError(
                f"Row count mismatch in '{temp}': wrote {total}, found {new_count}. "
                "Temp collection kept for resume."
            )
        if self.args.strict and ratio > self.args.max_miss_ratio:
            raise MigrationError(
                f"Backfill miss ratio {ratio:.1%} exceeds "
                f"--max-miss-ratio {self.args.max_miss_ratio:.1%}. "
                "Temp collection kept for resume."
            )

        self.client.load_collection(temp)
        self._swap(name, temp, namespace)

    def _wait_for_count(self, collection_name: str, expected: int) -> int:
        count = 0
        for attempt in range(4):
            count = self.client.get_collection_stats(collection_name).get(
                "row_count", 0
            )
            if count == expected:
                return count
            time.sleep(2)
            self.client.flush(collection_name)
        return count

    def _swap(self, name: str, temp: str, namespace: str) -> None:
        if not self._confirm(
            f"Replace '{name}' with '{temp}' (old collection is renamed as a backup)?"
        ):
            print(f"Swap declined, temp collection '{temp}' kept")
            return

        for collection in (name, temp):
            try:
                self.client.release_collection(collection)
            except Exception:
                pass

        backup = f"{name}_legacy_{datetime.now():%Y%m%d}"
        if self.client.has_collection(backup):
            backup = f"{backup}_{datetime.now():%H%M%S}"

        try:
            self.client.rename_collection(name, backup)
        except Exception as e:
            if not self.args.allow_drop_original:
                recovery = (
                    f"Original collection was not renamed (error: {e}).\n"
                    f"Recover with: rename_collection('{temp}', '{name}') "
                    f"after fixing the issue, or rerun with --allow-drop-original."
                )
                raise MigrationError(recovery) from e
            logger.warning(f"Rename failed ({e}), dropping original as requested")
            self.client.drop_collection(name)

        self.client.rename_collection(temp, name)
        self.client.load_collection(name)
        logger.info(f"Replaced '{name}', backup kept as '{backup}'")

        if self.args.no_backup:
            self.client.drop_collection(backup)
            logger.info(f"Dropped backup collection '{backup}'")

    def _confirm(self, question: str) -> bool:
        if self.args.yes:
            return True
        try:
            answer = input(f"{question} [y/N] ").strip().lower()
        except EOFError:
            return False
        return answer in ("y", "yes")

    def run(self) -> int:
        failures = 0
        for namespace in self.args.collections:
            try:
                self.migrate_collection(namespace)
            except MigrationError as e:
                failures += 1
                logger.error(f"Migration failed for {namespace}: {e}")
            except Exception as e:
                failures += 1
                logger.error(f"Unexpected error migrating {namespace}: {e}")
        if self.neo4j is not None:
            self.neo4j.close()
        return 1 if failures else 0


def declared_contains_fields(declared: list[str], namespace: str) -> bool:
    required = {"id", "vector", "created_at", *DECLARED_COLUMNS[namespace]}
    return required.issubset(set(declared))


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate legacy Milvus collections to the current LightRAG schema",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--collections",
        type=str,
        default=",".join(DEFAULT_COLLECTIONS),
        help=f"Comma-separated collections to migrate (default: {','.join(DEFAULT_COLLECTIONS)})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Rows per read/upsert batch (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    parser.add_argument("--yes", action="store_true", help="Skip confirmation prompts")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse the latest <collection>__migrating_* temp collection",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Drop the renamed legacy collection after a successful swap",
    )
    parser.add_argument(
        "--allow-drop-original",
        action="store_true",
        help="Allow dropping the original collection if rename fails",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Abort when the backfill miss ratio exceeds --max-miss-ratio",
    )
    parser.add_argument(
        "--max-miss-ratio",
        type=float,
        default=0.05,
        help="Maximum tolerated backfill miss ratio with --strict (default: 0.05)",
    )
    parser.add_argument(
        "--workspace",
        type=str,
        default=os.environ.get("WORKSPACE", ""),
        help="Workspace used for collection naming (MILVUS_WORKSPACE wins)",
    )
    parser.add_argument(
        "--milvus-uri",
        type=str,
        default=os.environ.get("MILVUS_URI", "http://localhost:19530"),
    )
    parser.add_argument(
        "--milvus-db",
        type=str,
        default=os.environ.get("MILVUS_DB_NAME", ""),
    )
    parser.add_argument(
        "--neo4j-uri",
        type=str,
        default=os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
    )
    parser.add_argument(
        "--neo4j-user",
        type=str,
        default=os.environ.get("NEO4J_USERNAME", "neo4j"),
    )
    parser.add_argument(
        "--neo4j-password",
        type=str,
        default=os.environ.get("NEO4J_PASSWORD", ""),
    )
    parser.add_argument(
        "--neo4j-database",
        type=str,
        default=os.environ.get("NEO4J_DATABASE", ""),
    )
    parser.add_argument(
        "--chunks-kv",
        type=str,
        default=DEFAULT_CHUNKS_KV,
        help=f"Path to kv_store_text_chunks.json (default: {DEFAULT_CHUNKS_KV})",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args(argv)
    args.collections = [
        c.strip() for c in args.collections.split(",") if c.strip()
    ]
    unknown = [c for c in args.collections if c not in DECLARED_COLUMNS]
    if unknown:
        parser.error(f"Unknown collection(s): {unknown}")
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    try:
        tool = MilvusLegacyMigrationTool(args)
    except Exception as e:
        logger.error(f"Failed to initialize migration tool: {e}")
        return 1
    return tool.run()


if __name__ == "__main__":
    sys.exit(main())
