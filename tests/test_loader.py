"""Offline unit tests - no PostgreSQL, Ollama or network needed.

Run from the package folder:
  python -m unittest discover -s tests -v
Covers: row validation (the loader's gate before any write),
vector-literal rendering, and the SQL the loader runs (upsert shape).
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db  # noqa: E402
import load_embeddings as loader  # noqa: E402


SCOPE = {"tenant_id": "tenant-01", "application_id": "app-01",
         "user_id": "user-01"}


def good_row(**overrides):
    row = {
        "chunk_id": "abc123", "doc_id": "sourcea",
        "source_file": "sourcea.docx", "section": "Songkran",
        "chunk_index": 0, "lang": "th",
        "tenant_id": "tenant-01", "application_id": "app-01",
        "user_id": "user-01",
        "content": "สงกรานต์เป็นเทศกาลที่มีชื่อเสียงที่สุด",
        "embedding": [0.01] * 1024, "model": "bge-m3", "dim": 1024,
    }
    row.update(overrides)
    return row


class TestValidateRow(unittest.TestCase):
    def test_good_row_passes(self):
        loader.validate_row(good_row(), 1)  # no exception

    def test_wrong_dim_rejected(self):
        with self.assertRaises(ValueError):
            loader.validate_row(good_row(embedding=[0.01] * 768), 1)

    def test_wrong_model_rejected(self):
        with self.assertRaises(ValueError):
            loader.validate_row(good_row(model="nomic-embed-text"), 1)

    def test_non_finite_rejected(self):
        vec = [0.01] * 1024
        vec[0] = float("nan")
        with self.assertRaises(ValueError):
            loader.validate_row(good_row(embedding=vec), 1)

    def test_missing_field_rejected(self):
        row = good_row()
        del row["content"]
        with self.assertRaises(ValueError):
            loader.validate_row(row, 1)

    def test_empty_content_rejected(self):
        with self.assertRaises(ValueError):
            loader.validate_row(good_row(content="   "), 1)

    def test_all_five_languages_accepted(self):
        for lang in ("en", "zh-Hans", "zh-Hant", "th", "vi"):
            loader.validate_row(good_row(lang=lang), 1)

    def test_missing_scope_field_rejected(self):
        for field in ("tenant_id", "application_id", "user_id"):
            row = good_row()
            del row[field]
            with self.assertRaises(ValueError):
                loader.validate_row(row, 1)

    def test_empty_scope_value_rejected(self):
        with self.assertRaises(ValueError):
            loader.validate_row(good_row(user_id="  "), 1)


class TestScope(unittest.TestCase):
    def test_read_rows_rejects_row_from_another_scope(self):
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "embeddings.jsonl"
            rows = [good_row(), good_row(chunk_id="other-scope-row",
                                         tenant_id="tenant-02")]
            path.write_text("\n".join(json.dumps(r) for r in rows),
                            encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                loader.read_rows(path, SCOPE)
            self.assertIn("line 2", str(ctx.exception))
            self.assertIn("tenant-02", str(ctx.exception))

    def test_manifest_scope_mismatch_refuses_load(self):
        import json
        import tempfile
        from pathlib import Path

        class Args:
            tenant, application, user = ("tenant-01", "app-01", "user-01")

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "manifest.json").write_text(json.dumps({
                "model": "bge-m3", "dim": 1024, "total_chunks": 1,
                "scope": {"tenant_id": "tenant-99",
                          "application_id": "app-01",
                          "user_id": "user-01"}}), encoding="utf-8")
            (Path(td) / "embeddings.jsonl").write_text("", encoding="utf-8")
            manifest = loader.check_manifest(Path(td) / "embeddings.jsonl")
            with self.assertRaises(SystemExit):
                loader.resolve_scope(Args(), manifest)

    def test_resolve_scope_falls_back_to_manifest(self):
        import config

        class Args:
            tenant = application = user = ""

        old = (config.TENANT_ID, config.APPLICATION_ID, config.USER_ID)
        try:
            config.TENANT_ID = config.APPLICATION_ID = config.USER_ID = ""
            scope = loader.resolve_scope(Args(), {"scope": dict(SCOPE)})
            self.assertEqual(scope, SCOPE)
        finally:
            (config.TENANT_ID, config.APPLICATION_ID,
             config.USER_ID) = old

    def test_replace_document_deletes_are_scoped(self):
        # A --replace-document delete must carry all three scope
        # columns, or it would delete another scope's document.
        for sql in (loader.DELETE_CHUNKS_FOR_DOC,
                    loader.DELETE_DOCUMENT_FOR_DOC):
            self.assertIn("tenant_id = %s", sql)
            self.assertIn("application_id = %s", sql)
            self.assertIn("user_id = %s", sql)
            self.assertIn("doc_id = %s", sql)


class TestVectorLiteral(unittest.TestCase):
    def test_literal_round_trips(self):
        lit = db.vector_literal([0.5, -0.25, 0.0])
        self.assertEqual(lit, "[0.5,-0.25,0.0]")
        self.assertTrue(lit.startswith("[") and lit.endswith("]"))

    def test_1024_dim_literal(self):
        lit = db.vector_literal([0.01] * 1024)
        self.assertEqual(lit.count(","), 1023)


class TestSqlShape(unittest.TestCase):
    def test_upsert_uses_on_conflict_and_vector_cast(self):
        self.assertIn("ON CONFLICT (chunk_id) DO UPDATE", loader.UPSERT_CHUNK)
        self.assertIn("%s::vector", loader.UPSERT_CHUNK)
        self.assertIn("ON CONFLICT (tenant_id, application_id, user_id, "
                      "doc_id) DO UPDATE", loader.UPSERT_DOCUMENT)

    def test_upserts_carry_the_scope_columns(self):
        for sql in (loader.UPSERT_CHUNK, loader.UPSERT_DOCUMENT):
            self.assertIn("tenant_id", sql)
            self.assertIn("application_id", sql)
            self.assertIn("user_id", sql)

    def test_schema_files_mention_the_contract(self):
        base = Path(__file__).resolve().parent.parent
        schema = (base / "schema.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", schema)
        self.assertIn("vector(1024)", schema)
        self.assertIn("USING hnsw (embedding vector_cosine_ops)", schema)
        self.assertIn("rag.chunks", schema)
        # v2.0 multi-tenancy: registry tables, scope columns, scope indexes
        self.assertIn("CREATE TABLE IF NOT EXISTS rag.tenants", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS rag.applications", schema)
        self.assertIn("UNIQUE (tenant_id, application_id, user_id, doc_id, "
                      "section, chunk_index)", schema)
        self.assertIn("chunks_scope_lang_idx", schema)
        roles = (base / "roles.sql").read_text(encoding="utf-8")
        self.assertIn("rag_loader", roles)
        self.assertIn("rag_reader", roles)
        self.assertNotIn("rag_loader_password", roles.lower().replace("_", " "))


if __name__ == "__main__":
    unittest.main()
