#!/usr/bin/env python3
"""
Reconcile Milvus VDB keys with the Neo4j graph and backfill missing vectors.

Background
----------
Query-time lookups in operate.py / neo4j_impl.py match the graph ``entity_id``
exactly (local: get_nodes_batch / node_degrees_batch / get_nodes_edges_batch,
global: get_edges_batch). Some VDB rows store a bare UUID (e.g.
``bca85154-...``) while the graph only has the display form
``bca85154-...|座垫(BK100)``, so those nodes/edges are silently dropped and
answers become incomplete.

This tool has two sub-commands:

  normalize   Rewrite ``entity_name`` / ``src_id`` / ``tgt_id`` in the
              entities / relationships collections to the matching graph
              ``entity_id`` (exact match, else unique ``<id>|name`` prefix
              match). Vectors are preserved; ids and ``content`` are
              recomputed to keep the invariants
              ``id == compute_mdhash_id(entity_name, "ent-")`` and
              ``id == compute_mdhash_id(sorted(src+tgt), "rel-")``.
              Work is done in a temp collection that is swapped in; the
              original is kept as a ``_pre_reconcile_<date>`` backup.

  backfill    Generate embeddings (ollama bge-m3) for graph nodes/edges that
              have no vector in the VDB yet, building the same content format
              the write path uses. Additive and idempotent.

Chunks are never touched and Neo4j is only read.

Usage (run from the repository root, next to .env; stop the server first):
    python -m lightrag.tools.reconcile_milvus_graph_keys normalize --dry-run
    python -m lightrag.tools.reconcile_milvus_graph_keys normalize --yes
    python -m lightrag.tools.reconcile_milvus_graph_keys backfill --dry-run
    python -m lightrag.tools.reconcile_milvus_graph_keys backfill --yes
"""

import argparse
import asyncio
import logging
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from typing import Any, Optional

from dotenv import load_dotenv

