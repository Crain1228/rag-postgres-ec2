"""PASS/FAIL health check for the EC2 side. Run any time:

  python check_setup.py

Checks: Ollama + bge-m3 on this EC2, embedding API health, PostgreSQL
connectivity as rag_loader AND rag_reader, pgvector installed, the
rag.chunks table exists, and the import file is present. Exits 0 only
if everything passes. Does not write anything to the database.
"""
import sys
from pathlib import Path

import requests

import config
import db

PASS, FAIL = "PASS", "FAIL"


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    # Ollama on EC2
    try:
        resp = requests.get(f"{config.OLLAMA_BASE_URL}/api/tags", timeout=10)
        resp.raise_for_status()
        names = [m.get("name", "") for m in resp.json().get("models", [])]
        ok = any(n.split(":")[0] == config.EMBED_MODEL for n in names)
        results.append(("Ollama + bge-m3 on EC2", ok,
                        f"models: {', '.join(names) or '(none)'}"))
    except requests.RequestException as exc:
        results.append(("Ollama + bge-m3 on EC2", False, str(exc)))

    # Embedding API (only if a key is set)
    if config.EMBED_API_KEY:
        try:
            resp = requests.get(
                f"http://127.0.0.1:{config.EMBED_API_PORT}/health", timeout=10)
            results.append(("Embedding API /health", resp.status_code == 200,
                            resp.text[:200]))
        except requests.RequestException as exc:
            results.append(("Embedding API /health", False,
                            f"not running yet? {exc} (start it: "
                            "sudo systemctl start rag-embed)"))
    else:
        results.append(("Embedding API /health", False,
                        "EMBED_API_KEY is not set in .env"))

    # Scope (v2.0): counts below are for this scope when all three
    # IDs are set in .env; with no scope they are whole-store totals
    # (fine here — the store is still empty at this step — but never
    # treat a whole-store count as a per-tenant count).
    scope = {"tenant_id": config.TENANT_ID,
             "application_id": config.APPLICATION_ID,
             "user_id": config.USER_ID}
    scoped = all(scope.values())
    scope_label = (f"{scope['tenant_id']}/{scope['application_id']}/"
                   f"{scope['user_id']}" if scoped else "(not set)")
    results.append(("Scope (tenant/application/user)", True,
                    scope_label + (" — counts below are for this scope"
                                   if scoped else
                                   " — counts below are whole-store totals")))

    # Database, both app roles
    for user in ("rag_loader", "rag_reader"):
        try:
            conn = db.connect(user=user)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT extversion FROM pg_extension "
                                "WHERE extname = 'vector'")
                    row = cur.fetchone()
                    if scoped:
                        cur.execute(
                            "SELECT count(*) FROM rag.chunks "
                            "WHERE tenant_id = %s AND application_id = %s "
                            "AND user_id = %s",
                            (scope["tenant_id"], scope["application_id"],
                             scope["user_id"]))
                        count_label = "chunks in scope"
                    else:
                        cur.execute("SELECT count(*) FROM rag.chunks")
                        count_label = "chunks in rag.chunks"
                    total = cur.fetchone()[0]
                results.append((f"PostgreSQL as {user}", bool(row),
                                f"pgvector {row[0] if row else 'MISSING'}, "
                                f"{total} {count_label}"))
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            results.append((f"PostgreSQL as {user}", False, str(exc)[:300]))

    # Import file
    import_path = Path(config.IMPORT_DIR) / config.IMPORT_FILE
    manifest = Path(config.IMPORT_DIR) / "manifest.json"
    results.append(("Import file present", import_path.exists(),
                    str(import_path) + (" + manifest.json"
                                        if manifest.exists()
                                        else " (manifest.json missing)")))

    for name, passed, detail in results:
        print(f"[{PASS if passed else FAIL}] {name}: {detail}")
    failed = [name for name, passed, _ in results if not passed]
    if failed:
        print(f"\n{len(failed)} check(s) failed: {', '.join(failed)}")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
