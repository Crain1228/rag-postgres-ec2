#!/bin/bash
# Offline checks for the shell scripts in this package:
#   - bash syntax (reset_db.sh, setup_db.sh)
#   - reset_db.sh refuses a wrong typed confirmation BEFORE touching
#     the database (no psql call at all), and proceeds + verifies the
#     wipe with the right confirmation (against a stub psql)
#   - setup_db.sh contains the v1.x guard (information_schema check)
#   - the rag-embed.service user-adaptation sed produces a correct
#     unit file for a non-ec2-user owner (e.g. ssm-user)
#   - env.example carries the v2.0 scope variables; setup_db.sh's
#     seeding echo still matches the tutorial (rag.tenants insert)
#
# No database, AWS CLI or network needed. Run from anywhere:
#   bash tests/test_shell_scripts.sh
# Exit 0 only if every check passes.
set -euo pipefail
PKG="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PASS=0
check() { # check <name> <command...>
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then PASS=$((PASS + 1)); echo "ok - $name";
  else echo "FAIL - $name"; exit 1; fi
}
check_fails() { # check_fails <name> <command...>
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "FAIL - $name (expected failure, got success)"; exit 1;
  else PASS=$((PASS + 1)); echo "ok - $name"; fi
}

# --- 1. syntax ------------------------------------------------------------
check "bash -n reset_db.sh"  bash -n "$PKG/reset_db.sh"
check "bash -n setup_db.sh"  bash -n "$PKG/setup_db.sh"

# --- 2. reset_db.sh against a stub psql -----------------------------------
# Stub psql: logs every call, prints "0" for the verify count queries.
mkdir -p "$TMP/bin"
cat > "$TMP/bin/psql" <<'STUB'
#!/bin/bash
echo "$@" >> "$PSQL_LOG"
echo "0"
exit 0
STUB
chmod +x "$TMP/bin/psql"
cp "$PKG/reset_db.sh" "$TMP/reset_db.sh"
export PSQL_LOG="$TMP/psql.log" DB_HOST="db.invalid" PGPASSWORD="test-only-not-a-secret"
: > "$PSQL_LOG"
# 2a. wrong confirmation -> exit 1, "Aborted", psql NEVER called
printf 'wrong-name\n' | PATH="$TMP/bin:$PATH" bash "$TMP/reset_db.sh" > "$TMP/out-wrong.txt" 2>&1 || true
grep -q "Aborted" "$TMP/out-wrong.txt"
[ ! -s "$PSQL_LOG" ]
PASS=$((PASS + 1)); echo "ok - reset_db.sh refuses wrong confirmation without calling psql"
# 2b. right confirmation -> proceeds, drops DB + roles, verifies the wipe
printf 'rag_postgres_vec\n' | PATH="$TMP/bin:$PATH" bash "$TMP/reset_db.sh" > "$TMP/out-right.txt" 2>&1
grep -q "Verified: database rag_postgres_vec is gone" "$TMP/out-right.txt"
grep -q "DROP DATABASE IF EXISTS rag_postgres_vec" "$PSQL_LOG"
grep -q "DROP ROLE IF EXISTS rag_loader" "$PSQL_LOG"
grep -q "DROP ROLE IF EXISTS rag_reader" "$PSQL_LOG"
grep -q "SSM" "$TMP/out-right.txt"
PASS=$((PASS + 1)); echo "ok - reset_db.sh wipes + verifies with the right confirmation"

# --- 2b. roles.sql: no DROP ROLE statement (v2.1 live-test finding) -----
# A DROP ROLE cannot drop a role that holds granted privileges, so
# re-running setup_db.sh used to fail at roles.sql. The password must
# instead be reset with ALTER ROLE, outside any DO block (a DO block
# would break psql variable substitution — the v1.0 bug). Comments
# mention DROP ROLE; only a statement line counts, hence the ^ anchor.
check "roles.sql resets the loader password with ALTER ROLE" \
  grep -q "^ALTER ROLE rag_loader WITH LOGIN PASSWORD :'loader_password';" "$PKG/roles.sql"
check "roles.sql resets the reader password with ALTER ROLE" \
  grep -q "^ALTER ROLE rag_reader WITH LOGIN PASSWORD :'reader_password';" "$PKG/roles.sql"
check_fails "roles.sql has no DROP ROLE statement" \
  grep -q "^DROP ROLE" "$PKG/roles.sql"

# --- 3. setup_db.sh v1.x guard --------------------------------------------
check "setup_db.sh contains the v1.x guard query" \
  grep -q "information_schema.columns" "$PKG/setup_db.sh"
check "setup_db.sh guard mentions tenant_id" \
  grep -q "column_name = 'tenant_id'" "$PKG/setup_db.sh"
check "setup_db.sh guard aborts with a reset_db.sh pointer" \
  grep -q "Run ./reset_db.sh first" "$PKG/setup_db.sh"
check "setup_db.sh guard drops nothing itself" \
  grep -q "drops nothing" "$PKG/setup_db.sh"

# --- 4. rag-embed.service user adaptation -----------------------------------
cp "$PKG/rag-embed.service" "$TMP/rag-embed.service"
# NOTE: use OWNER, not $USER — under `set -u` an assignment prefix
# (USER=... sed ...) does not define $USER for the current shell's
# own expansion. Interactive shells do set USER (ssm-user's is
# ssm-user), which is why the tutorial's $USER form works there.
OWNER=ssm-user
sed -i "s|ec2-user|$OWNER|g" "$TMP/rag-embed.service"
check "adapted unit names ssm-user as User" \
  grep -q "^User=ssm-user$" "$TMP/rag-embed.service"
check "adapted unit paths use /home/ssm-user" \
  grep -q "^WorkingDirectory=/home/ssm-user/rag-postgres-ec2$" "$TMP/rag-embed.service"
check_fails "adapted unit has no ec2-user left" \
  grep -q "ec2-user" "$TMP/rag-embed.service"

# --- 5. env.example + setup_db.sh seeding echo ----------------------------
check "env.example has TENANT_ID"    grep -q "^TENANT_ID=" "$PKG/env.example"
check "env.example has APPLICATION_ID" grep -q "^APPLICATION_ID=" "$PKG/env.example"
check "env.example has USER_ID"       grep -q "^USER_ID=" "$PKG/env.example"
check "setup_db.sh seeding echo matches tutorial" \
  grep -q "INSERT INTO rag.tenants" "$PKG/setup_db.sh"

echo ""
echo "All $PASS shell-script checks passed."
