"""Whole-flow test: embed the query, then search pgvector, exactly
the way the Lambda will.

Usage (on EC2, in this folder):
  python3 e2e_test.py
  python3 e2e_test.py --query "Which festival is the most famous one in Thailand?"
  python3 e2e_test.py --query "宋干节是什么时候？" --top-k 10
  python3 e2e_test.py --tenant tenant-01 --application app-01 --user user-01

This is NOT verify_db.py: verify only runs the single global top-k
search. This script runs the Lambda's full retrieval — global top-k
PLUS per-language top-3, round-robin merged and de-duplicated — so
what you see here is what the Lambda will send to Bedrock.

Steps:
  1. Embed --query with bge-m3 through the local embedding API
     (the same POST Lambda makes; falls back to Ollama directly
     if the API is not running). Checks dim == 1024.
  2. Check PostgreSQL + pgvector, and chunk counts in scope.
  3. Search: global top-k, per-language top-3 for each language in
     scope, merged round-robin (best of each language first).
  4. Print a PASS / FAIL verdict for each step.

Scope comes from --tenant / --application / --user, else TENANT_ID /
APPLICATION_ID / USER_ID in .env. Reads only. Safe to run any time.
"""
import argparse
import sys
import time

import requests

import config
import db

SCOPE_FILTER = "tenant_id = %s AND application_id = %s AND user_id = %s"

SEARCH_GLOBAL = f"""
SELECT chunk_id, doc_id, source_file, section, lang, content,
       1 - (embedding <=> %s::vector) AS similarity
FROM rag.chunks
WHERE {SCOPE_FILTER}
ORDER BY embedding <=> %s::vector
LIMIT %s;
"""

SEARCH_BY_LANG = f"""
SELECT chunk_id, doc_id, source_file, section, lang, content,
       1 - (embedding <=> %s::vector) AS similarity
FROM rag.chunks
WHERE {SCOPE_FILTER} AND lang = %s
ORDER BY embedding <=> %s::vector
LIMIT %s;
"""

LANGUAGES_IN_SCOPE = f"""
SELECT DISTINCT lang FROM rag.chunks
WHERE {SCOPE_FILTER}
ORDER BY lang;
"""


def resolve_scope(args):
    scope = {
        "tenant_id": (args.tenant or config.TENANT_ID).strip(),
        "application_id": (args.application or config.APPLICATION_ID).strip(),
        "user_id": (args.user or config.USER_ID).strip(),
    }
    missing = [k for k, v in scope.items() if not v]
    if missing:
        print("ERROR: e2e test needs a scope (missing: "
              + ", ".join(missing) + ").")
        print("Pass --tenant <id> --application <id> --user <id>, or set")
        print("TENANT_ID / APPLICATION_ID / USER_ID in .env.")
        sys.exit(1)
    return scope


def scope_params(scope):
    return (scope["tenant_id"], scope["application_id"], scope["user_id"])


def row_to_hit(row):
    chunk_id, doc_id, source_file, section, lang, content, sim = row
    return {"chunk_id": chunk_id, "doc_id": doc_id,
            "source_file": source_file, "section": section,
            "lang": lang, "content": content,
            "similarity": round(float(sim), 4)}


