"""Inspect or upgrade the text, sentence cache and embeddings of selected alumni IDs."""
import argparse
import json

from sqlalchemy import func

from app.database.session import SessionLocal
from app.models.schemas import Document, DocumentChunk
from app.services.document_embedding_service import DocumentEmbeddingService, embedding_storage_available
from app.services.document_text_service import DocumentTextService
from app.services.repository_policy_service import comparison_source_filters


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
        # Let both version checks run. Forced refresh would discard reusable vectors.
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
    parser.add_argument("--ids", nargs="+", type=int, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true", help="Show stored counts only (default).")
    args = parser.parse_args()
    if min(args.ids) <= 0:
        parser.error("Semua ID harus positif.")
    failed = False
    for doc_id in dict.fromkeys(args.ids):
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
