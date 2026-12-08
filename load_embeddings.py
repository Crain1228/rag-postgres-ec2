"""Load the Mac's embeddings.jsonl into PostgreSQL / pgvector (v2.0).

Usage (on EC2, from this folder):
  python load_embeddings.py
  python load_embeddings.py rag-import/embeddings.jsonl
  python load_embeddings.py --dry-run rag-import/embeddings.jsonl
  python load_embeddings.py --replace-document sourcea
  python load_embeddings.py --tenant tenant-01 --application app-01 --user user-01

Scope (v2.0, multi-tenancy): every row carries tenant_id /
application_id / user_id, stamped on the Mac at chunking time. The
scope for a load comes from --tenant / --application / --user, else
TENANT_ID / APPLICATION_ID / USER_ID in .env, else the manifest.json
that travelled with the file. If flags/env AND the manifest disagree,
the load refuses to run — a file is never loaded into the wrong
scope. A row whose scope differs from the load scope is rejected
with its line number. --replace-document deletes ONLY inside the
load scope: the same doc_id under another tenant/application/user
is untouched.

Steps: (1) check manifest.json (model bge-m3, dim 1024, target
database, scope) before writing anything; (2) stream the .jsonl line
by line and validate every row; (3) check the scope is registered
in rag.tenants / rag.applications (the foreign keys would reject it
anyway — this check fails first, with a readable message); (4)
upsert rag.documents, then upsert rag.chunks in batches of 100, one
transaction per batch (ON CONFLICT chunk_id DO UPDATE, so re-loading
updates, never duplicates); (5) print counts per language for this
scope, then ANALYZE.

Safety: --dry-run validates everything and writes nothing. There is
no --truncate-all flag on purpose: to remove a document use
--replace-document <doc_id> or delete it by hand in psql (scoped).
"""
import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path

import config
import db

BATCH_SIZE = 100
REQUIRED_FIELDS = ("chunk_id", "doc_id", "source_file", "section",
                   "chunk_index", "lang", "content", "embedding",
                   "model", "dim", "tenant_id", "application_id", "user_id")
SCOPE_FIELDS = ("tenant_id", "application_id", "user_id")

UPSERT_DOCUMENT = """
INSERT INTO rag.documents
  (tenant_id, application_id, user_id, doc_id, source_file, sha256,
   chunks, last_loaded)
VALUES (%s, %s, %s, %s, %s, %s, %s, now())
ON CONFLICT (tenant_id, application_id, user_id, doc_id) DO UPDATE
  SET source_file = EXCLUDED.source_file,
      sha256 = EXCLUDED.sha256,
      chunks = EXCLUDED.chunks,
      last_loaded = now();
"""

UPSERT_CHUNK = """
INSERT INTO rag.chunks
  (chunk_id, tenant_id, application_id, user_id, doc_id, source_file,
   section, chunk_index, lang, content, embedding, model)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s)
ON CONFLICT (chunk_id) DO UPDATE
  SET tenant_id = EXCLUDED.tenant_id,
      application_id = EXCLUDED.application_id,
      user_id = EXCLUDED.user_id,
      doc_id = EXCLUDED.doc_id,
      source_file = EXCLUDED.source_file,
      section = EXCLUDED.section,
      chunk_index = EXCLUDED.chunk_index,
      lang = EXCLUDED.lang,
      content = EXCLUDED.content,
      embedding = EXCLUDED.embedding,
      model = EXCLUDED.model,
      updated_at = now();
"""

# Scoped deletes: --replace-document must never touch another scope's
# rows, even if that scope loaded a document with the same doc_id.
DELETE_CHUNKS_FOR_DOC = """
DELETE FROM rag.chunks
WHERE tenant_id = %s AND application_id = %s AND user_id = %s
  AND doc_id = %s
"""
DELETE_DOCUMENT_FOR_DOC = """
DELETE FROM rag.documents
WHERE tenant_id = %s AND application_id = %s AND user_id = %s
  AND doc_id = %s
"""


