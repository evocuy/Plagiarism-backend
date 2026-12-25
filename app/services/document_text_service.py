from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.models.schemas import Document
from app.services.pdf_storage import verified_pdf_source
from app.services.pdf_service import PDFService, PDF_EXTRACTION_VERSION
from app.services.similarity_service import SimilarityService
from app.services.error_service import TEXT_ERROR, report_error


class DocumentTextService:
    def __init__(
        self,
        pdf_service: Optional[PDFService] = None,
        similarity_service: Optional[SimilarityService] = None,
    ):
        self.pdf_service = pdf_service or PDFService()
        self.similarity_service = similarity_service or SimilarityService()

    def get_or_extract_text(
        self,
        document: Document,
        db: Session,
        refresh_cache: bool = False,
    ) -> Dict[str, Any]:
        if not refresh_cache and self._has_cached_text(document):
            return self._build_cached_result(document)

        try:
            with verified_pdf_source(document.file_path, document.content_sha256) as source:
                extracted = self.pdf_service.extract_text_from_pdf(
                    source,
                    document_type=document.document_type,
                )
            cleaned_text = self.similarity_service.clean_text(extracted["full_text"])

            # Keep metadata that a concurrent chunk build already committed.
            db.refresh(document, attribute_names=["extraction_metadata"], with_for_update=True)
            self.stage_extracted_text(document, extracted, cleaned_text)
            db.add(document)
            db.commit()
            db.refresh(document)

            return {
                **document.extraction_metadata,
                "full_text": document.extracted_text or "",
                "cleaned_text": document.cleaned_text or "",
            }
        except Exception as exc:
            document.text_extraction_error = report_error(exc, TEXT_ERROR, operation="extract_document_text").text
            db.add(document)
            db.commit()
            raise

    def _has_cached_text(self, document: Document) -> bool:
        return (
            (document.extraction_metadata or {}).get("text_extraction_version") == PDF_EXTRACTION_VERSION
            and document.text_extracted_at is not None
            and document.extracted_text is not None
            and document.cleaned_text is not None
        )

    def _build_cached_result(self, document: Document) -> Dict[str, Any]:
        metadata = document.extraction_metadata or {}
        return {
            **metadata,
            "full_text": document.extracted_text or "",
            "cleaned_text": document.cleaned_text or "",
        }

    @staticmethod
    def stage_extracted_text(document: Document, extracted: Dict[str, Any], cleaned_text: str) -> None:
        """Stage the text under the caller's document lock, without committing."""
        document.extracted_text = extracted["full_text"]
        document.cleaned_text = cleaned_text
        document.text_extracted_at = datetime.now(timezone.utc).replace(tzinfo=None)
        document.text_extraction_error = None
        document.extraction_metadata = {
            **(document.extraction_metadata or {}),
            "text_extraction_version": PDF_EXTRACTION_VERSION,
            "total_pages": extracted.get("total_pages"),
            "checked_pages_range": extracted.get("checked_pages_range"),
            "chapter_validation": extracted.get("chapter_validation"),
        }
