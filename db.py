"""PostgreSQL connection helper for the EC2 side.

Password resolution, per user - the two roles have different
passwords, so the user argument matters:
  * rag_reader: READER_PASSWORD_PARAM (SSM SecureString,
    default /rag-postgres/reader-password). DB_PASSWORD is the
    loader's password and is NEVER used for the reader.
  * anyone else (rag_loader): DB_PASSWORD env var / .env
    (first test only), else DB_PASSWORD_PARAM (SSM SecureString).
  Fetched with boto3 at run time, never written to disk.
  The EC2 instance role needs ssm:GetParameter on that name.
  If nothing is set, raise a clear error - never fall back to a
  default password.

Always connects with sslmode=require: RDS requires TLS, and the
password must never cross the VPC in clear text.
"""
import boto3
import psycopg
from typing import Optional

import config


def _password_for(user: str) -> str:
    # rag_reader has its own password, stored under its own SSM name.
    # Never use the loader password for the reader - that is the
    # 'password authentication failed for user rag_reader' failure.
    if user == 'rag_reader':
        if config.READER_PASSWORD_PARAM:
            ssm = boto3.client('ssm', region_name='ap-southeast-1')
            resp = ssm.get_parameter(Name=config.READER_PASSWORD_PARAM,
                                     WithDecryption=True)
            return resp['Parameter']['Value']
        raise RuntimeError(
            'No database password for user rag_reader. Set '
            'READER_PASSWORD_PARAM in .env (default '
            "'/rag-postgres/reader-password').")
    if config.DB_PASSWORD:
        return config.DB_PASSWORD
    if config.DB_PASSWORD_PARAM:
        ssm = boto3.client("ssm", region_name="ap-southeast-1")
        resp = ssm.get_parameter(Name=config.DB_PASSWORD_PARAM,
                                 WithDecryption=True)
        return resp["Parameter"]["Value"]
    raise RuntimeError(
        f"No database password for user '{user}'. Set DB_PASSWORD in "
        ".env, or DB_PASSWORD_PARAM to an SSM Parameter Store name "
        "(see tutorial, Part 2, Step 5).")


def connect(user: Optional[str] = None, database: Optional[str] = None):
    """Return a psycopg connection. Caller owns closing it."""
    user = user or config.DB_USER
    conn = psycopg.connect(
        host=config.DB_HOST,
        port=config.DB_PORT,
        dbname=database or config.DB_NAME,
        user=user,
        password=_password_for(user),
        sslmode=config.DB_SSLMODE,
        connect_timeout=10,
    )
    return conn


def vector_literal(vector: list[float]) -> str:
    """Render a vector as a pgvector literal: '[0.01,0.02,...]'.

    psycopg has no built-in pgvector type in this minimal setup, so the
    loader passes the literal and casts it with ::vector in SQL.
    Floats are formatted with repr() precision (17 significant digits),
    so the stored vector is the same one Ollama returned.
    """
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"
