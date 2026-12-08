-- =====================================================================
-- Register the tenants and applications (v2.2) — run ONCE per scope,
-- on EC2, as the master user aipostgres, AFTER ./setup_db.sh:
--
--   export PGPASSWORD='<master password>'   # asked once, not stored
--   psql "host=<RDS-ENDPOINT> dbname=rag_postgres_vec user=aipostgres sslmode=require" \
--     -v ON_ERROR_STOP=1 -f seed_registry.sql
--
-- (Or type the master password when psql asks for it — do not put a
-- real password in a file. The <RDS-ENDPOINT> is the endpoint from
-- the RDS console, the same value as DB_HOST in .env.)
--
-- EDIT THE IDs FIRST if your real tenant / application IDs differ
-- from the examples below. The three strings for one scope must be
-- IDENTICAL — same spelling, same case, no trailing spaces — in all
-- five places: (1) the Mac .env, (2) the Mac ingest flags
-- --tenant / --application / --user, (3) the EC2 .env
-- (TENANT_ID / APPLICATION_ID / USER_ID), (4) this file, and
-- (5) every Lambda /chat request body. The loader prints the scope
-- it is about to use ("Scope: tenant=... application=... user=...")
-- and refuses a load for a scope that is not registered here, so if
-- a load fails with "tenant ... is not registered", compare that
-- Scope line with the rows below before anything else.
--
-- Application IDs are globally unique here on purpose: app-01..03
-- belong to tenant-01, app-04..06 to tenant-02, app-07..09 to
-- tenant-03. An application belongs to exactly one tenant.
--
-- Safe to re-run: every INSERT uses ON CONFLICT DO NOTHING, so
-- re-running this file changes nothing and never raises a
-- duplicate-key error. To rename an ID, do not edit it here and
-- re-run — delete the old row and insert the new one (chunks loaded
-- under the old ID stay under the old ID).
-- =====================================================================

-- --- tenants ----------------------------------------------------------
INSERT INTO rag.tenants (tenant_id, name) VALUES ('tenant-01', 'Tenant One')
  ON CONFLICT (tenant_id) DO NOTHING;
INSERT INTO rag.tenants (tenant_id, name) VALUES ('tenant-02', 'Tenant Two')
  ON CONFLICT (tenant_id) DO NOTHING;
INSERT INTO rag.tenants (tenant_id, name) VALUES ('tenant-03', 'Tenant Three')
  ON CONFLICT (tenant_id) DO NOTHING;

-- --- applications: tenant-01 -----------------------------------------
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-01', 'tenant-01', 'Application One')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-02', 'tenant-01', 'Application Two')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-03', 'tenant-01', 'Application Three')
  ON CONFLICT (application_id) DO NOTHING;

-- --- applications: tenant-02 -----------------------------------------
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-04', 'tenant-02', 'Application Four')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-05', 'tenant-02', 'Application Five')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-06', 'tenant-02', 'Application Six')
  ON CONFLICT (application_id) DO NOTHING;

-- --- applications: tenant-03 -----------------------------------------
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-07', 'tenant-03', 'Application Seven')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-08', 'tenant-03', 'Application Eight')
  ON CONFLICT (application_id) DO NOTHING;
INSERT INTO rag.applications (application_id, tenant_id, name)
  VALUES ('app-09', 'tenant-03', 'Application Nine')
  ON CONFLICT (application_id) DO NOTHING;

-- --- verify: expect 3 tenants, 9 applications, all status 'active' ---
SELECT * FROM rag.tenants ORDER BY 1;
SELECT application_id, tenant_id, status FROM rag.applications ORDER BY 2, 1;