def check_manifest(jsonl_path: Path) -> dict:
    manifest_path = jsonl_path.parent / "manifest.json"
    if not manifest_path.exists():
        print(f"WARNING: {manifest_path} not found - loading without "
              "manifest checks. Copy the whole output folder, not just "
              "the .jsonl file.")
        return {}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    problems = []
    if manifest.get("model") != config.EMBED_MODEL:
        problems.append(f"manifest model {manifest.get('model')!r} != "
                        f"{config.EMBED_MODEL!r}")
    if manifest.get("dim") != config.EMBED_DIM:
        problems.append(f"manifest dim {manifest.get('dim')!r} != "
                        f"{config.EMBED_DIM}")
    target = manifest.get("pgvector_target", {})
    if target.get("database") and target["database"] != config.DB_NAME:
        problems.append(f"manifest target database {target['database']!r} "
                        f"!= {config.DB_NAME!r}")
    if problems:
        print("Manifest check FAILED - refusing to load:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    scope = manifest.get("scope") or {}
    print(f"Manifest OK: {manifest.get('total_chunks')} chunks, "
          f"model={manifest.get('model')}, dim={manifest.get('dim')}"
          + (f", scope={scope.get('tenant_id')}/"
             f"{scope.get('application_id')}/{scope.get('user_id')}"
             if scope else ", NO SCOPE in manifest (v1 file?)"))
    return manifest


def resolve_scope(args, manifest: dict) -> dict:
    """CLI flags win over .env; the manifest is the fallback and the
    cross-check. A file is never loaded into a scope it was not
    stamped for."""
    explicit = {
        "tenant_id": (args.tenant or config.TENANT_ID).strip(),
        "application_id": (args.application or config.APPLICATION_ID).strip(),
        "user_id": (args.user or config.USER_ID).strip(),
    }
    manifest_scope = manifest.get("scope") or {}
    if any(explicit.values()) and manifest_scope:
        mismatches = [f for f in SCOPE_FIELDS
                      if explicit[f] and explicit[f] != manifest_scope.get(f)]
        if mismatches:
            print("Scope check FAILED - refusing to load:")
            for f in mismatches:
                print(f"  - {f}: asked for {explicit[f]!r}, manifest "
                      f"has {manifest_scope.get(f)!r}")
            print("Re-ingest on the Mac for the scope you want, or load "
                  "this file with the scope in its manifest.")
            sys.exit(1)
    scope = {f: explicit[f] or str(manifest_scope.get(f) or "").strip()
             for f in SCOPE_FIELDS}
    missing = [f for f in SCOPE_FIELDS if not scope[f]]
    if missing:
        print("ERROR: no scope for this load (missing: "
              + ", ".join(missing) + ").")
        print("Pass --tenant <id> --application <id> --user <id>, set "
              "TENANT_ID / APPLICATION_ID / USER_ID in .env, or load a "
              "file whose manifest.json carries the scope (v2.0 ingest).")
        sys.exit(1)
    return scope


def validate_row(row: dict, line_no: int) -> None:
    missing = [f for f in REQUIRED_FIELDS if f not in row]
    if missing:
        raise ValueError(f"line {line_no}: missing fields {missing}")
    if row["model"] != config.EMBED_MODEL:
        raise ValueError(f"line {line_no}: model {row['model']!r} != "
                         f"{config.EMBED_MODEL!r}")
    if row["dim"] != config.EMBED_DIM:
        raise ValueError(f"line {line_no}: dim {row['dim']!r} != "
                         f"{config.EMBED_DIM}")
    vec = row["embedding"]
    if not isinstance(vec, list) or len(vec) != config.EMBED_DIM:
        raise ValueError(f"line {line_no}: embedding must be a list of "
                         f"{config.EMBED_DIM} numbers, got "
                         f"{len(vec) if isinstance(vec, list) else type(vec)}")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in vec):
        raise ValueError(f"line {line_no}: embedding has non-finite values")
    if not isinstance(row["lang"], str) or not (2 <= len(row["lang"]) <= 10):
        raise ValueError(f"line {line_no}: bad lang {row['lang']!r}")
    for f in SCOPE_FIELDS:
        if not isinstance(row[f], str) or not row[f].strip():
            raise ValueError(f"line {line_no}: bad {f} {row[f]!r} "
                             "(must be a non-empty string)")
    if not row["content"] or not str(row["content"]).strip():
        raise ValueError(f"line {line_no}: empty content")


