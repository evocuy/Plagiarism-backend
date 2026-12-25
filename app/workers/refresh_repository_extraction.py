"""Inspect or upgrade the text, sentence cache and embeddings of selected alumni IDs."""
import argparse
import json

from sqlalchemy import func, or_

from app.database.session import SessionLocal
from app.models.schemas import Document, DocumentChunk
from app.services.document_embedding_service import DocumentEmbeddingService, embedding_storage_available
from app.services.document_text_service import DocumentTextService
from app.services.pdf_service import PDF_EXTRACTION_VERSION
from app.services.repository_policy_service import comparison_source_filters


def pending_ids(db):
    """Select published alumni with outdated caches or missing body embeddings."""
    missing_vectors = db.query(DocumentChunk.id).filter(
        DocumentChunk.document_id == Document.id,
        DocumentChunk.chunk_type == "sentence",
        DocumentChunk.page_number > 1,
        or_(DocumentChunk.embedding_generated_at.is_(None), DocumentChunk.embedding_error.isnot(None)),
    ).exists()
    metadata = Document.extraction_metadata
    rows = db.query(Document.id).filter(
        *comparison_source_filters(),
        or_(
            metadata["chunk_extraction_version"].as_integer().is_distinct_from(PDF_EXTRACTION_VERSION),
            metadata["text_extraction_version"].as_integer().is_distinct_from(PDF_EXTRACTION_VERSION),
            Document.text_extracted_at.is_(None), Document.extracted_text.is_(None), Document.cleaned_text.is_(None),
            missing_vectors,
        ),
    ).order_by(Document.id)
    return [row.id for row in rows]


def refresh_one(db, doc_id, *, apply=False):
    document = db.query(Document).filter(Document.id == doc_id, *comparison_source_filters()).first()
    if document is None:
        return {"status": "ineligible"}

    result = {"status": "dry_run"}
    if apply:
        embeddings = DocumentEmbeddingService()
        if not embeddings.embedding_service.is_configured():
            return {"status": "embedding_not_configured"}
        if not embedding_storage_available(db):
            return {"status": "embedding_storage_unavailable"}
        # Build stale chunks first so they can populate the text cache from
        # the same verified PDF. A text-only upgrade still runs if needed.
        embeddings.document_chunk_service.get_or_build_sentence_chunks(document, db)
        DocumentTextService().get_or_extract_text(document, db)
        summary = embeddings.ensure_document_embeddings(document, db, retry_failed=True)
        result.update(
            indexed=summary["total_indexed_chunks"],
            pending=summary["total_pending_chunks"],
            failed=summary["total_failed_chunks"],
        )
        complete = result["indexed"] and not (result["pending"] or result["failed"])
        result["status"] = "ready" if complete else "incomplete"

    metadata = document.extraction_metadata or {}
    counts = dict(db.query(DocumentChunk.chapter, func.count(DocumentChunk.id)).filter(
        DocumentChunk.document_id == doc_id, DocumentChunk.chunk_type == "sentence",
    ).group_by(DocumentChunk.chapter).all())
    size = 3 if document.document_type == "proposal" else 5
    chapters = {f"bab_{i}": counts.get(f"bab_{i}", 0) for i in range(1, size + 1)}
    if apply and not all(chapters.values()):
        result["status"] = "incomplete"
    return {
        **result,
        "text_version": metadata.get("text_extraction_version"),
        "chunk_version": metadata.get("chunk_extraction_version"),
        "page_range": metadata.get("checked_pages_range"),
        "chapter_start_pages": {
            f"bab_{item['chapter']}": item["page"]
            for item in (metadata.get("chapter_validation") or {}).get("detected_chapters", [])
        },
        "sentences": chapters,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--ids", nargs="+", type=int)
    selection.add_argument("--pending", action="store_true", help="Only outdated alumni caches or missing embeddings.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true", help="Show stored counts only (default).")
    args = parser.parse_args()
    if args.ids and min(args.ids) <= 0:
        parser.error("Semua ID harus positif.")
    ids = args.ids
    if args.pending:
        with SessionLocal() as db:
            ids = pending_ids(db)
        print(json.dumps({"event": "pending", "count": len(ids)}), flush=True)
    failed = False
    for doc_id in dict.fromkeys(ids):
        try:
            with SessionLocal() as db:
                result = refresh_one(db, doc_id, apply=args.apply)
        except Exception as exc:
            result = {"status": "failed", "error_type": type(exc).__name__}
        print(json.dumps({"source_code": f"AL-{doc_id}", **result}), flush=True)
        failed |= result["status"] not in {"ready", "dry_run"}
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
