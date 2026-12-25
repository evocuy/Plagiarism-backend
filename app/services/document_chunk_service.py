from collections import defaultdict, deque
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from app.models.schemas import Document, DocumentChunk
from app.services.document_text_service import DocumentTextService
from app.services.pdf_limits import PDFLimitExceeded, PDFProcessingLimits
from app.services.pdf_storage import is_minio_reference, verified_pdf_source
from app.services.pdf_service import PDFService, PDF_EXTRACTION_VERSION
from app.services.repository_policy_service import is_comparison_source
from app.services.similarity_service import SimilarityService


class DocumentChunkService:
    def __init__(
        self,
        pdf_service: Optional[PDFService] = None,
        similarity_service: Optional[SimilarityService] = None,
    ):
        self.pdf_service = pdf_service or PDFService()
        self.similarity_service = similarity_service or SimilarityService()
        self.limits = PDFProcessingLimits.from_environment()

    def get_or_build_sentence_chunks(
        self,
        document: Document,
        db: Session,
        refresh_cache: bool = False,
    ) -> List[Dict[str, Any]]:
        metadata = document.extraction_metadata or {}
        if not refresh_cache and metadata.get("chunk_extraction_version") == PDF_EXTRACTION_VERSION:
            # A current extraction may intentionally contain no body sentences.
            return self._format_chunks(self._get_existing_chunks(document, db))

        # Extract/validate first: a failed refresh must not erase a usable cache.
        # Old versions still raise instead of returning heading-bearing chunks.
        # Upgrade both caches from the same verified download. Scoring would
        # otherwise fetch the same object again after candidate selection.
        extracted = None
        with verified_pdf_source(document.file_path, document.content_sha256) as source:
            if (is_minio_reference(document.file_path) and document.content_sha256
                    and is_comparison_source(document)
                    and metadata.get("text_extraction_version") != PDF_EXTRACTION_VERSION):
                extracted = self.pdf_service.extract_text_from_pdf(source, document_type=document.document_type)
                sentences = self.pdf_service.sentences_from_extraction(extracted)
                cleaned_text = self.similarity_service.clean_text(extracted["full_text"])
            else:
                sentences = self.pdf_service.extract_sentences_with_pages(
                    source, document_type=document.document_type,
                )
        if len(sentences) > self.limits.max_chunks:
            raise PDFLimitExceeded("Jumlah potongan teks PDF melebihi batas pemrosesan.")

        chunk_records = []
        for item in sentences:
            raw_text = (item.get("sentence") or "").strip()
            if not raw_text:
                continue

            cleaned_text = self.similarity_service.clean_text(raw_text)
            if not cleaned_text.strip():
                continue

            chunk_records.append(
                DocumentChunk(
                    document_id=document.id,
                    chunk_type="sentence",
                    chapter=item.get("chapter"),
                    page_number=item.get("page"),
                    page_start_position=item.get("page_start_position"),
                    page_end_position=item.get("page_end_position"),
                    chunk_index=len(chunk_records),
                    raw_text=raw_text,
                    cleaned_text=cleaned_text,
                )
            )

        try:
            # Workers can extract the same source concurrently. Recheck under
            # the document row lock before deleting or inserting its chunks.
            db.refresh(document, attribute_names=["extraction_metadata"], with_for_update=True)
            metadata = document.extraction_metadata or {}
            if not refresh_cache and metadata.get("chunk_extraction_version") == PDF_EXTRACTION_VERSION:
                chunks = self._format_chunks(self._get_existing_chunks(document, db))
                db.commit()
                return chunks
            if refresh_cache or metadata.get("chunk_extraction_version") is None:
                self._delete_existing_chunks(document, db)
            else:
                chunk_records = self._reuse_unchanged_chunks(document, db, chunk_records)
            db.add_all(chunk_records)
            if extracted is not None and metadata.get("text_extraction_version") != PDF_EXTRACTION_VERSION:
                DocumentTextService.stage_extracted_text(document, extracted, cleaned_text)
            document.extraction_metadata = {
                **(document.extraction_metadata or {}),
                "chunk_extraction_version": PDF_EXTRACTION_VERSION,
            }
            db.add(document)
            db.commit()
        except Exception:
            db.rollback()
            raise

        return self._format_chunks(chunk_records)

    def _reuse_unchanged_chunks(
        self, document: Document, db: Session, replacements: Sequence[DocumentChunk],
    ) -> List[DocumentChunk]:
        """Keep vectors for unchanged sentences during automatic cache upgrades."""
        def identity(chunk):
            return (chunk.page_number, chunk.page_start_position, chunk.page_end_position,
                    chunk.raw_text, chunk.cleaned_text)

        existing = defaultdict(deque)
        for chunk in self._get_existing_chunks(document, db):
            existing[identity(chunk)].append(chunk)

        result = []
        for new in replacements:
            matching = existing.get(identity(new))
            if matching:
                chunk = matching.popleft()
                chunk.chapter = new.chapter
                chunk.chunk_index = new.chunk_index
                result.append(chunk)
            else:
                result.append(new)

        for remaining in existing.values():
            for chunk in remaining:
                db.delete(chunk)
        return result

    def to_reference_corpus(
        self,
        chunks: Sequence[Dict[str, Any]],
        matched_source: str,
        source_document_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return [
            {
                "clean": chunk["clean"],
                "sentence": chunk["sentence"],
                "matched_source": matched_source,
                "source_document_id": source_document_id,
                "source_chunk_index": chunk.get("chunk_index"),
                "source_page": chunk.get("page"),
                "chapter": chunk.get("chapter"),
                **{
                    f"source_{key}": chunk[key]
                    for key in ("page_start_position", "page_end_position")
                    if chunk.get(key) is not None
                },
            }
            for chunk in chunks
            if (chunk.get("clean") or "").strip()
        ]

    def _get_existing_chunks(self, document: Document, db: Session) -> List[DocumentChunk]:
        chunks = (
            db.query(DocumentChunk)
            .filter(
                DocumentChunk.document_id == document.id,
                DocumentChunk.chunk_type == "sentence",
            )
            .order_by(DocumentChunk.chunk_index.asc())
            .limit(self.limits.max_chunks + 1)
            .all()
        )
        if len(chunks) > self.limits.max_chunks:
            raise PDFLimitExceeded("Jumlah potongan teks tersimpan melebihi batas pemrosesan.")
        return chunks

    def _delete_existing_chunks(self, document: Document, db: Session) -> None:
        (
            db.query(DocumentChunk)
            .filter(DocumentChunk.document_id == document.id)
            .delete(synchronize_session="fetch")
        )

    def _format_chunks(self, chunks: Sequence[Any]) -> List[Dict[str, Any]]:
        return [
            {
                "page": chunk.page_number,
                "chapter": chunk.chapter,
                "sentence": chunk.raw_text,
                "clean": chunk.cleaned_text,
                "chunk_index": chunk.chunk_index,
                "page_start_position": chunk.page_start_position,
                "page_end_position": chunk.page_end_position,
            }
            for chunk in chunks
        ]
