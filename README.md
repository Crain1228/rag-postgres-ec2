# RAG Chatbot — EC2 side (PostgreSQL/pgvector loader + embedding API)

Everything that runs on the EC2 instance for the RAG chatbot in the
tutorial "RAG Chatbot — bge-m3 + Amazon PostgreSQL (pgvector)".

## What runs where

| Piece | Where |
|---|---|
| PostgreSQL + pgvector | Amazon RDS, instance `aiengiragpostgresdb`, database `rag_postgres_vec` |
| This package: loader + embedding API | EC2 (Amazon Linux 2023) |
| Ollama + bge-m3 (query embeddings) | EC2, native install, port 11434 (localhost only) |
| Orchestration + LLM | AWS Lambda + Bedrock Nova Lite (separate package) |

There is already an SSM link between this EC2 and the database:
connect to EC2 with Session Manager, and the EC2 security group can
already reach the RDS endpoint on port 5432. This package does not
set up that link — it uses it.

## Quick start (on EC2)

```bash
# 0. Prereqs on EC2: Python 3.11+, psql, Ollama
sudo dnf install -y postgresql15 python3.11
curl -fsSL https://ollama.com/install.sh | sh
ollama pull bge-m3

# 1. Python environment
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then edit DB_HOST + EMBED_API_KEY
chmod +x setup_db.sh

# 2. Create database + roles + schema (ONCE, as master user aipostgres)
./setup_db.sh
#    then register the tenants and applications that will own data
#    (tutorial, Part 2, Step 5) — a load for an unregistered scope
#    is refused. Clean rebuild from v1.x: ./reset_db.sh first (it
#    asks you to type the database name to confirm), then
#    ./setup_db.sh; v1 chunk_ids cannot be migrated. setup_db.sh
#    refuses to run over v1.x tables — that is the guard, not a bug.

# 3. Health check
python check_setup.py

# 4. Load the Mac output (already copied to ./rag-import/)
#    Scope comes from --tenant/--application/--user, else .env, else
#    the manifest.json that travelled with the file. A file whose
#    scope disagrees with the load scope is refused.
python load_embeddings.py --dry-run
python load_embeddings.py

# 5. Verify: counts per language + a real vector search (scoped)
python verify_db.py
python verify_db.py --query "Which festival is the most famous one in Thailand?"

# 6. Start the embedding API Lambda will call
#    First adapt the unit to the user who owns this package
#    (ships as ec2-user; use ssm-user if that is your login user):
sed -i "s|ec2-user|$USER|g" rag-embed.service
cat rag-embed.service   # check User= and the paths name your user
sudo cp rag-embed.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rag-embed
curl http://127.0.0.1:8000/health
```

## Files

| File | Job |
|---|---|
| `config.py` / `db.py` | Settings + PostgreSQL connection (SSM password, `sslmode=require`) |
| `schema.sql` | `CREATE EXTENSION vector`, schema `rag`, tables `documents` + `chunks`, HNSW index, grants |
| `roles.sql` | Least-privilege roles `rag_loader` (write) and `rag_reader` (read-only) |
| `setup_db.sh` | One-time setup: create database, roles, schema, store passwords in SSM (refuses to run over v1.x tables — see `reset_db.sh`) |
| `reset_db.sh` | Wipe the database + app roles for a clean rebuild (typed confirmation required; never deletes SSM parameters) |
| `load_embeddings.py` | Stream `embeddings.jsonl` → upsert into `rag.chunks` (validates manifest first) |
| `verify_db.py` | Read-only check: versions, counts per language, live vector search |
| `embedding_api.py` | FastAPI `/embed` for Lambda (Ollama bge-m3, `X-API-Key`) |
| `rag-embed.service` | systemd unit for the embedding API |
| `check_setup.py` | PASS/FAIL health check for every piece |
| `rag-import/` | Put the Mac `output/` folder here (empty in the zip) |
| `tests/test_loader.py` | Offline tests for validation, SQL and vector literals |

## Schema (summary — full SQL is in schema.sql)

```sql
CREATE EXTENSION vector;
CREATE TABLE rag.tenants (
  tenant_id TEXT PRIMARY KEY, name TEXT,
  status TEXT DEFAULT 'active');           -- registry: who exists
CREATE TABLE rag.applications (
  application_id TEXT PRIMARY KEY,
  tenant_id TEXT REFERENCES rag.tenants,
  name TEXT, status TEXT DEFAULT 'active'); -- registry: which app belongs to which tenant
CREATE TABLE rag.documents (
  tenant_id TEXT, application_id TEXT, user_id TEXT,
  doc_id TEXT, source_file TEXT, sha256 TEXT,
  chunks INT, first_seen TIMESTAMPTZ, last_loaded TIMESTAMPTZ,
  PRIMARY KEY (tenant_id, application_id, user_id, doc_id));
CREATE TABLE rag.chunks (
  chunk_id TEXT PRIMARY KEY,                 -- SHA-1 of scope + source + section + index
  tenant_id TEXT, application_id TEXT, user_id TEXT,
  doc_id TEXT, source_file TEXT, section TEXT, chunk_index INT, lang TEXT,
  content TEXT, embedding vector(1024) NOT NULL,
  model TEXT DEFAULT 'bge-m3', created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ,
  UNIQUE (tenant_id, application_id, user_id, doc_id, section, chunk_index));
CREATE INDEX chunks_embedding_hnsw
  ON rag.chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_scope_lang_idx
  ON rag.chunks (tenant_id, application_id, user_id, lang);
```

Capacity (v2.0): soft cap 20,000 chunks per application (~2.6M
words), 60,000 per tenant, ~180,000 in this one table. Review at
50,000 chunks per application; revisit the design at 100,000.

## Roles (summary — full SQL is in roles.sql + schema.sql)

| Role | Used by | Can do |
|---|---|---|
| `aipostgres` (master) | You, once, in `setup_db.sh` | Everything; the only role that changes the schema |
| `rag_loader` | `load_embeddings.py` on EC2 | SELECT/INSERT/UPDATE/DELETE on `rag.documents`, `rag.chunks` |
| `rag_reader` | AWS Lambda | SELECT only on `rag.documents`, `rag.chunks` |

## Security notes

- The embedding API binds `0.0.0.0:8000` so Lambda in the same VPC
  can reach it. Its security group must allow port 8000 **only from
  the Lambda security group** — never from `0.0.0.0/0`. The
  `X-API-Key` header is a second lock, not the first.
- Ollama stays on `localhost:11434` and is never exposed.
- Passwords live in SSM Parameter Store (SecureString), not in files.
  `.env` holds only the parameter *name*.
- `load_embeddings.py` has no truncate-all flag. Re-loading the same
  file updates rows (same `chunk_id`); to replace one document use
  `--replace-document <doc_id>` — the delete is scoped to the load's
  tenant/application/user, so the same document under another scope
  is untouched.
- Scope is a hard boundary: every load, count and search in this
  package filters on `tenant_id` + `application_id` + `user_id`.
  There is no unscoped read of `rag.chunks` in v2.0.