sys.path.insert(
    0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from lightrag.tools.migrate_milvus_legacy_collections import (
    MigrationError,
    build_milvus_client,
    build_schema,
    resolve_collection_name,
    resolve_neo4j_label,
)
from lightrag.utils import compute_mdhash_id
from neo4j import GraphDatabase

load_dotenv(".env", override=False)
load_dotenv("../.env", override=False)

logger = logging.getLogger("lightrag.reconcile_keys")

DEFAULT_BATCH_SIZE = 500
DEFAULT_EMBED_BATCH = 16
UNKNOWN_FILE_PATH = "unknown_source"


def _vector_dimension(info: dict) -> int:
    for field in info.get("fields", []):
        if field.get("name") == "vector":
            dim = field.get("params", {}).get("dim")
            if dim is None:
                raise MigrationError("Vector dimension missing in schema")
            return int(dim)
    raise MigrationError("No vector field found in collection schema")


def _as_vector(record: dict) -> list[float]:
    vector = record.get("vector")
    if hasattr(vector, "tolist"):
        vector = vector.tolist()
    return list(vector)


class GraphSource:
    """Read-only access to the Neo4j knowledge graph."""

    def __init__(self, uri: str, user: str, password: str, database: Optional[str], label: str):
        self._driver = GraphDatabase.driver(uri, auth=(user, password))
        self._database = database or None
        self._label = label

    def close(self):
        self._driver.close()

    def entity_ids(self) -> list[str]:
        with self._driver.session(database=self._database) as session:
            return [r["e"] for r in session.run(
                f"MATCH (n:`{self._label}`) RETURN n.entity_id AS e"
            )]

    def nodes(self) -> dict[str, dict]:
        """entity_id -> {description, source_id, file_path}."""
        out: dict[str, dict] = {}
        with self._driver.session(database=self._database) as session:
            for r in session.run(
                f"""
                MATCH (n:`{self._label}`)
                RETURN n.entity_id AS e, n.description AS description,
                       n.source_id AS source_id, n.file_path AS file_path
                """
            ):
                out[r["e"]] = {
                    "description": r["description"] or "",
                    "source_id": r["source_id"] or "",
                    "file_path": r["file_path"] or UNKNOWN_FILE_PATH,
                }
        return out

    def edge_pairs(self) -> dict[tuple[str, str], dict]:
        """Sorted undirected (a, b) -> edge props (first DIRECTED edge wins)."""
        out: dict[tuple[str, str], dict] = {}
        with self._driver.session(database=self._database) as session:
            for r in session.run(
                f"""
                MATCH (a:`{self._label}`)-[e:DIRECTED]-(b:`{self._label}`)
                RETURN a.entity_id AS a, b.entity_id AS b,
                       e.description AS description, e.keywords AS keywords,
                       e.source_id AS source_id, e.file_path AS file_path
                """
            ):
                x, y = r["a"], r["b"]
                key = (x, y) if x <= y else (y, x)
                if key not in out:
                    out[key] = {
                        "description": r["description"] or "",
                        "keywords": r["keywords"],
                        "source_id": r["source_id"] or "",
                        "file_path": r["file_path"] or UNKNOWN_FILE_PATH,
                    }
        return out


class Canonicalizer:
    """Map VDB keys to graph entity_id via exact match, else unique prefix."""

    def __init__(self, entity_ids: list[str]):
        self._exact = set(entity_ids)
        self._base: dict[str, list[str]] = defaultdict(list)
        for eid in entity_ids:
            self._base[eid.split("|", 1)[0]].append(eid)

    def canon(self, name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        if name in self._exact:
            return name
        candidates = self._base.get(name)
        if candidates and len(candidates) == 1:
            return candidates[0]
        return None


class ReconcileTool:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.workspace = args.workspace or ""
        self.client = build_milvus_client(args)
        self.graph = GraphSource(
            uri=args.neo4j_uri,
            user=args.neo4j_user,
            password=args.neo4j_password,
            database=args.neo4j_database,
            label=resolve_neo4j_label(self.workspace),
        )
        self.embed_model = getattr(args, "embed_model", "bge-m3:latest")
        self.embed_host = getattr(args, "embed_host", "http://localhost:11434")
        self._canon: Optional[Canonicalizer] = None

    def close(self):
        self.graph.close()

    # ---------------------------------------------------------------- utilities

    def collection_name(self, namespace: str) -> str:
        return resolve_collection_name(namespace, self.workspace)

    def canon(self) -> Canonicalizer:
        if self._canon is None:
            ids = self.graph.entity_ids()
            logger.info(f"Loaded {len(ids)} graph entity_ids")
            self._canon = Canonicalizer(ids)
        return self._canon

    def _iter_batches(self, name: str, output_fields: list[str]):
        self.client.load_collection(name)
        iterator = self.client.query_iterator(
            collection_name=name,
            batch_size=self.args.batch_size,
            filter="",
            output_fields=output_fields,
        )
        try:
            while True:
                records = iterator.next()
                if not records:
                    break
                yield records
        finally:
            try:
                iterator.close()
            except Exception:
                pass

    def _private_schema_and_indexes(self, temp: str, namespace: str, dim: int) -> None:
        self.client.create_collection(
            collection_name=temp, schema=build_schema(namespace, dim)
        )
        try:
            from lightrag.kg.milvus_impl import MilvusIndexConfig

            index_params = self.client.prepare_index_params()
            MilvusIndexConfig().build_index_params(index_params, field_name="vector")
            self.client.create_index(collection_name=temp, index_params=index_params)
        except Exception as e:
            raise MigrationError(f"Failed to create vector index on '{temp}': {e}") from e
        scalar_fields = ["entity_name"] if namespace == "entities" else ["src_id", "tgt_id"]
        for field_name in scalar_fields:
            try:
                params = self.client.prepare_index_params()
                params.add_index(field_name=field_name, index_type="INVERTED")
                self.client.create_index(collection_name=temp, index_params=params)
            except Exception as e:
                logger.warning(f"Could not create INVERTED index on {field_name}: {e}")

    def _wait_for_count(self, name: str, expected: int) -> int:
        count = 0
        for _ in range(4):
            count = self.client.get_collection_stats(name).get("row_count", 0)
            if count == expected:
                return count
            time.sleep(2)
            self.client.flush(name)
        return count

    def _confirm(self, question: str) -> bool:
        if self.args.yes:
            return True
        try:
            return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
        except EOFError:
            return False

    # ------------------------------------------------------- normalize decisions

    @staticmethod
    def _parse_rel_content(content: str) -> tuple[str, str]:
        if not content:
            return "", ""
        lines = content.split("\n")
        first = lines[0]
        keywords = first.split("\t", 1)[0] if "\t" in first else ""
        if len(lines) >= 3:
            return keywords, "\n".join(lines[2:])
        if len(lines) == 2:
            return keywords, lines[1]
        return keywords, ""

    def _decide_entity(self, row: dict, canon: Canonicalizer) -> tuple[dict, str]:
        old = row.get("entity_name") or ""
        new = canon.canon(old)
        if new is None:
            return row, "unresolved"
        if new == old:
            return row, "unchanged"
        content = row.get("content") or ""
        if content.startswith(old):
            new_content = new + content[len(old):]
        else:
            new_content = f"{new}\n{content}" if content else new
        new_row = dict(row)
        new_row["id"] = compute_mdhash_id(new, prefix="ent-")
        new_row["entity_name"] = new
        new_row["content"] = new_content
        return new_row, "changed"

    def _decide_relationship(self, row: dict, canon: Canonicalizer) -> tuple[dict, str]:
        src = row.get("src_id") or ""
        tgt = row.get("tgt_id") or ""
        a = canon.canon(src)
        b = canon.canon(tgt)
        if a is None or b is None:
            return row, "unresolved"
        if a == src and b == tgt:
            return row, "unchanged"
        a, b = (a, b) if a <= b else (b, a)
        keywords, desc = self._parse_rel_content(row.get("content") or "")
        new_row = dict(row)
        new_row["id"] = compute_mdhash_id(a + b, prefix="rel-")
        new_row["src_id"] = a
        new_row["tgt_id"] = b
        new_row["content"] = f"{keywords}\t{a}\n{b}\n{desc}"
        return new_row, "changed"

    def _decide(self, namespace: str, row: dict, canon: Canonicalizer) -> tuple[dict, str]:
        if namespace == "entities":
            return self._decide_entity(row, canon)
        return self._decide_relationship(row, canon)

    def _apply_fields(self, namespace: str) -> list[str]:
        common = ["id", "vector", "created_at", "file_path", "source_id", "content"]
        if namespace == "entities":
            return common + ["entity_name"]
        return common + ["src_id", "tgt_id"]

    def _dry_fields(self, namespace: str) -> list[str]:
        if namespace == "entities":
            return ["id", "entity_name"]
        return ["id", "src_id", "tgt_id"]

    # ----------------------------------------------------------------- normalize

    def normalize_namespace(self, namespace: str, apply: bool) -> None:
        name = self.collection_name(namespace)
        print(f"\n=== normalize '{name}' ({namespace}) ===")
        if not self.client.has_collection(name):
            logger.error(f"Collection '{name}' does not exist, skipping")
            return

        info = self.client.describe_collection(name)
        dim = _vector_dimension(info)
        original_count = self.client.get_collection_stats(name).get("row_count", 0)
        canon = self.canon()

        temp = None
        if apply:
            temp = f"{name}__reconcile_{datetime.now():%Y%m%d_%H%M%S}"
            print(f"Creating temp collection '{temp}'")
            self._private_schema_and_indexes(temp, namespace, dim)

        fields = self._apply_fields(namespace) if apply else self._dry_fields(namespace)
        counts = {"changed": 0, "unchanged": 0, "unresolved": 0, "duplicate": 0}
        final_ids: set[str] = set()
        total = 0

        for batch in self._iter_batches(name, fields):
            out: list[dict] = []
            for row in batch:
                total += 1
                new_row, status = self._decide(namespace, row, canon)
                counts[status] += 1
                fid = new_row["id"]
                if fid in final_ids:
                    counts["duplicate"] += 1
                final_ids.add(fid)
                if apply:
                    out.append(new_row)
            if apply and out:
                self.client.upsert(collection_name=temp, data=out)
                print(f"  processed {total}/{original_count}", flush=True)

        print(
            f"total={total} changed={counts['changed']} unchanged={counts['unchanged']} "
            f"unresolved={counts['unresolved']} duplicate_targets={counts['duplicate']}"
        )

        if counts["duplicate"]:
            raise MigrationError(
                "Duplicate target ids detected; refusing to swap. "
                f"Temp collection '{temp}' kept for inspection."
            )
        if counts["unresolved"]:
            logger.warning(
                f"{counts['unresolved']} '{namespace}' rows have no graph match; "
                "kept unchanged (they remain unreachable at query time)."
            )

        if not apply:
            print("[dry-run] no changes written; rerun with --yes to apply")
            return

        self.client.flush(temp)
        new_count = self._wait_for_count(temp, total)
        print(f"temp rows={new_count} expected={total}")
        if new_count != total:
            raise MigrationError(
                f"Row count mismatch in '{temp}': wrote {total}, found {new_count}. "
                "Temp collection kept for inspection."
            )

        self.client.load_collection(temp)
        self._swap(name, temp, namespace)

    def _swap(self, name: str, temp: str, namespace: str) -> None:
        if not self._confirm(
            f"Replace '{name}' with '{temp}' (original kept as a _pre_reconcile backup)?"
        ):
            print(f"Swap declined, temp collection '{temp}' kept")
            return

        for collection in (name, temp):
            try:
                self.client.release_collection(collection)
            except Exception:
                pass

        backup = f"{name}_pre_reconcile_{datetime.now():%Y%m%d}"
        if self.client.has_collection(backup):
            backup = f"{backup}_{datetime.now():%H%M%S}"
        try:
            self.client.rename_collection(name, backup)
        except Exception as e:
            raise MigrationError(
                f"Failed to rename '{name}' to backup '{backup}': {e}. "
                f"Temp collection '{temp}' kept; nothing changed on disk."
            ) from e

        self.client.rename_collection(temp, name)
        self.client.load_collection(name)
        logger.info(f"Replaced '{name}', backup kept as '{backup}'")

        if self.args.no_backup:
            self.client.drop_collection(backup)
            logger.info(f"Dropped backup collection '{backup}'")

    # ------------------------------------------------------------------ backfill

    def _read_entity_covered(self, canon: Canonicalizer) -> set[str]:
        name = self.collection_name("entities")
        covered: set[str] = set()
        for batch in self._iter_batches(name, ["entity_name"]):
            for row in batch:
                src = canon.canon(row.get("entity_name"))
                if src:
                    covered.add(src)
        return covered

    def _read_relationship_covered(self, canon: Canonicalizer) -> set[tuple[str, str]]:
        name = self.collection_name("relationships")
        covered: set[tuple[str, str]] = set()
        for batch in self._iter_batches(name, ["src_id", "tgt_id"]):
            for row in batch:
                a = canon.canon(row.get("src_id"))
                b = canon.canon(row.get("tgt_id"))
                if a and b:
                    covered.add((a, b) if a <= b else (b, a))
        return covered

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        from lightrag.llm.ollama import ollama_embed

        last_error = None
        for attempt in range(3):
            try:
                vectors = await ollama_embed(
                    texts, embed_model=self.embed_model, host=self.embed_host
                )
                return [v.tolist() if hasattr(v, "tolist") else list(v) for v in vectors]
            except Exception as e:  # noqa: BLE001
                last_error = e
                logger.warning(f"Embedding attempt {attempt + 1} failed: {e}")
                await asyncio.sleep(2 * (attempt + 1))
        raise MigrationError(f"Embedding failed after retries: {last_error}")

    @staticmethod
    def _keywords_to_str(keywords: Any) -> str:
        if isinstance(keywords, list):
            return ", ".join(str(k) for k in keywords)
        return keywords or ""

    async def backfill_namespace(self, namespace: str, apply: bool) -> None:
        name = self.collection_name(namespace)
        print(f"\n=== backfill '{name}' ({namespace}) ===")
        if not self.client.has_collection(name):
            logger.error(f"Collection '{name}' does not exist, skipping")
            return

        canon = self.canon()
        if namespace == "entities":
            graph = self.graph.nodes()
            covered = self._read_entity_covered(canon)
            missing_keys = [eid for eid in graph if eid not in covered]
        else:
            graph = self.graph.edge_pairs()
            covered = self._read_relationship_covered(canon)
            missing_keys = [pair for pair in graph if pair not in covered]

        print(f"graph={len(graph)} covered={len(covered)} missing={len(missing_keys)}")
        if not missing_keys:
            print("nothing to backfill")
            return
        if not apply:
            for k in missing_keys[:3]:
                print(f"  [dry-run] would embed: {k}")
            print("[dry-run] no vectors written; rerun with --yes to apply")
            return

        batch_size = self.args.embed_batch
        done = 0
        for start in range(0, len(missing_keys), batch_size):
            keys = missing_keys[start:start + batch_size]
            if namespace == "entities":
                texts = [f"{eid}\n{graph[eid]['description']}" for eid in keys]
            else:
                texts = [
                    f"{self._keywords_to_str(graph[p]['keywords'])}\t{p[0]}\n{p[1]}\n"
                    f"{graph[p]['description']}"
                    for p in keys
                ]
            vectors = await self._embed(texts)
            now = int(time.time())
            rows = []
            for key, vector in zip(keys, vectors):
                meta = graph[key]
                if namespace == "entities":
                    rows.append(
                        {
                            "id": compute_mdhash_id(key, prefix="ent-"),
                            "vector": vector,
                            "created_at": now,
                            "entity_name": key,
                            "file_path": meta["file_path"],
                            "source_id": meta["source_id"],
                            "content": f"{key}\n{meta['description']}",
                        }
                    )
                else:
                    a, b = key
                    rows.append(
                        {
                            "id": compute_mdhash_id(a + b, prefix="rel-"),
                            "vector": vector,
                            "created_at": now,
                            "src_id": a,
                            "tgt_id": b,
                            "file_path": meta["file_path"],
                            "source_id": meta["source_id"],
                            "content": f"{self._keywords_to_str(meta['keywords'])}\t{a}\n{b}\n"
                            f"{meta['description']}",
                        }
                    )
            self.client.upsert(collection_name=name, data=rows)
            done += len(rows)
            print(f"  embedded {done}/{len(missing_keys)}", flush=True)

        self.client.flush(name)
        count = self.client.get_collection_stats(name).get("row_count", 0)
        print(f"[done] '{name}' row_count={count}")

    # --------------------------------------------------------------------- run

    def run(self) -> int:
        try:
            if self.args.command == "normalize":
                collections = self.args.collections
                invalid = [c for c in collections if c not in ("entities", "relationships")]
                if invalid:
                    raise MigrationError(f"normalize only supports entities/relationships, got {invalid}")
                for namespace in collections:
                    self.normalize_namespace(namespace, apply=not self.args.dry_run)
            elif self.args.command == "backfill":
                for namespace in self.args.collections:
                    asyncio.run(self.backfill_namespace(namespace, apply=not self.args.dry_run))
            else:
                raise MigrationError(f"Unknown command: {self.args.command}")
            return 0
        except MigrationError as e:
            logger.error(f"Aborted: {e}")
            return 1
        except Exception as e:  # noqa: BLE001
            logger.error(f"Unexpected error: {e}")
            return 1
        finally:
            self.close()


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--collections", type=str, default="entities,relationships")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    parser.add_argument("--yes", action="store_true", help="Apply changes without prompting")
    parser.add_argument(
        "--workspace", type=str, default=os.environ.get("WORKSPACE", ""),
        help="Workspace used for collection naming (MILVUS_WORKSPACE wins)",
    )
    parser.add_argument("--milvus-uri", type=str, default=os.environ.get("MILVUS_URI", "http://localhost:19530"))
    parser.add_argument("--milvus-db", type=str, default=os.environ.get("MILVUS_DB_NAME", ""))
    parser.add_argument("--neo4j-uri", type=str, default=os.environ.get("NEO4J_URI", "bolt://localhost:7687"))
    parser.add_argument("--neo4j-user", type=str, default=os.environ.get("NEO4J_USERNAME", "neo4j"))
    parser.add_argument("--neo4j-password", type=str, default=os.environ.get("NEO4J_PASSWORD", ""))
    parser.add_argument("--neo4j-database", type=str, default=os.environ.get("NEO4J_DATABASE", ""))
    parser.add_argument(
        "--log-level", type=str, default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reconcile Milvus VDB keys with the Neo4j graph and backfill vectors",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_norm = sub.add_parser("normalize", help="Rewrite VDB keys to graph entity_id")
    _add_common(p_norm)
    p_norm.add_argument("--no-backup", action="store_true", help="Drop the _pre_reconcile backup after swap")

    p_back = sub.add_parser("backfill", help="Embed graph nodes/edges missing from VDB")
    _add_common(p_back)
    p_back.add_argument("--embed-batch", type=int, default=DEFAULT_EMBED_BATCH)
    p_back.add_argument("--embed-model", type=str, default=os.environ.get("EMBEDDING_MODEL", "bge-m3:latest"))
    p_back.add_argument(
        "--embed-host", type=str,
        default=os.environ.get("EMBEDDING_BINDING_HOST", "http://localhost:11434"),
    )

    args = parser.parse_args(argv)
    args.collections = [c.strip() for c in args.collections.split(",") if c.strip()]
    if args.command == "backfill":
        bad = [c for c in args.collections if c not in ("entities", "relationships")]
        if bad:
            parser.error(f"backfill only supports entities/relationships, got {bad}")
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    try:
        tool = ReconcileTool(args)
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to initialize tool: {e}")
        return 1
    return tool.run()


if __name__ == "__main__":
    sys.exit(main())
