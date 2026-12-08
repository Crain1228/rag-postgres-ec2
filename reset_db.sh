#!/bin/bash
# =====================================================================
# Wipe the RAG database and app roles — run on EC2, as the master user
# aipostgres, when you want a clean rebuild (v1.x -> v2.x).
#
#   chmod +x reset_db.sh
#   ./reset_db.sh
#
# It asks for the RDS endpoint (or set DB_HOST) and the master
# password, then asks you to TYPE the database name `rag_postgres_vec`
# to confirm. Typing anything else aborts and nothing is dropped.
# There is no --yes flag: a bare re-run can never wipe the store.
#
# What it drops (and only this):
#   1. DATABASE rag_postgres_vec (all tables, rows and indexes in it)
#   2. ROLE rag_loader and ROLE rag_reader
# What it does NOT touch:
#   - Any other database in the instance (including the built-in
#     `postgres` database it connects through).
#   - SSM Parameter Store. The loader/reader passwords stay stored
#     there until you re-run setup_db.sh, which overwrites them with
#     the new passwords. Per-application API keys under
#     `/rag-postgres/api-keys/` are also left alone — see the checklist
#     printed at the end if you want a truly clean rebuild.
#   - The EC2 files (.env, .venv, rag-import) or the Mac output.
#     Wiping those is a separate step (tutorial, "Clean rebuild").
# Nothing in this script prints a password to the terminal.
# =====================================================================
set -euo pipefail
cd "$(dirname "$0")"

DB_NAME="rag_postgres_vec"
MASTER_USER="${MASTER_USER:-aipostgres}"

# --- confirmation FIRST, before any connection to the database --------
echo "This will DROP DATABASE $DB_NAME and DROP ROLE rag_loader and rag_reader."
echo "Every chunk, document, tenant and application row in $DB_NAME will be gone."
echo "SSM parameters are NOT deleted by this script (see the checklist at the end)."
read -rp "To confirm, type the database name ($DB_NAME): " CONFIRM
if [ "$CONFIRM" != "$DB_NAME" ]; then
  echo "Aborted: typed name did not match $DB_NAME. Nothing was dropped."
  exit 1
fi

# --- load .env if present (DB_HOST etc.) -------------------------------
if [ -f .env ]; then set -a; source .env; set +a; fi

DB_HOST="${DB_HOST:-}"
if [ -z "$DB_HOST" ] || [ "$DB_HOST" = "url_for_access_aiengiragpostgresdb" ]; then
  read -rp "RDS endpoint (e.g. aiengiragpostgresdb.xxxx.ap-southeast-1.rds.amazonaws.com): " DB_HOST
fi
echo "Instance: aiengiragpostgresdb   Endpoint: $DB_HOST   Master user: $MASTER_USER"

if [ -z "${PGPASSWORD:-}" ]; then
  read -rsp "Password for master user $MASTER_USER: " PGPASSWORD; echo
  export PGPASSWORD
fi
export PGSSLMODE=require

# Connect through the built-in postgres database: you cannot drop a
# database while connected to it.
ADMIN="host=$DB_HOST port=5432 dbname=postgres user=$MASTER_USER sslmode=require"

# --- 1. terminate connections to the target database -------------------
echo "== Terminating connections to $DB_NAME =="
psql "$ADMIN" -v ON_ERROR_STOP=1 -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$DB_NAME' AND pid <> pg_backend_pid();"

# --- 2. drop the database ----------------------------------------------
echo "== Dropping database $DB_NAME =="
psql "$ADMIN" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS $DB_NAME;"

# --- 3. terminate any leftover connections owned by the app roles ------
# (e.g. a loader or Lambda connection to another database), then drop them.
psql "$ADMIN" -v ON_ERROR_STOP=1 -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename IN ('rag_loader', 'rag_reader') AND pid <> pg_backend_pid();"
echo "== Dropping roles rag_loader and rag_reader =="
psql "$ADMIN" -v ON_ERROR_STOP=1 -c "DROP ROLE IF EXISTS rag_loader;"
psql "$ADMIN" -v ON_ERROR_STOP=1 -c "DROP ROLE IF EXISTS rag_reader;"

# --- 4. verify everything is gone --------------------------------------
echo "== Verifying the wipe =="
DB_LEFT=$(psql "$ADMIN" -v ON_ERROR_STOP=1 -t -A -c \
  "SELECT count(*) FROM pg_database WHERE datname = '$DB_NAME';")
ROLES_LEFT=$(psql "$ADMIN" -v ON_ERROR_STOP=1 -t -A -c \
  "SELECT count(*) FROM pg_roles WHERE rolname IN ('rag_loader', 'rag_reader');")
if [ "$DB_LEFT" != "0" ] || [ "$ROLES_LEFT" != "0" ]; then
  echo "ERROR: wipe incomplete (databases left: $DB_LEFT, roles left: $ROLES_LEFT)."
  exit 1
fi
echo "Verified: database $DB_NAME is gone; roles rag_loader and rag_reader are gone."

echo ""
echo "Done. Next: ./setup_db.sh (fresh database, roles and schema),"
echo "then re-seed rag.tenants / rag.applications (tutorial, Part 2, Step 5)."
echo ""
echo "Checklist — what this script did NOT delete:"
echo "  - SSM loader/reader passwords (/rag-postgres/loader-password,"
echo "    /rag-postgres/reader-password): re-running setup_db.sh overwrites"
echo "    them with the new passwords, so no action is needed unless you"
echo "    want the old values gone now (aws ssm delete-parameter)."
echo "  - Per-application API keys (/rag-postgres/api-keys/<application_id>):"
echo "    for a truly clean rebuild, rotate each one — delete it and"
echo "    re-create it with a new value, then update the caller."
echo "    (aws ssm delete-parameter --name <name> --region ap-southeast-1;"
echo "     aws ssm put-parameter --name <name> --type SecureString"
echo "       --value '<new-key>' --region ap-southeast-1)"
