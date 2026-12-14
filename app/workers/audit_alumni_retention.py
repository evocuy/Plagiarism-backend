"""Read-only inventory. Never print file paths, document identifiers, hashes or excerpts."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from sqlalchemy import distinct, func, or_, text

from app.database.session import SessionLocal
from app.models.schemas import Document, DocumentChunk, SimilarityMatch, SimilarityResult
from app.services import pdf_storage
from app.services.repository_policy_service import repository_original_sha256


def inventory_folders(roots: list[Path]) -> dict:
    counts = Counter(pdf=0, bytes=0, errors=0, skipped_links=0)

    def on_error(_error):
        counts["errors"] += 1

    for root in roots:
        if root.is_symlink() or not root.is_dir():
            counts["errors"] += 1
            continue
        for base, directories, files in os.walk(root, onerror=on_error, followlinks=False):
            for name in directories[:]:
                if (Path(base) / name).is_symlink():
                    directories.remove(name)
                    counts["skipped_links"] += 1
            for name in files:
                if not name.lower().endswith(".pdf"):
                    continue
                path = Path(base) / name
                try:
                    if path.is_symlink():
                        counts["skipped_links"] += 1
                    elif path.is_file():
                        counts["pdf"] += 1
                        counts["bytes"] += path.stat().st_size
                except OSError:
                    counts["errors"] += 1
    return dict(counts)


def inventory_database(db, upload_dir, *, verify_minio=False):
    """Group only retired alumni rows and student copies with an exact registered digest."""
    archived = Document.source_origin == "alumni_archive"
    hashes = {value for row in db.query(Document.content_sha256, repository_original_sha256())
              .filter(archived) for value in row if value}
    archive = {
        "documents": db.query(Document.id).filter(archived).count(),
        "documents_with_text": db.query(Document.id).filter(
            archived, or_(Document.cleaned_text != "", Document.extracted_text != ""),
        ).count(),
        "chunks": db.query(DocumentChunk.id).join(Document, DocumentChunk.document_id == Document.id)
        .filter(archived).count(),
    }
    results = db.query(SimilarityResult).join(Document, SimilarityResult.source_document_id == Document.id)
    results = results.filter(archived)
    archive["checks"], archive["scores"] = results.with_entities(
        func.count(distinct(SimilarityResult.check_id)), func.count(SimilarityResult.id),
    ).one()
    matches = results.join(SimilarityMatch, SimilarityMatch.result_id == SimilarityResult.id)
    archive["matches"] = matches.count()
    archive["matches_with_text"] = matches.filter(
        or_(SimilarityMatch.source_text != "", SimilarityMatch.submitted_text != ""),
    ).count()
    copies = db.query(Document.file_path, Document.content_sha256).filter(
        Document.source_origin == "student", Document.content_sha256.in_(hashes),
    ).all()
    counts = Counter(records=len(copies), local_present=0, minio_present=0, missing=0,
                     minio_unchecked=0, errors=0)
    digests = set()
    for ref, digest in copies:
        try:
            if pdf_storage.is_minio_reference(ref):
                if not verify_minio:
                    counts["minio_unchecked"] += 1
                    continue
                present = pdf_storage.get_minio_storage().exists(ref)
                storage = "minio"
            else:
                present = pdf_storage.managed_local_pdf(ref, upload_dir) is not None
                storage = "local"
            if present:
                counts[storage + "_present"] += 1
                digests.add(digest)
            else:
                counts["missing"] += 1
        except (OSError, ValueError, pdf_storage.PDFStorageError):
            counts["errors"] += 1
    return {"archive": archive, "student_copies": {**counts, "distinct_present_digests": len(digests)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, action="append", default=[])
    parser.add_argument("--rejected", type=Path, action="append", default=[])
    parser.add_argument("--backup", type=Path, action="append", default=[])
    parser.add_argument("--upload-dir", type=Path, default=Path(__file__).resolve().parents[2] / "uploads")
    parser.add_argument("--verify-minio", action="store_true", help="Check object presence with HEAD only")
    args = parser.parse_args()
    try:
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "postgresql":
                db.execute(text("SET TRANSACTION READ ONLY"))
            report = inventory_database(db, args.upload_dir, verify_minio=args.verify_minio)
        report["observed_at_utc"] = datetime.now(timezone.utc).isoformat()
        report["inbox"] = inventory_folders(args.inbox) if args.inbox else None
        report["rejected"] = inventory_folders(args.rejected) if args.rejected else None
        report["backups"] = [
            {"bytes": path.stat().st_size} if not path.is_symlink() and path.is_file() else {"errors": 1}
            for path in args.backup
        ]
        print(json.dumps(report))
        groups = [report["inbox"], report["rejected"], report["student_copies"], *report["backups"]]
        return int(any(group and group.get("errors") for group in groups))
    except Exception:
        print(json.dumps({"status": "inventory_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