def embed_query(text):
    # Same path Lambda uses: POST /embed with X-API-Key.
    if config.EMBED_API_KEY:
        try:
            resp = requests.post(
                f"http://127.0.0.1:{config.EMBED_API_PORT}/embed",
                json={"text": text},
                headers={"X-API-Key": config.EMBED_API_KEY}, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            return data["embedding"], data.get("model", "?")
        except requests.RequestException as exc:
            print(f"Embedding API not reachable ({exc}); "
                  "falling back to Ollama directly.")
    resp = requests.post(f"{config.OLLAMA_BASE_URL}/api/embed",
                         json={"model": config.EMBED_MODEL, "input": [text]},
                         timeout=120)
    resp.raise_for_status()
    return resp.json()["embeddings"][0], config.EMBED_MODEL


def search_global(conn, vector, top_k, scope):
    literal = db.vector_literal(vector)
    with conn.cursor() as cur:
        # Placeholder order: vector (SELECT), tenant/app/user (WHERE),
        # vector (ORDER BY), top_k (LIMIT). Vector FIRST — the v2.0 /
        # v2.3 bug was passing the scope first.
        cur.execute(SEARCH_GLOBAL,
                    (literal, *scope_params(scope), literal, top_k))
        return [row_to_hit(r) for r in cur.fetchall()]


def search_by_language(conn, vector, lang, per_language, scope):
    literal = db.vector_literal(vector)
    with conn.cursor() as cur:
        cur.execute(SEARCH_BY_LANG,
                    (literal, *scope_params(scope), lang, literal,
                     per_language))
        return [row_to_hit(r) for r in cur.fetchall()]


def merge_multilingual(per_lang, global_hits, limit=15):
    """Round-robin merge, same as the Lambda: best of each language
    first, then the next best of each, then remaining global hits."""
    merged = []
    seen = set()

    def add(hit):
        if len(merged) < limit and hit["chunk_id"] not in seen:
            seen.add(hit["chunk_id"])
            merged.append(hit)

    rounds = max((len(v) for v in per_lang.values()), default=0)
    for i in range(rounds):
        for lang in sorted(per_lang):
            hits = per_lang[lang]
            if i < len(hits):
                add(hits[i])
    for hit in global_hits:
        add(hit)
    return merged[:limit]


def main():
    parser = argparse.ArgumentParser(
        description="End-to-end test: embed + pgvector search")
    parser.add_argument("--query", default="Which festival is the most "
                        "famous one in Thailand?")
    parser.add_argument("--top-k", type=int, default=5,
                        help="global top-k (Lambda default 5)")
    parser.add_argument("--per-language", type=int, default=3,
                        help="top-k per language (Lambda default 3)")
    parser.add_argument("--limit", type=int, default=15,
                        help="merged result cap (Lambda default 15)")
    parser.add_argument("--tenant", default="",
                        help="tenant_id (default: TENANT_ID from .env)")
    parser.add_argument("--application", default="",
                        help="application_id (default: APPLICATION_ID from .env)")
    parser.add_argument("--user", default="",
                        help="user_id (default: USER_ID from .env)")
    args = parser.parse_args()
    scope = resolve_scope(args)
    verdicts = []

    print(f"Scope: tenant={scope['tenant_id']} "
          f"application={scope['application_id']} user={scope['user_id']}")
    print(f"Query: {args.query!r}")

    # ---- Step 1: embed -------------------------------------------------
    print("\n== Step 1: embed the query (bge-m3, via the embedding API) ==")
    t0 = time.time()
    vector, model = embed_query(args.query)
    elapsed = time.time() - t0
    print(f"Model: {model} | dims: {len(vector)} (expect 1024) "
          f"| took {elapsed:.1f}s")
    print(f"First 5 values: {[round(v, 4) for v in vector[:5]]}")
    verdicts.append(("Embedding is 1024-dim bge-m3",
                     len(vector) == 1024 and model == "bge-m3"))

    # ---- Step 2: store --------------------------------------------------
    print("\n== Step 2: check the store ==")
    conn = db.connect(user="rag_reader")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            print("PostgreSQL:", cur.fetchone()[0].split(",")[0])
            cur.execute("SELECT extversion FROM pg_extension "
                        "WHERE extname = 'vector'")
            row = cur.fetchone()
            print("pgvector:", row[0] if row else "NOT INSTALLED")
            verdicts.append(("pgvector installed", bool(row)))
            cur.execute("SELECT count(*) FROM rag.chunks "
                        f"WHERE {SCOPE_FILTER}", scope_params(scope))
            total = cur.fetchone()[0]
            print(f"Total chunks in scope: {total}")
            verdicts.append(("Chunks exist in this scope", total > 0))
            if total == 0:
                print("Store is empty for this scope - run "
                      "load_embeddings.py first (with the same scope).")
                print("\n== Verdict ==")
                for name, ok in verdicts:
                    print(f"[{'PASS' if ok else 'FAIL'}] {name}")
                return
            cur.execute("SELECT lang, count(*) FROM rag.chunks "
                        f"WHERE {SCOPE_FILTER} GROUP BY lang ORDER BY lang",
                        scope_params(scope))
            for lang, count in cur.fetchall():
                print(f"  {lang:<8} {count}")
    finally:
        conn.close()

    # ---- Step 3: search (Lambda's exact retrieval) ----------------------
    print("\n== Step 3: search pgvector (global + per-language, merged) ==")
    conn = db.connect(user="rag_reader")
    try:
        global_hits = search_global(conn, vector, args.top_k, scope)
        print(f"Global top-{args.top_k}: {len(global_hits)} hits")
        per_lang = {}
        with conn.cursor() as cur:
            cur.execute(LANGUAGES_IN_SCOPE, scope_params(scope))
            langs = [r[0] for r in cur.fetchall()]
        for lang in langs:
            per_lang[lang] = search_by_language(
                conn, vector, lang, args.per_language, scope)
            print(f"  {lang}: top-{args.per_language} -> "
                  f"{len(per_lang[lang])} hits")
        merged = merge_multilingual(per_lang, global_hits, limit=args.limit)
    finally:
        conn.close()

    print(f"\nMerged results: {len(merged)} (cap {args.limit})")
    for i, hit in enumerate(merged, 1):
        snippet = " ".join(hit["content"].split())[:160]
        print(f"\n#{i} [{hit['similarity']:.3f}] ({hit['lang']}) "
              f"{hit['source_file']} / {hit['section']}")
        print(f"   {snippet}...")
    verdicts.append(("Search returned results", len(merged) > 0))
    covered = sorted({h["lang"] for h in merged})
    print(f"\nLanguages in merged results: {', '.join(covered)}")
    verdicts.append(("All 5 languages covered", len(covered) == 5))
    if merged:
        verdicts.append(("Top hit similarity > 0.5",
                         merged[0]["similarity"] > 0.5))
    if "festival" in args.query.lower() and "thailand" in args.query.lower():
        top_text = " ".join(h["content"] for h in merged[:3]).lower()
        verdicts.append(("Top results mention Songkran",
                         "songkran" in top_text))

    print("\n== Verdict ==")
    for name, ok in verdicts:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    failed = [n for n, ok in verdicts if not ok]
    if failed:
        print(f"\n{len(failed)} check(s) failed — see above.")
        sys.exit(1)
    print("\nAll checks passed — embed + vector search work end to end.")


if __name__ == "__main__":
    main()
