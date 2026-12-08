-- =====================================================================
-- Least-privilege roles for the RAG system.
-- Run as the master user (aipostgres) against rag_postgres_vec.
-- setup_db.sh passes the passwords in as psql variables, so this file
-- contains NO real password:
--
--   psql ... -v loader_password="<secret>" \
--            -v reader_password="<secret>" -f roles.sql
--
-- Password rule for this file: letters and digits only, no quotes,
-- at least 16 characters. Generate with:  openssl rand -hex 16
-- Store the two passwords in SSM Parameter Store (SecureString) right
-- after creating them - setup_db.sh does this for you if you give it
-- the parameter names. Never paste them into chat, email or a ticket.
--
-- WHY THIS FILE LOOKS THIS WAY (read before editing it):
-- psql substitutes :variables ONLY in plain SQL text. Inside a
-- DO $$ ... $$ block the text is a quoted string, so psql sends the
-- literal ":loader_password" to the server and PostgreSQL fails with
--   psql:roles.sql:26: error: syntax error at or near ":"
-- That is what the first version of this file did (v1.0). The v1.1
-- fix moved the password out of the DO block — but it used
-- DROP ROLE IF EXISTS + CREATE ROLE, and that breaks on a re-run:
-- schema.sql grants privileges TO these roles, and PostgreSQL
-- refuses to drop a role that still holds granted privileges
-- ("role rag_loader cannot be dropped because some objects depend
-- on it"). The v2.1 live test caught exactly that: re-running
-- setup_db.sh on an existing v2 database failed at this file.
-- So the rule now is: the DO block only tests whether the role
-- exists and creates it, with NO password and NO variables inside
-- it; the password is always set OUTSIDE the DO block, with
-- ALTER ROLE ... PASSWORD :'...' (psql's quoted-literal form, which
-- turns the variable into 'secret' safely). Re-running this file
-- therefore keeps both roles (and their grants) and just resets
-- both passwords — that is intended, and it is why setup_db.sh
-- re-stores them in SSM. Do NOT "improve" the password back into
-- a DO block, and do NOT "simplify" this back to DROP ROLE.
-- =====================================================================

-- The loader runs on EC2 (load_embeddings.py). It writes chunks.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_loader') THEN
        CREATE ROLE rag_loader LOGIN;
    END IF;
END
$$;
ALTER ROLE rag_loader WITH LOGIN PASSWORD :'loader_password';

-- The reader is used by AWS Lambda (handler.py). It only reads.
-- If this password ever leaks, the worst case is read-only access to
-- the RAG chunks - it cannot change or delete anything.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rag_reader') THEN
        CREATE ROLE rag_reader LOGIN;
    END IF;
END
$$;
ALTER ROLE rag_reader WITH LOGIN PASSWORD :'reader_password';

-- Neither role may create databases, create other roles, or log in
-- with superuser rights. (LOGIN is the only privilege they get here;
-- schema.sql grants exactly the table access each one needs.)
-- The master user aipostgres keeps full admin rights and is the only
-- role that runs schema changes.
