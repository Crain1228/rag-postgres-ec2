"""Central configuration for the EC2 side. Every setting comes from
the .env file or the environment - nothing is hard-coded, and no
password lives in this file.

Passwords: set DB_PASSWORD directly in .env for a first test, or (the
way the tutorial does it) leave it blank and set DB_PASSWORD_PARAM to
an SSM Parameter Store name, e.g. /rag-postgres/loader-password.
db.py then fetches it with decryption at run time.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# --- PostgreSQL (RDS) ----------------------------------------------------
# RDS instance endpoint. The instance is called aiengiragpostgresdb;
# its endpoint looks like
#   aiengiragpostgresdb.<random>.ap-southeast-1.rds.amazonaws.com
# Paste the real endpoint from the RDS console into .env as DB_HOST.
# The placeholder below is deliberately NOT a real host, so a forgotten
# edit fails loudly instead of connecting somewhere unexpected.
DB_HOST = _get("DB_HOST", "url_for_access_aiengiragpostgresdb")
DB_PORT = int(_get("DB_PORT", "5432"))
DB_NAME = _get("DB_NAME", "rag_postgres_vec")
DB_USER = _get("DB_USER", "rag_loader")  # rag_loader for loading
DB_PASSWORD = _get("DB_PASSWORD", "")
DB_PASSWORD_PARAM = _get("DB_PASSWORD_PARAM", "")  # SSM name, preferred
# SSM name holding the rag_reader password. Used by db.py when it
# connects as rag_reader (check_setup.py, verify_db.py). Defaults to
# the name setup_db.sh stores it under, so .env needs no extra line
# if it was copied from env.example.
READER_PASSWORD_PARAM = _get("READER_PASSWORD_PARAM", "/rag-postgres/reader-password")
DB_SSLMODE = _get("DB_SSLMODE", "require")

PG_SCHEMA = _get("PG_SCHEMA", "rag")
PG_TABLE = _get("PG_TABLE", "chunks")
EMBED_DIM = int(_get("EMBED_DIM", "1024"))  # bge-m3

# --- Scope (multi-tenancy, v2.0) -----------------------------------------
# The scope every load/verify in this package runs under, unless a
# --tenant / --application / --user flag overrides it on the command
# line. Must match the scope stamped on the Mac output (manifest.json)
# and the rows registered in rag.tenants / rag.applications. A load
# whose scope disagrees with its manifest is refused outright.
TENANT_ID = _get("TENANT_ID", "")
APPLICATION_ID = _get("APPLICATION_ID", "")
USER_ID = _get("USER_ID", "")

# --- Import file (copied from the Mac - see tutorial, Part 4) ------------
IMPORT_DIR = _get("IMPORT_DIR", str(BASE_DIR / "rag-import"))
IMPORT_FILE = _get("IMPORT_FILE", "embeddings.jsonl")

# --- Ollama on this EC2 (query embeddings - same model as the Mac) ------
OLLAMA_BASE_URL = _get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
EMBED_MODEL = _get("EMBED_MODEL", "bge-m3")

# --- Embedding API (this EC2 serves Lambda) -------------------------------
EMBED_API_KEY = _get("EMBED_API_KEY", "")
EMBED_API_HOST = _get("EMBED_API_HOST", "0.0.0.0")
EMBED_API_PORT = int(_get("EMBED_API_PORT", "8000"))