def read_rows(jsonl_path: Path, scope: dict) -> list[dict]:
    rows: list[dict] = []
    with jsonl_path.open(encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"line {line_no}: invalid JSON: {exc}") from exc
            validate_row(row, line_no)
            wrong = [f for f in SCOPE_FIELDS if row[f] != scope[f]]
            if wrong:
                raise ValueError(
                    f"line {line_no}: row scope {wrong[0]}="
                    f"{row[wrong[0]]!r} does not match the load scope "
                    f"{scope[wrong[0]]!r} - this file was ingested for a "
                    f"different tenant, application or user")
            rows.append(row)
    if not rows:
        raise ValueError(f"{jsonl_path} has no data rows")
    return rows


def check_scope_registered(conn, scope: dict) -> None:
    """Fail early with a readable message if the scope was never
    registered in rag.tenants / rag.applications. (The foreign keys
    would reject the inserts anyway — this just says why, first.)"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT tenant_id, status FROM rag.tenants WHERE tenant_id = %s",
            (scope["tenant_id"],))
        row = cur.fetchone()
        if row is None:
            raise ValueError(
                f"tenant {scope['tenant_id']!r} is not registered. "
                f"Full scope attempted: tenant={scope['tenant_id']!r} "
                f"application={scope['application_id']!r} "
                f"user={scope['user_id']!r}. "
                "Register it first (tutorial, Part 2, Step 5): "
                "INSERT INTO rag.tenants (tenant_id, name) VALUES "
                f"({scope['tenant_id']!r}, '<name>'); or run "
                "seed_registry.sql (it registers all 9 pairs). "
                "To see what IS registered, as aipostgres: "
                "SELECT tenant_id FROM rag.tenants; "
                "SELECT application_id, tenant_id FROM rag.applications;")
        if row[1] != "active":
            raise ValueError(
                f"tenant {scope['tenant_id']!r} is {row[1]!r}, not active.")
        cur.execute(
            "SELECT tenant_id, status FROM rag.applications "
            "WHERE application_id = %s", (scope["application_id"],))
        row = cur.fetchone()
        if row is None:
            raise ValueError(
                f"application {scope['application_id']!r} is not registered. "
                f"Full scope attempted: tenant={scope['tenant_id']!r} "
                f"application={scope['application_id']!r} "
                f"user={scope['user_id']!r}. "
                "Register it first (tutorial, Part 2, Step 5): "
                "INSERT INTO rag.applications (application_id, tenant_id, "
                f"name) VALUES ({scope['application_id']!r}, "
                f"{scope['tenant_id']!r}, '<name>'); or run "
                "seed_registry.sql (it registers all 9 pairs). "
                "To see what IS registered, as aipostgres: "
                "SELECT tenant_id FROM rag.tenants; "
                "SELECT application_id, tenant_id FROM rag.applications;")
        if row[1] != "active":
            raise ValueError(
                f"application {scope['application_id']!r} is {row[1]!r}, "
                "not active.")
        if row[0] != scope["tenant_id"]:
            raise ValueError(
                f"application {scope['application_id']!r} belongs to tenant "
                f"{row[0]!r}, not {scope['tenant_id']!r}.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Load embeddings.jsonl into pgvector")
    parser.add_argument("file", nargs="?", default=None,
                        help="path to embeddings.jsonl")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate only, write nothing")
    parser.add_argument("--replace-document", default="",
                        help="doc_id to DELETE before loading (reload one document)")
    parser.add_argument("--tenant", default="",
                        help="tenant_id to load into (default: TENANT_ID from .env, else manifest)")
    parser.add_argument("--application", default="",
                        help="application_id to load into (default: APPLICATION_ID from .env, else manifest)")
    parser.add_argument("--user", default="",
                        help="user_id to load into (default: USER_ID from .env, else manifest)")
    args = parser.parse_args()
    jsonl_path = Path(args.file) if args.file else Path(config.IMPORT_DIR) / config.IMPORT_FILE
    if not jsonl_path.exists():
        print(f"File not found: {jsonl_path}")
        print("Copy the Mac output folder to EC2 first (tutorial, Part 4).")
        sys.exit(1)
    manifest = check_manifest(jsonl_path)
    scope = resolve_scope(args, manifest)
    print(f"Scope: tenant={scope['tenant_id']} "
          f"application={scope['application_id']} user={scope['user_id']}")
    rows = read_rows(jsonl_path, scope)
    print(f"Validated {len(rows)} rows "
          f"({dict(Counter(r['lang'] for r in rows))})")
    if args.dry_run:
        print("Dry run: nothing written.")
        return

    # Documents table: one row per (scope, doc_id), chunk counts from this file.
    doc_counts: Counter = Counter(r["doc_id"] for r in rows)
    doc_files = {r["doc_id"]: r["source_file"] for r in rows}
    sha_by_file = {s["file"]: s.get("sha256", "") for s in manifest.get("source_files", [])}

    conn = db.connect()  # as rag_loader
    try:
        check_scope_registered(conn, scope)
        with conn.cursor() as cur:
            if args.replace_document:
                cur.execute(DELETE_CHUNKS_FOR_DOC,
                            (scope["tenant_id"], scope["application_id"],
                             scope["user_id"], args.replace_document))
                print(f"Deleted existing chunks for doc_id="
                      f"{args.replace_document!r} in this scope "
                      f"({cur.rowcount} rows)")
                cur.execute(DELETE_DOCUMENT_FOR_DOC,
                            (scope["tenant_id"], scope["application_id"],
                             scope["user_id"], args.replace_document))
            for doc_id, n in doc_counts.items():
                cur.execute(UPSERT_DOCUMENT,
                            (scope["tenant_id"], scope["application_id"],
                             scope["user_id"], doc_id, doc_files[doc_id],
                             sha_by_file.get(doc_files[doc_id], ""), n))
            for i in range(0, len(rows), BATCH_SIZE):
                batch = rows[i:i + BATCH_SIZE]
                params = [(r["chunk_id"], r["tenant_id"], r["application_id"],
                           r["user_id"], r["doc_id"], r["source_file"],
                           r["section"], r["chunk_index"], r["lang"],
                           r["content"], db.vector_literal(r["embedding"]),
                           r["model"]) for r in batch]
                cur.executemany(UPSERT_CHUNK, params)
                conn.commit()
                print(f"  loaded {min(i + BATCH_SIZE, len(rows))}/{len(rows)}")
            cur.execute("ANALYZE rag.chunks")
            conn.commit()
            cur.execute("SELECT lang, count(*) FROM rag.chunks "
                        "WHERE tenant_id = %s AND application_id = %s "
                        "AND user_id = %s GROUP BY lang ORDER BY lang",
                        (scope["tenant_id"], scope["application_id"],
                         scope["user_id"]))
            print("Counts now in rag.chunks for this scope:")
            for lang, count in cur.fetchall():
                print(f"  {lang:<8} {count}")
            cur.execute("SELECT count(*) FROM rag.chunks "
                        "WHERE tenant_id = %s AND application_id = %s "
                        "AND user_id = %s",
                        (scope["tenant_id"], scope["application_id"],
                         scope["user_id"]))
            print(f"Total chunks in scope: {cur.fetchone()[0]}")
    finally:
        conn.close()
    print("Done. Next: python verify_db.py")


if __name__ == "__main__":
    main()
