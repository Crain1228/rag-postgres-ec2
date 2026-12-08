"""Verify the loaded store end-to-end, as the read-only rag_reader.

Usage:
  python verify_db.py
  python verify_db.py --query "Which festival is the most famous one in Thailand?"
  python verify_db.py --query "宋干节是什么时候？" --top-k 10
  python verify_db.py --tenant tenant-01 --application app-01 --user user-01

Scope (v2.0): counts and searches are filtered to ONE tenant /
application / user — the same scope Lambda will enforce for that
caller. The scope comes from --tenant / --application / --user, else
TENANT_ID / APPLICATION_ID / USER_ID in .env. It is required: an
unscoped count would mix every tenant's data, which is exactly what
v2.0 exists to prevent.

What it checks:
  1. PostgreSQL version + pgvector version.
  2. Row counts for this scope: total + per language.
  3. A real vector search: embeds --query with the EC2 Ollama bge-m3
     (via the local embedding API if it is running, else Ollama
     directly), runs the same scoped cosine query Lambda will run, and
     prints the top-k chunks with language + similarity.
     Expect Songkran in several languages for the default question.

Reads only. Safe to run any time.
"""
import argparse
import sys

import requests

import config
import db

SCOPE_FILTER = "tenant_id = %s AND application_id = %s AND user_id = %s"

SEARCH_SQL = f"""
SELECT chunk_id, doc_id, source_file, section, lang, content,
       1 - (embedding <=> %s::vector) AS similarity
FROM rag.chunks
WHERE {SCOPE_FILTER}
ORDER BY embedding <=> %s::vector
LIMIT %s;
"""

SEARCH_SQL_LANG = f"""
SELECT chunk_id, doc_id, source_file, section, lang, content,
       1 - (embedding <=> %s::vector) AS similarity
FROM rag.chunks
WHERE {SCOPE_FILTER} AND lang = %s
ORDER BY embedding <=> %s::vector
LIMIT %s;
"""


def resolve_scope(args) -> dict:
    scope = {
        "tenant_id": (args.tenant or config.TENANT_ID).strip(),
        "application_id": (args.application or config.APPLICATION_ID).strip(),
        "user_id": (args.user or config.USER_ID).strip(),
    }
    missing = [k for k, v in scope.items() if not v]
    if missing:
        print("ERROR: verify needs a scope (missing: "
              + ", ".join(missing) + ").")
        print("Pass --tenant <id> --application <id> --user <id>, or set")
        print("TENANT_ID / APPLICATION_ID / USER_ID in .env. Counts and")
        print("searches are always scoped in v2.0 — there is no whole-store")
        print("verify any more, because a whole-store read would cross")
        print("tenant boundaries.")
        sys.exit(1)
    return scope


def scope_params(scope: dict) -> tuple:
    return (scope["tenant_id"], scope["application_id"], scope["user_id"])


def embed_query(text: str) -> list[float]:
    # Prefer the embedding API (same path Lambda uses); fall back to
    # Ollama directly if the API is not running yet.
    if config.EMBED_API_KEY:
        try:
            resp = requests.post(
                f"http://127.0.0.1:{config.EMBED_API_PORT}/embed",
                json={"text": text},
                headers={"X-API-Key": config.EMBED_API_KEY}, timeout=60)
            resp.raise_for_status()
            return resp.json()["embedding"]
        except requests.RequestException as exc:
            print(f"Embedding API not reachable ({exc}); "
                  "falling back to Ollama directly.")
    resp = requests.post(f"{config.OLLAMA_BASE_URL}/api/embed",
                         json={"model": config.EMBED_MODEL, "input": [text]},
                         timeout=120)
    resp.raise_for_status()
    return resp.json()["embeddings"][0]


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify rag.chunks")
    parser.add_argument("--query", default="Which festival is the most "
                        "famous one in Thailand?")
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument("--tenant", default="",
                        help="tenant_id to verify (default: TENANT_ID from .env)")
    parser.add_argument("--application", default="",
                        help="application_id to verify (default: APPLICATION_ID from .env)")
    parser.add_argument("--user", default="",
                        help="user_id to verify (default: USER_ID from .env)")
    args = parser.parse_args()
    scope = resolve_scope(args)
    print(f"Scope: tenant={scope['tenant_id']} "
          f"application={scope['application_id']} user={scope['user_id']}")

    conn = db.connect(user="rag_reader")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            print("PostgreSQL:", cur.fetchone()[0].split(",")[0])
            cur.execute("SELECT extversion FROM pg_extension "
                        "WHERE extname = 'vector'")
            row = cur.fetchone()
            print("pgvector:", row[0] if row else "NOT INSTALLED")
            cur.execute("SELECT count(*) FROM rag.chunks "
                        f"WHERE {SCOPE_FILTER}", scope_params(scope))
            total = cur.fetchone()[0]
            print(f"Total chunks in scope: {total}")
            if total == 0:
                print("Store is empty for this scope - run "
                      "load_embeddings.py first (with the same scope).")
                return
            cur.execute("SELECT lang, count(*) FROM rag.chunks "
                        f"WHERE {SCOPE_FILTER} GROUP BY lang ORDER BY lang",
                        scope_params(scope))
            for lang, count in cur.fetchall():
                print(f"  {lang:<8} {count}")
    finally:
        conn.close()

    print(f"\nQuery: {args.query!r}")
    vector = embed_query(args.query)
    print(f"Query vector: {len(vector)} dims (expect 1024)")
    literal = db.vector_literal(vector)
    conn = db.connect(user="rag_reader")
    try:
        with conn.cursor() as cur:
            cur.execute(SEARCH_SQL,
                        (literal, *scope_params(scope), literal, literal, args.top_k))
            rows = cur.fetchall()
            langs = sorted({r[4] for r in rows})
            print(f"Top {len(rows)} results, languages: {', '.join(langs)}")
            for chunk_id, doc_id, source, section, lang, content, sim in rows:
                snippet = " ".join(content.split())[:160]
                print(f"\n[{sim:.3f}] ({lang}) {source} / {section}")
                print(f"  {snippet}...")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
