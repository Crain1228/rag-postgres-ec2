-- =====================================================================
-- RAG vector store schema v2.0 — multi-tenant, multi-application,
-- per-user. Run as the master user (aipostgres) against database
-- rag_postgres_vec, AFTER roles.sql has created rag_loader /
-- rag_reader (or run both from setup_db.sh, which does roles first,
-- then this file).
--
--   psql "host=<RDS-ENDPOINT> dbname=rag_postgres_vec user=aipostgres sslmode=require" -f schema.sql
--
-- Isolation model (v2.0): SHARED TABLES, hard boundaries by column.
-- Every row in rag.documents and rag.chunks carries tenant_id,
-- application_id and user_id, and every query — loader, verify and
-- Lambda retrieval — filters on all three. There are no per-tenant
-- schemas, databases or DB roles. The registry tables below are the
-- source of truth for which tenant/application pairs exist: a chunk
-- cannot be loaded for a tenant/application that was never registered
-- (foreign keys), and Lambda refuses a request whose application does
-- not belong to the tenant in the body (403).
--
--   rag.tenants       - one row per tenant (3 tenants in this system)
--   rag.applications  - one row per application (3 per tenant = 9)
--   rag.documents     - one row per source file, PER SCOPE
--   rag.chunks        - one row per chunk, with its bge-m3 vector
--
-- chunk_id is a deterministic SHA-1 of tenant + application + user +
-- source file + section + chunk index (computed on the Mac). The same
-- file loaded for a different tenant, application or user therefore
-- gets different chunk_ids and can never overwrite another scope's
-- rows. Re-loading the same file for the same scope UPDATES the same
-- rows instead of duplicating them.
--
-- Capacity (documented, see tutorial Part 0): soft cap 20,000 chunks
-- per application (~2.6M words), 60,000 per tenant, ~180,000 in this
-- one table — well inside single-table HNSW comfort (~1M chunks).
-- Review at 50,000 chunks per application; revisit the design at
-- 100,000 per application.
--
-- bge-m3 outputs exactly 1024 numbers. The column is vector(1024):
-- PostgreSQL itself rejects any other size, so a wrong model can
-- never silently corrupt the store.
--
-- UPGRADING FROM v1.x: v1 tables have no scope columns and v1
-- chunk_ids were computed without them, so old rows CANNOT be
-- migrated in place. Wipe and reload (tutorial, Part 2, Step 5):
--   DROP TABLE IF EXISTS rag.chunks, rag.documents CASCADE;
-- then re-run setup_db.sh, register the tenants/applications, and
-- re-ingest + reload. Do NOT try to backfill old chunk_ids.
-- (Once on v2.0, emptying the store to start over is a TRUNCATE:
--  TRUNCATE rag.chunks, rag.documents; — that empties data, it does
--  not replace the tables, so it cannot be the v1 -> v2.0 upgrade.)
-- =====================================================================

-- pgvector. On RDS this extension is pre-installed; enabling it needs
-- a member of rds_superuser, which the master user aipostgres is.
-- Check first: SELECT * FROM pg_available_extensions WHERE name='vector';
CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS rag;

-- ---------------------------------------------------------------------
-- Registry: who exists. Register a tenant/application BEFORE loading
-- any of its documents (tutorial, Part 2, Step 5):
--   INSERT INTO rag.tenants (tenant_id, name) VALUES ('tenant-01', 'Tenant One');
--   INSERT INTO rag.applications (application_id, tenant_id, name)
--     VALUES ('app-01', 'tenant-01', 'Application One');
-- Suspended tenants/applications keep their data but Lambda refuses
-- them (403) until re-activated: status = 'suspended'.
CREATE TABLE IF NOT EXISTS rag.tenants (
    tenant_id  TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'suspended')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag.applications (
    application_id TEXT PRIMARY KEY,
    tenant_id      TEXT NOT NULL REFERENCES rag.tenants (tenant_id)
                   ON DELETE CASCADE,
    name           TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'suspended')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, application_id)
);

-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rag.documents (
    tenant_id      TEXT NOT NULL REFERENCES rag.tenants (tenant_id)
                   ON DELETE CASCADE,
    application_id TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    doc_id         TEXT NOT NULL,               -- file stem, e.g. 'sourcea'
    source_file    TEXT NOT NULL,               -- e.g. 'sourcea.docx'
    sha256         TEXT,                        -- from manifest.json
    chunks         INTEGER NOT NULL DEFAULT 0,
    first_seen     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_loaded    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, application_id, user_id, doc_id),
    FOREIGN KEY (tenant_id, application_id)
        REFERENCES rag.applications (tenant_id, application_id)
        ON DELETE CASCADE
);

