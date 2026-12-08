#!/bin/bash
# =====================================================================
# Create the RAG database, roles and schema on RDS — run ONCE, on EC2,
# as the master user aipostgres.
#
#   chmod +x setup_db.sh
#   ./setup_db.sh
#
# It asks for: the RDS endpoint (or set DB_HOST), the master password,
# and two new passwords (rag_loader, rag_reader). Passwords must be
# letters+digits only, 16+ characters; generate with openssl rand -hex 16.
# It then:
#   1. Creates database rag_postgres_vec (if missing) in the instance
#      aiengiragpostgresdb, connecting first to the built-in postgres db.
#   1a. Refuses to continue if the database still holds v1.x tables
#       (rag.chunks without a tenant_id column) — see the guard below.
#       A v1.x store must be wiped first with ./reset_db.sh, which
#       asks you to type the database name to confirm.
#   2. Creates roles rag_loader / rag_reader (roles.sql).
#   3. Creates the rag schema + tables + HNSW index (schema.sql).
#   4. Optionally stores the two passwords in SSM Parameter Store
#      (SecureString) so EC2/Lambda never keep them in a file.
# Nothing in this script prints a password to the terminal.
# =====================================================================
set -euo pipefail
cd "$(dirname "$0")"

# --- load .env if present (DB_HOST etc.) -------------------------------
if [ -f .env ]; then set -a; source .env; set +a; fi

DB_HOST="${DB_HOST:-}"
if [ -z "$DB_HOST" ] || [ "$DB_HOST" = "url_for_access_aiengiragpostgresdb" ]; then
  read -rp "RDS endpoint (e.g. aiengiragpostgresdb.xxxx.ap-southeast-1.rds.amazonaws.com): " DB_HOST
fi
MASTER_USER="${MASTER_USER:-aipostgres}"
echo "Instance: aiengiragpostgresdb   Endpoint: $DB_HOST   Master user: $MASTER_USER"

if [ -z "${PGPASSWORD:-}" ]; then
  read -rsp "Password for master user $MASTER_USER: " PGPASSWORD; echo
  export PGPASSWORD
fi
export PGSSLMODE=require

# --- 1. database --------------------------------------------------------
echo "== Creating database rag_postgres_vec (if missing) =="
psql "host=$DB_HOST port=5432 dbname=postgres user=$MASTER_USER sslmode=require" \
  -v ON_ERROR_STOP=1 -tc \
  "SELECT 1 FROM pg_database WHERE datname = 'rag_postgres_vec'" | grep -q 1 \
  || psql "host=$DB_HOST port=5432 dbname=postgres user=$MASTER_USER sslmode=require" \
     -v ON_ERROR_STOP=1 -c "CREATE DATABASE rag_postgres_vec;"
echo "Database rag_postgres_vec exists."

# --- guard: refuse to run over a v1.x schema ---------------------------
# v1.x tables have no tenant_id / application_id / user_id columns and
# v1 chunk_ids were computed without the scope, so schema.sql (which
# uses CREATE TABLE IF NOT EXISTS) would silently leave them in place
# and the store would look set up but be unusable. This guard detects
# that state and aborts BEFORE anything is changed — it drops nothing
# itself. It passes on a fresh database (no rag.chunks yet) and on an
# already-v2.x database (rag.chunks has tenant_id), so re-running this
# script is safe. Wipe a v1.x store first with ./reset_db.sh.
echo "== Checking for a v1.x schema (guard) =="
IS_V1=$(psql "host=$DB_HOST port=5432 dbname=rag_postgres_vec user=$MASTER_USER sslmode=require" \
  -v ON_ERROR_STOP=1 -t -A -c \
  "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'rag' AND table_name = 'chunks') AND NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'rag' AND table_name = 'chunks' AND column_name = 'tenant_id');")
if [ "$IS_V1" = "t" ]; then
  echo "ERROR: rag.chunks exists but has no tenant_id column — this is a v1.x database."
  echo "setup_db.sh will not upgrade it in place. Run ./reset_db.sh first"
  echo "(it asks you to type the database name to confirm), then re-run ./setup_db.sh."
  exit 1
fi
echo "Schema check passed (no v1.x tables found)."

# --- 2. passwords for the two app roles ---------------------------------
if [ -z "${RAG_LOADER_PASSWORD:-}" ]; then
  read -rsp "New password for rag_loader (16+ chars, letters+digits only): " RAG_LOADER_PASSWORD; echo
fi
if [ -z "${RAG_READER_PASSWORD:-}" ]; then
  read -rsp "New password for rag_reader (16+ chars, letters+digits only): " RAG_READER_PASSWORD; echo
fi

BASE="host=$DB_HOST port=5432 dbname=rag_postgres_vec user=$MASTER_USER sslmode=require"
echo "== Creating roles (roles.sql) =="
psql "$BASE" -v ON_ERROR_STOP=1 \
  -v loader_password="$RAG_LOADER_PASSWORD" \
  -v reader_password="$RAG_READER_PASSWORD" \
  -f roles.sql

echo "== Creating schema, tables, indexes (schema.sql) =="
psql "$BASE" -v ON_ERROR_STOP=1 -f schema.sql
echo "NOTE (v2.0 multi-tenancy): register each tenant and application"
echo "before loading any of its documents (tutorial, Part 2, Step 5):"
echo "  INSERT INTO rag.tenants (tenant_id, name) VALUES ('tenant-01', 'Tenant One');"
echo "  INSERT INTO rag.applications (application_id, tenant_id, name)"
echo "    VALUES ('app-01', 'tenant-01', 'Application One');"
echo "Clean rebuild from v1.x: run ./reset_db.sh first (typed confirmation),"
echo "then re-run this script. v1 chunk_ids cannot be migrated (see schema.sql header)."

# --- 3. verify ----------------------------------------------------------
psql "$BASE" -v ON_ERROR_STOP=1 -c \
  "SELECT extversion FROM pg_extension WHERE extname='vector';" \
  -c "SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema='rag';"

# --- 4. optional: store passwords in SSM --------------------------------
if [ -n "${LOADER_PASSWORD_PARAM:-}" ] && [ -n "${READER_PASSWORD_PARAM:-}" ]; then
  echo "== Storing passwords in SSM Parameter Store =="
  aws ssm put-parameter --name "$LOADER_PASSWORD_PARAM" --type SecureString \
    --value "$RAG_LOADER_PASSWORD" --overwrite --region ap-southeast-1 >/dev/null
  aws ssm put-parameter --name "$READER_PASSWORD_PARAM" --type SecureString \
    --value "$RAG_READER_PASSWORD" --overwrite --region ap-southeast-1 >/dev/null
  echo "Stored: $LOADER_PASSWORD_PARAM and $READER_PASSWORD_PARAM"
  echo "Set DB_PASSWORD_PARAM=$LOADER_PASSWORD_PARAM in .env (loader)."
  echo "Lambda uses $READER_PASSWORD_PARAM (see Lambda package README)."
else
  echo "NOTE: passwords were NOT stored in SSM. Set LOADER_PASSWORD_PARAM"
  echo "and READER_PASSWORD_PARAM in .env and re-run, or store them by hand:"
  echo "  aws ssm put-parameter --name /rag-postgres/loader-password --type SecureString --value '<password>' --region ap-southeast-1"
  echo "  aws ssm put-parameter --name /rag-postgres/reader-password --type SecureString --value '<password>' --region ap-southeast-1"
fi
echo "Done. Next: python check_setup.py, then python load_embeddings.py"
