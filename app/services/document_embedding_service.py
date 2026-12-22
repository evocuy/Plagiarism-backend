from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.schemas import Document, DocumentChunk
from app.services.document_chunk_service import DocumentChunkService
from app.services.embedding_service import EmbeddingService
from app.services.error_service import EMBEDDING_ERROR, report_error


def embedding_storage_available(connection) -> bool:
    """Check the active PostgreSQL schema before staging chunks or calling the model."""
    return bool(connection.execute(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_attribute
            WHERE attrelid = 'document_chunks'::regclass
              AND attname = 'embedding' AND NOT attisdropped
              AND format_type(atttypid, atttypmod) LIKE 'vector%'
        )
    """)).scalar())


class DocumentEmbeddingService:
    def __init__(
        self,
        embedding_service: Optional[EmbeddingService] = None,
        document_chunk_service: Optional[DocumentChunkService] = None,
        batch_size: int = 32,
    ):
        self.embedding_service = embedding_service or EmbeddingService()
        self.document_chunk_service = document_chunk_service or DocumentChunkService()
        self.batch_size = batch_size

    @staticmethod
    def _body_chunks(document_id: int, db: Session) -> List[DocumentChunk]:
        # Also enforce the cover boundary on old caches, retries and manual reindexing.
        # Unknown page numbers cannot establish that the text came from the body.
        return (
            db.query(DocumentChunk)
            .filter(
                DocumentChunk.document_id == document_id,
                DocumentChunk.chunk_type == "sentence",
                DocumentChunk.page_number > 1,
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .all()
        )

    def summarize_document_embeddings(
        self,
        document: Document,
        db: Session,
    ) -> Dict[str, Any]:
        self.document_chunk_service.get_or_build_sentence_chunks(document, db)
        chunks = self._body_chunks(document.id, db)
        embeddable_chunks = [
            chunk for chunk in chunks
            if chunk.cleaned_text.strip()
        ]
        indexed_chunks = [
            chunk for chunk in embeddable_chunks
            if chunk.embedding_model == self.embedding_service.model
            and chunk.embedding_generated_at is not None
            and not chunk.embedding_error
        ]
        pending_chunks = [
            chunk for chunk in embeddable_chunks
            if (
                chunk.embedding_model != self.embedding_service.model
                or chunk.embedding_generated_at is None
            )
            and not chunk.embedding_error
        ]
        failed_chunks = [
            chunk for chunk in embeddable_chunks
            if chunk.embedding_error
        ]

        return {
            "document_id": document.id,
            "title": document.title,
            "embedding_model": self.embedding_service.model,
            "total_chunks": len(chunks),
            "total_embeddable_chunks": len(embeddable_chunks),
            "total_indexed_chunks": len(indexed_chunks),
            "total_pending_chunks": len(pending_chunks),
            "total_failed_chunks": len(failed_chunks),
        }

    def ensure_document_embeddings(
        self,
        document: Document,
        db: Session,
        refresh_chunks: bool = False,
        refresh_embeddings: bool = False,
        retry_failed: bool = False,
    ) -> Dict[str, Any]:
        if not self.embedding_service.is_configured():
            return {
                "document_id": document.id,
                "title": document.title,
                "embedding_model": self.embedding_service.model,
                "status": "skipped",
                "reason": "embedding_config_not_configured",
            }

        summary = self.summarize_document_embeddings(document, db)
        if (
            not refresh_embeddings
            and summary["total_pending_chunks"] == 0
            and summary["total_failed_chunks"] > 0
            and not retry_failed
        ):
            return {
                **summary,
                "status": "skipped",
                "reason": "previous_embedding_errors",
                "index_result": None,
            }

        if not refresh_embeddings and summary["total_pending_chunks"] == 0 and summary["total_failed_chunks"] == 0:
            return {
                **summary,
                "status": "skipped",
                "reason": "up_to_date",
                "index_result": None,
            }

        index_result = self.index_document_embeddings(
            document=document,
            db=db,
            refresh_chunks=refresh_chunks,
            refresh_embeddings=refresh_embeddings,
            retry_failed=retry_failed,
        )
        # Include earlier failures and remaining batches, not just this attempt.
        summary = self.summarize_document_embeddings(document, db)
        if not summary["total_failed_chunks"] and not summary["total_pending_chunks"]:
            status = "completed"
        elif summary["total_indexed_chunks"]:
            status = "partial"
        else:
            status = "failed"

        return {
            **summary,
            "status": status,
            "reason": "indexed",
            "index_result": index_result,
        }

    def index_document_embeddings(
        self,
        document: Document,
        db: Session,
        refresh_chunks: bool = False,
        refresh_embeddings: bool = False,
        retry_failed: bool = False,
    ) -> Dict[str, Any]:
        self.document_chunk_service.get_or_build_sentence_chunks(
            document,
            db,
            refresh_cache=refresh_chunks,
        )
        chunks = self._body_chunks(document.id, db)

        chunks_to_embed = [
            chunk for chunk in chunks
            if chunk.cleaned_text.strip()
            and (
                refresh_embeddings
                or (retry_failed and chunk.embedding_error)
                or chunk.embedding_model != self.embedding_service.model
                or chunk.embedding_generated_at is None
            )
            and (refresh_embeddings or retry_failed or not chunk.embedding_error)
        ]
        skipped_failed_chunks = [
            chunk for chunk in chunks
            if chunk.cleaned_text.strip()
            and chunk.embedding_error
            and not refresh_embeddings
            and not retry_failed
        ]

        indexed = 0
        failed = []

        for start in range(0, len(chunks_to_embed), self.batch_size):
            batch = chunks_to_embed[start:start + self.batch_size]
            try:
                vectors = self.embedding_service.embed_texts([chunk.cleaned_text for chunk in batch])
            except Exception as err:
                error = report_error(err, EMBEDDING_ERROR, operation="embed_chunk_batch")
                for chunk in batch:
                    self._mark_chunk_embedding_error(chunk, db, error.text)
                failed.extend([
                    {
                        "chunk_id": chunk.id,
                        "chunk_index": chunk.chunk_index,
                        "error": error.text,
                        "error_id": error.error_id,
                    }
                    for chunk in batch
                ])
                break

            for chunk, vector in zip(batch, vectors):
                try:
                    self._store_chunk_embedding(chunk, vector, db)
                    indexed += 1
                except Exception as err:
                    error = report_error(err, EMBEDDING_ERROR, operation="store_chunk_embedding")
                    self._mark_chunk_embedding_error(chunk, db, error.text)
                    failed.append({
                        "chunk_id": chunk.id,
                        "chunk_index": chunk.chunk_index,
                        "error": error.text,
                        "error_id": error.error_id,
                    })

        return {
            "document_id": document.id,
            "title": document.title,
            "embedding_model": self.embedding_service.model,
            "total_chunks": len(chunks),
            "total_pending": len(chunks_to_embed),
            "total_pending_chunks": len(chunks_to_embed),
            "total_indexed": indexed,
            "total_failed": len(failed),
            "total_skipped_failed_chunks": len(skipped_failed_chunks),
            "failed": failed,
        }

    def _store_chunk_embedding(self, chunk: DocumentChunk, vector: List[float], db: Session) -> None:
        generated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.execute(
            text("""
                UPDATE document_chunks
                SET embedding = CAST(:embedding AS vector),
                    embedding_model = :embedding_model,
                    embedding_generated_at = :embedding_generated_at,
                    embedding_error = NULL
                WHERE id = :chunk_id
            """),
            {
                "chunk_id": chunk.id,
                "embedding": self._format_vector_literal(vector),
                "embedding_model": self.embedding_service.model,
                "embedding_generated_at": generated_at,
            },
        )
        db.commit()

    def _mark_chunk_embedding_error(self, chunk: DocumentChunk, db: Session, error: str) -> None:
        db.rollback()
        chunk.embedding_model = self.embedding_service.model
        chunk.embedding_generated_at = None
        chunk.embedding_error = error
        db.add(chunk)
        db.commit()

    def _format_vector_literal(self, vector: List[float]) -> str:
        return "[" + ",".join(str(float(value)) for value in vector) + "]"