-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rag.chunks (
    chunk_id       TEXT PRIMARY KEY,  -- SHA-1 of scope + source + section + index
    tenant_id      TEXT NOT NULL REFERENCES rag.tenants (tenant_id)
                   ON DELETE CASCADE,
    application_id TEXT NOT NULL,
    user_id        TEXT NOT NULL,
    doc_id         TEXT NOT NULL,
    source_file    TEXT NOT NULL,     -- e.g. 'sourcea.docx'
    section        TEXT NOT NULL DEFAULT '',  -- heading / sheet + row
    chunk_index    INTEGER NOT NULL,
    lang           TEXT NOT NULL,     -- en, zh-Hans, zh-Hant, th, vi, ...
    content        TEXT NOT NULL,     -- the chunk text, returned to the LLM
    embedding      vector(1024) NOT NULL,  -- bge-m3, L2-normalised by Ollama
    model          TEXT NOT NULL DEFAULT 'bge-m3',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, application_id)
        REFERENCES rag.applications (tenant_id, application_id)
        ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, application_id, user_id, doc_id)
        REFERENCES rag.documents (tenant_id, application_id, user_id, doc_id)
        ON DELETE CASCADE,
    UNIQUE (tenant_id, application_id, user_id, doc_id, section, chunk_index)
);

-- ---------------------------------------------------------------------
-- Indexes.
-- HNSW + cosine is the pgvector recommended index for this workload:
-- fast approximate search with high recall. m=16 / ef_construction=64
-- are the pgvector defaults and are right for up to ~1M chunks.
-- (For >100k chunks, create this index AFTER the bulk load instead:
--  DROP INDEX rag.chunks_embedding_hnsw; ... load ...; re-run the
--  CREATE INDEX below. The tutorial, Part 4, explains why.)
-- The HNSW index stays GLOBAL (one index for all scopes). Every
-- retrieval query filters on tenant_id + application_id + user_id
-- first, so the B-tree scope indexes below are what make the filter
-- cheap; the HNSW index is what makes the vector ordering fast.
CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw
    ON rag.chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Scope filters (every query Lambda and the loader run filters on
-- tenant_id + application_id + user_id; the per-language search also
-- filters on lang, and --replace-document filters on doc_id).
CREATE INDEX IF NOT EXISTS chunks_scope_idx
    ON rag.chunks (tenant_id, application_id, user_id);
CREATE INDEX IF NOT EXISTS chunks_scope_lang_idx
    ON rag.chunks (tenant_id, application_id, user_id, lang);
CREATE INDEX IF NOT EXISTS chunks_scope_doc_idx
    ON rag.chunks (tenant_id, application_id, user_id, doc_id);

-- Optional, for a future keyword (hybrid) search. Leave commented
-- out for now - it costs index space and this system is pure vector.
-- CREATE INDEX IF NOT EXISTS chunks_content_gin
--     ON rag.chunks USING gin (to_tsvector('simple', content));

-- ---------------------------------------------------------------------
-- Grants. The loader writes, the reader only reads. Neither role can
-- CREATE EXTENSION, DROP the table, or touch any other database.
-- (roles.sql creates the roles; these GRANTs are idempotent.)
-- Both roles can SELECT the registry tables: the loader checks the
-- scope is registered before loading, and Lambda looks up the
-- application -> tenant binding to enforce it (403 on mismatch).
-- There are deliberately NO per-tenant DB roles: isolation is by
-- the scope columns + the mandatory WHERE clause in every query.
GRANT USAGE ON SCHEMA rag TO rag_loader, rag_reader;
GRANT SELECT ON rag.tenants, rag.applications TO rag_loader, rag_reader;
GRANT SELECT, INSERT, UPDATE, DELETE ON rag.documents, rag.chunks
    TO rag_loader;
GRANT SELECT ON rag.documents, rag.chunks TO rag_reader;
-- Future tables in this schema inherit the same grants automatically.
ALTER DEFAULT PRIVILEGES IN SCHEMA rag
    GRANT SELECT ON TABLES TO rag_loader, rag_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA rag
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO rag_loader;

-- ---------------------------------------------------------------------
-- Verification queries (run these by hand after setup_db.sh):
--   SELECT extversion FROM pg_extension WHERE extname = 'vector';
--   SELECT count(*) FROM rag.chunks;
--   SELECT tenant_id, application_id, user_id, lang, count(*)
--     FROM rag.chunks GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4;
--   SELECT * FROM rag.tenants; SELECT * FROM rag.applications;
