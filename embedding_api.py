"""Query-embedding API on EC2 — the ONLY service Lambda calls on EC2.

Why this exists: the vectors in PostgreSQL were made by bge-m3 on the
Mac. A question must be embedded by the SAME model, or its vector
lands in a different space and matches nothing. Bedrock has no bge-m3,
so EC2 runs Ollama + bge-m3 and serves one endpoint for Lambda.

Run (after `ollama pull bge-m3` on EC2):
  uvicorn embedding_api:app --host 0.0.0.0 --port 8000
Or as a service (tutorial, Part 5): sudo systemctl enable --now rag-embed

Endpoints:
  GET  /health          -> {"status": "ok", "model": "bge-m3", ...} (no key)
  POST /embed           -> {"text": "..."} -> {"embedding": [...1024...]}
                           Requires header: X-API-Key: <EMBED_API_KEY>

Security: bind to 0.0.0.0 ONLY because Lambda (in the same VPC) must
reach it. The EC2 security group must allow port 8000 ONLY from the
Lambda security group — never from 0.0.0.0/0. The API key is a second
lock, not the first. Ollama itself stays on localhost:11434 and is
never exposed.
"""
import requests
from typing import Optional
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

import config

app = FastAPI(title="RAG Embedding API (EC2)", version="1.0.0")


def require_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    if not config.EMBED_API_KEY:
        raise HTTPException(500, "EMBED_API_KEY is not set in .env")
    if x_api_key != config.EMBED_API_KEY:
        raise HTTPException(401, "Missing or wrong X-API-Key header")


class EmbedRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class EmbedBatchRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=32)


def _embed(texts: list[str]) -> list[list[float]]:
    resp = requests.post(
        f"{config.OLLAMA_BASE_URL}/api/embed",
        json={"model": config.EMBED_MODEL, "input": texts},
        timeout=120,
    )
    resp.raise_for_status()
    vectors = resp.json()["embeddings"]
    for v in vectors:
        if len(v) != config.EMBED_DIM:
            raise HTTPException(500, f"Expected {config.EMBED_DIM}-dim "
                                     f"vectors, got {len(v)}")
    return vectors


@app.get("/health")
def health() -> dict:
    try:
        resp = requests.get(f"{config.OLLAMA_BASE_URL}/api/tags", timeout=10)
        resp.raise_for_status()
        names = [m.get("name", "") for m in resp.json().get("models", [])]
        ok = any(n.split(":")[0] == config.EMBED_MODEL for n in names)
        return {"status": "ok" if ok else "degraded",
                "model": config.EMBED_MODEL, "dim": config.EMBED_DIM,
                "ollama_models": names}
    except requests.RequestException as exc:
        return {"status": "degraded", "model": config.EMBED_MODEL,
                "error": str(exc)}


@app.post("/embed", dependencies=[Depends(require_key)])
def do_embed(body: EmbedRequest) -> dict:
    vector = _embed([body.text])[0]
    return {"embedding": vector, "model": config.EMBED_MODEL,
            "dim": config.EMBED_DIM}


@app.post("/embed/batch", dependencies=[Depends(require_key)])
def do_embed_batch(body: EmbedBatchRequest) -> dict:
    vectors = _embed(body.texts)
    return {"embeddings": vectors, "model": config.EMBED_MODEL,
            "dim": config.EMBED_DIM}
