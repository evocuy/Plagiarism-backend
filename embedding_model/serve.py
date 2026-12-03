from __future__ import annotations

import argparse
import os
from pathlib import Path
from secrets import compare_digest
from typing import Annotated

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from embedding_model.encoder import SentenceEncoder


class EmbeddingRequest(BaseModel):
    model: str
    input: str | Annotated[list[str], Field(min_length=1, max_length=128)]


def create_app(encoder: SentenceEncoder, api_key: str) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    bearer_token = f"Bearer {api_key}".encode()

    @app.post("/v1/embeddings")
    def create_embeddings(request: EmbeddingRequest, authorization: str = Header("")) -> dict:
        if not compare_digest(authorization.encode(), bearer_token):
            raise HTTPException(status_code=401, detail="Token embedding tidak valid.")
        if request.model != encoder.model_id:
            raise HTTPException(status_code=404, detail="Model embedding tidak tersedia.")

        sentences = [request.input] if isinstance(request.input, str) else request.input
        vectors = encoder.encode(sentences)
        return {
            "object": "list",
            "model": encoder.model_id,
            "data": [
                {"object": "embedding", "index": index, "embedding": vector.tolist()}
                for index, vector in enumerate(vectors)
            ],
        }

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    api_key = os.environ.get("EMBED_API_KEY")
    if not api_key:
        parser.error("Set EMBED_API_KEY di proses server embedding.")

    encoder = SentenceEncoder.load(args.checkpoint)
    print(f"EMBED_MODEL={encoder.model_id}", flush=True)
    uvicorn.run(create_app(encoder, api_key), host="127.0.0.1", port=args.port,
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
