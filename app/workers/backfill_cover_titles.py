"""Read published alumni covers once. No filenames, identities or titles in output."""
import argparse
from collections import Counter
import json

from app.database.session import SessionLocal
from app.models.schemas import Document
from app.services.cover_title_service import read_cover_title
from app.services.pdf_service import PDFService
from app.services.repository_policy_service import comparison_source_filters


def backfill(db, *, apply=False, limit=None, retry_review=False):
    statuses = ["pending", "needs_review"] if retry_review else ["pending"]
    filters = (*comparison_source_filters(), Document.cover_title_status.in_(statuses),
               Document.cover_title.is_(None))
    query = db.query(Document.id, Document.file_path).filter(*filters).order_by(Document.id)
    rows = query.limit(limit).all()
    db.rollback()  # Release the read transaction before accessing storage.
    pdf = PDFService()
    counts = Counter(selected=len(rows), updated=0, failed=0)
    for doc_id, path in rows:
        try:
            with pdf._open_pdf(path) as doc:
                title = read_cover_title(doc[0])
        except Exception:
            counts["failed"] += 1  # Leave pending when the object could not be read.
            continue
        status = "extracted" if title else "needs_review"
        counts[status] += 1
        if apply:
            changed = db.query(Document).filter(
                *filters, Document.id == doc_id, Document.file_path == path,
            ).update({Document.cover_title: title, Document.cover_title_status: status},
                     synchronize_session=False)
            db.commit()
            counts["updated"] += changed
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--retry-review", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit harus positif")
    try:
        with SessionLocal() as db:
            report = backfill(db, **vars(args))
    except Exception:
        print(json.dumps({"status": "failed"}))
        return 1
    print(json.dumps({"dry_run": not args.apply, **report}))
    return int(bool(report["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
