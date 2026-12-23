from pathlib import Path
from typing import Optional
from fastapi import APIRouter, HTTPException, Depends, Query, Request, status
from sqlalchemy import String, cast, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload
from pydantic import BaseModel

from app.database.session import get_db
from app.models.schemas import (
    Document,
    PlagiarismCheck,
    REPOSITORY_STATUS_PUBLISHED,
    SimilarityResult,
    User,
)
from app.services.pdf_service import PDFService
from app.services.pdf_download import pdf_download
from app.services.pdf_storage import pdf_available
from app.services.check_ownership_service import student_check_filter, student_owns_check
from app.services.check_queue_service import CheckQueueService
from app.services.similarity_result_service import SimilarityResultService, source_code
from app.services.watermark_service import WatermarkService
from app.routes.auth import get_current_user
from app.services.repository_policy_service import comparison_source_filters, is_comparison_source
from app.services.error_service import CHECK_ERROR, CodedHTTPError, public_error_message

router = APIRouter()
pdf_service = PDFService()
similarity_result_service = SimilarityResultService()
watermark_service = WatermarkService()
SIMILARITY_METRIC = "max_document_tfidf_cosine"

class SingleCheckRequest(BaseModel):
    document_id: int
    reference_document_id: int


@router.post("/check", status_code=status.HTTP_202_ACCEPTED)
def check_similarity(
    request: SingleCheckRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Enqueue one direct comparison instead of running it in the API process."""
    doc_a = (
        db.query(Document)
        .filter(Document.id == request.document_id, Document.deleted_at.is_(None))
        .first()
    )
    doc_b = (
        db.query(Document)
        .filter(Document.id == request.reference_document_id, Document.deleted_at.is_(None))
        .first()
    )

    if not doc_a or not doc_b:
        raise HTTPException(status_code=404, detail="Salah satu atau kedua dokumen tidak ditemukan di database.")

    # Only the document owner or an administrator
    # may initiate a check that creates a result for this target document.
    if not _can_access_document(doc_a, current_user, db):
        raise HTTPException(
            status_code=403,
            detail="Anda tidak memiliki izin untuk mengecek dokumen ini.",
        )

    # A manual comparison must use the same corpus policy as the repository
    # workflow: only admin-managed alumni sources of the same
    # document type may be used, never another revision of the same student.
    if doc_a.id == doc_b.id:
        raise HTTPException(
            status_code=409,
            detail="Dokumen tidak dapat dibandingkan dengan dirinya sendiri.",
        )
    if not is_comparison_source(doc_b):
        raise HTTPException(
            status_code=409,
            detail="Dokumen referensi harus berasal dari repositori alumni yang dikelola admin.",
        )
    if doc_b.document_type != doc_a.document_type:
        raise HTTPException(
            status_code=409,
            detail="Dokumen referensi harus memiliki jenis dokumen yang sama.",
        )

    effective_user_id = doc_a.user_id or current_user.id
    if doc_b.user_id is not None and doc_b.user_id == effective_user_id:
        raise HTTPException(
            status_code=409,
            detail="Dokumen tidak dapat dibandingkan dengan dokumen milik mahasiswa yang sama.",
        )

    queue_service = CheckQueueService()
    check_record, queue_position = queue_service.enqueue(
        db=db,
        document_id=doc_a.id,
        user_id=effective_user_id,
        candidate_limit=1,
        auto_index_embeddings=False,
        auto_index_repository_limit=0,
        reference_document_id=doc_b.id,
    )
    return {
        "check_id": check_record.id,
        "document_id": doc_a.id,
        "reference_document_id": doc_b.id,
        "status": check_record.status,
        "progress": check_record.progress,
        "stage": check_record.processing_stage,
        "message": check_record.processing_message,
        "queue_position": queue_position,
        "status_url": f"/api/plagiarism/check/{check_record.id}/status",
        "result_url": f"/api/plagiarism/check/{check_record.id}/matches",
        "poll_after_ms": queue_service.settings.poll_after_ms,
    }

@router.post("/check-repository/{document_id}", status_code=status.HTTP_202_ACCEPTED)
def check_against_repository(
    document_id: int,
    candidate_limit: int = Query(20, ge=1, le=20),
    auto_index_embeddings: bool = Query(True),
    auto_index_repository_limit: int = Query(50, ge=0, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Enqueue an existing document for the same bounded repository workflow."""
    target_document = (
        db.query(Document)
        .filter(Document.id == document_id, Document.deleted_at.is_(None))
        .first()
    )
    if not target_document:
        raise HTTPException(status_code=404, detail="Dokumen target tidak ditemukan.")
    if not _can_access_document(target_document, current_user, db):
        raise HTTPException(
            status_code=403,
            detail="Anda tidak memiliki izin untuk mengecek dokumen ini.",
        )

    queue_service = CheckQueueService()
    settings = queue_service.settings
    if candidate_limit > settings.max_candidate_limit:
        raise HTTPException(
            status_code=400,
            detail=(
                f"candidate_limit harus berada di antara 1 dan "
                f"{settings.max_candidate_limit}."
            ),
        )
    if auto_index_repository_limit > settings.max_auto_index_repository_limit:
        raise HTTPException(
            status_code=400,
            detail=(
                "auto_index_repository_limit harus berada di antara 0 dan "
                f"{settings.max_auto_index_repository_limit}."
            ),
        )

    effective_user_id = target_document.user_id or current_user.id
    check_record, queue_position = queue_service.enqueue(
        db=db,
        document_id=target_document.id,
        user_id=effective_user_id,
        candidate_limit=candidate_limit,
        auto_index_embeddings=(auto_index_embeddings and settings.auto_index_embeddings),
        auto_index_repository_limit=auto_index_repository_limit,
    )
    return {
        "check_id": check_record.id,
        "document_id": target_document.id,
        "status": check_record.status,
        "progress": check_record.progress,
        "stage": check_record.processing_stage,
        "message": check_record.processing_message,
        "queue_position": queue_position,
        "status_url": f"/api/plagiarism/check/{check_record.id}/status",
        "result_url": f"/api/plagiarism/check/{check_record.id}/matches",
        "poll_after_ms": settings.poll_after_ms,
    }

@router.get("/history")
def get_check_history(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Mengambil riwayat pengecekan.
    - Mahasiswa: hanya riwayat naskahnya sendiri.
    - Admin: seluruh riwayat.
    """
    query = (
        db.query(PlagiarismCheck)
        .join(Document, PlagiarismCheck.document_id == Document.id)
        .filter(Document.deleted_at.is_(None))
    )

    if current_user.role == "mahasiswa":
        query = query.filter(student_check_filter(current_user.id))
    elif current_user.role not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Akses ditolak.")

    checks = query.order_by(PlagiarismCheck.created_at.desc()).all()

    results = []
    for check in checks:
        doc = check.document
        doc_user = doc.user if doc and doc.user else (check.user if check.user else None)
        has_highlighted = check.status == "completed" and pdf_available(check.highlighted_file_path)
        results.append({
            "id": check.id,
            "document_id": check.document_id,
            "user_id": check.user_id or (doc.user_id if doc else None),
            "owner_name": doc_user.name if doc_user else "Anonim",
            "owner_identifier": doc_user.identifier if doc_user else "-",
            "title": doc.title if doc else "Dokumen tidak ditemukan",
            "cover_title": doc.cover_title if doc else None,
            "cover_title_status": doc.cover_title_status if doc else None,
            "document_type": doc.document_type if doc else "Unknown",
            # Kept under the legacy key for current clients, but never expose
            # the server-side upload path outside the backend.
            "file_path": doc.title if doc else "",
            "comparison_status": check.comparison_status,
            "similarity_metric": SIMILARITY_METRIC,
            "overall_similarity": None if check.comparison_status == "no_comparison_sources" else check.overall_similarity,
            "similarity_percentage": None if check.comparison_status == "no_comparison_sources" else f"{round(check.overall_similarity * 100, 2)}%",
            "status": check.status,
            "progress": 100 if check.status == "completed" else int(check.progress or 0),
            "processing_stage": check.processing_stage,
            "processing_message": public_error_message(check.processing_message, CHECK_ERROR) if check.status == "failed" else check.processing_message,
            "error_message": public_error_message(check.error_message, CHECK_ERROR) if check.status == "failed" else None,
            "repository_status": doc.repository_status if doc else None,
            "repository_published_at": (
                doc.repository_published_at.isoformat()
                if doc and doc.repository_published_at
                else None
            ),
            "is_repository_published": bool(
                doc and is_comparison_source(doc)
            ),
            "highlighted_pdf_available": has_highlighted,
            "highlighted_pdf_url": f"/api/plagiarism/check/{check.id}/download-highlighted" if has_highlighted else None,
            "result_url": f"/api/plagiarism/check/{check.id}/matches" if check.status == "completed" else None,
            "top_matches_url": (
                f"/api/plagiarism/check/{check.id}/top-matches"
                if check.status == "completed"
                else None
            ),
            "created_at": check.created_at.isoformat() if check.created_at else None,
            "completed_at": check.completed_at.isoformat() if check.completed_at else None,
        })
    return results

def _can_access_document(document: Document, user: User, db: Session) -> bool:
    """Return whether an authenticated user may operate on a target document."""
    if user.role in ("admin", "super_admin"):
        return True
    if user.role == "mahasiswa":
        return document.user_id == user.id

    return False


def _can_access_check(check: PlagiarismCheck, user: User) -> bool:
    """Helper untuk validasi apakah user berhak melihat hasil check ini."""
    if user.role in ("admin", "super_admin"):
        return True

    return user.role == "mahasiswa" and student_owns_check(check, user.id)


def _get_active_check(check_id: int, db: Session) -> Optional[PlagiarismCheck]:
    """Return a check only while its target document remains active."""
    return (
        db.query(PlagiarismCheck)
        .join(Document, PlagiarismCheck.document_id == Document.id)
        .filter(PlagiarismCheck.id == check_id, Document.deleted_at.is_(None))
        .first()
    )


def _serialize_check_progress(check: PlagiarismCheck, *, queue_position: int | None = None) -> dict:
    is_completed = check.status == "completed"
    has_highlighted_pdf = bool(
        is_completed and pdf_available(check.highlighted_file_path)
    )
    progress = 100 if is_completed else int(check.progress or 0)
    return {
        "check_id": check.id,
        "document_id": check.document_id,
        "status": check.status,
        "progress": progress,
        "queue_position": queue_position,
        "stage": check.processing_stage or ("completed" if is_completed else "queued"),
        "message": public_error_message(check.processing_message, CHECK_ERROR) if check.status == "failed" else check.processing_message,
        "error": public_error_message(check.error_message, CHECK_ERROR) if check.status == "failed" else None,
        "is_finished": check.status in {"completed", "failed"},
        "comparison_status": check.comparison_status,
        "similarity_metric": SIMILARITY_METRIC,
        "overall_similarity": check.overall_similarity if is_completed and check.comparison_status != "no_comparison_sources" else None,
        "similarity_percentage": (
            f"{round(check.overall_similarity * 100, 2)}%" if is_completed and check.comparison_status != "no_comparison_sources" else None
        ),
        "result_url": f"/api/plagiarism/check/{check.id}/matches" if is_completed else None,
        "highlighted_pdf_available": has_highlighted_pdf,
        "highlighted_pdf_url": (
            f"/api/plagiarism/check/{check.id}/download-highlighted"
            if has_highlighted_pdf
            else None
        ),
        "started_at": check.started_at.isoformat() if check.started_at else None,
        "updated_at": check.updated_at.isoformat() if check.updated_at else None,
        "completed_at": check.completed_at.isoformat() if check.completed_at else None,
    }


def _get_stored_check_results(check_id: int, db: Session, limit: Optional[int] = None):
    """Load persisted source scores and sentence matches for a completed check."""
    query = (
        db.query(SimilarityResult)
        .options(
            joinedload(SimilarityResult.source_document),
            selectinload(SimilarityResult.matches),
        )
        .filter(SimilarityResult.check_id == check_id)
        .order_by(SimilarityResult.similarity_score.desc(), SimilarityResult.id.asc())
    )
    if limit is not None:
        query = query.limit(limit)
    return query.all()


def _repository_available_count(check: PlagiarismCheck, db: Session) -> int:
    """Count sources currently eligible under this check's corpus policy."""
    target_document = check.document
    if not target_document:
        return 0

    query = db.query(Document).filter(
        Document.id != check.document_id,
        *comparison_source_filters(),
        Document.document_type == target_document.document_type,
    )
    target_owner_id = target_document.user_id or check.user_id
    if target_owner_id is not None:
        query = query.filter(
            or_(
                Document.user_id.is_(None),
                Document.user_id != target_owner_id,
            )
        )
    source_identity = func.coalesce(func.nullif(Document.content_sha256, ""), cast(Document.id, String))
    return query.with_entities(func.count(func.distinct(source_identity))).scalar()


def _serialize_check_final_result(
    check: PlagiarismCheck,
    stored_results: list[SimilarityResult],
    db: Session,
) -> dict:
    """Rebuild the final upload-result payload from persisted check data.

    The queue worker persists its result independently from the initial upload
    response, so the frontend fetches this representation after polling reaches
    completed.
    """
    target_document = check.document
    detailed_results = []
    source_matches = []
    persisted_highlight_matches = []
    similarity_ranks = {}

    for rank, result in enumerate(stored_results, 1):
        similarity_ranks.setdefault(result.source_document_id, rank)
        source = result.source_document
        source_title = (source.cover_title or source.title) if source else None
        source_matches.append(
            {
                "repository_document_id": result.source_document_id,
                "source_code": source_code(result.source_document_id),
                "title": source_title or "Dokumen sumber tidak ditemukan",
                "similarity_score": round(result.similarity_score, 4),
                "similarity_percentage": f"{round(result.similarity_score * 100, 2)}%",
            }
        )

        sentence_matches = []
        for match in sorted(result.matches, key=lambda item: item.id):
            sentence_matches.append(
                {
                    "id": match.id,
                    "source_text": match.source_text,
                    "submitted_text": match.submitted_text,
                    "similarity_score": match.similarity_score,
                    "similarity_percentage": f"{round(match.similarity_score * 100, 2)}%",
                    "page_number": match.page_number,
                    "source_code": match.source_code or source_code(result.source_document_id),
                    "source_page_number": match.source_page_number,
                    "source_chapter": match.source_chapter,
                    "start_position": match.start_position,
                    "end_position": match.end_position,
                    "page_start_position": match.page_start_position,
                    "page_end_position": match.page_end_position,
                }
            )
            persisted_highlight_matches.append(
                {
                    "sentence": match.submitted_text,
                    "matched_source": source_title or "Dokumen sumber tidak diketahui",
                    "source_document_id": result.source_document_id,
                    "page": match.page_number,
                    "start_position": match.start_position,
                    "end_position": match.end_position,
                    "page_start_position": match.page_start_position,
                    "page_end_position": match.page_end_position,
                }
            )

        detailed_results.append(
            {
                "result_id": result.id,
                "source_document_id": result.source_document_id,
                "source_document_title": source_title,
                "cover_title_status": source.cover_title_status if source else None,
                "source_code": source_code(result.source_document_id),
                "chapter": result.chapter,
                "similarity_score": result.similarity_score,
                "similarity_percentage": f"{round(result.similarity_score * 100, 2)}%",
                "matches": sentence_matches,
            }
        )

    extraction_metadata = (
        target_document.extraction_metadata
        if target_document and isinstance(target_document.extraction_metadata, dict)
        else {}
    )
    highlighted_pdf_available = bool(
        check.status == "completed" and pdf_available(check.highlighted_file_path)
    )
    is_completed = check.status == "completed"
    statistics = check.report_statistics or {}
    highlight_summary = similarity_result_service.summarize_highlight_matches(
        persisted_highlight_matches, statistics.get("rendered"),
    )
    for source in highlight_summary["source_documents"]:
        source["similarity_rank"] = similarity_ranks[source["document_id"]]
        source["source_code"] = source_code(source["document_id"])

    return {
        "check_id": check.id,
        "document_id": check.document_id,
        "status": check.status,
        "progress": 100 if is_completed else int(check.progress or 0),
        "is_finished": check.status in {"completed", "failed"},
        "message": public_error_message(check.processing_message, CHECK_ERROR) if check.status == "failed" else check.processing_message,
        "error": public_error_message(check.error_message, CHECK_ERROR) if check.status == "failed" else None,
        "target_document": target_document.title if target_document else "Dokumen tidak ditemukan",
        "cover_title": target_document.cover_title if target_document else None,
        "cover_title_status": target_document.cover_title_status if target_document else None,
        "title_similarity": check.title_similarity if is_completed else None,
        "score_explanation": check.score_explanation if is_completed else None,
        "comparison_status": check.comparison_status,
        "similarity_metric": SIMILARITY_METRIC,
        "overall_similarity": None if check.comparison_status == "no_comparison_sources" else check.overall_similarity,
        "highest_similarity_percentage": None if check.comparison_status == "no_comparison_sources" else f"{round(check.overall_similarity * 100, 2)}%",
        "similarity_percentage": None if check.comparison_status == "no_comparison_sources" else f"{round(check.overall_similarity * 100, 2)}%",
        "total_repository_checked": len(stored_results),
        "total_repository_available": _repository_available_count(check, db),
        "matches": source_matches,
        "results": detailed_results,
        "total_plagiarized_sentences": len(persisted_highlight_matches),
        "highlight_summary": highlight_summary,
        "submission_summary": statistics.get("submission") if is_completed else None,
        "highlighted_pdf_available": highlighted_pdf_available,
        "highlighted_pdf_url": (
            f"/api/plagiarism/check/{check.id}/download-highlighted"
            if highlighted_pdf_available
            else None
        ),
        "chapter_validation": extraction_metadata.get("chapter_validation"),
        "completed_at": check.completed_at.isoformat() if check.completed_at else None,
    }


def _serialize_top_comparison(result: SimilarityResult, rank: int) -> dict:
    """Serialize one repository document for the history's top-three view."""
    source = result.source_document
    source_title = (source.cover_title or source.title) if source else None
    pdf_available = bool(
        result.source_document and is_comparison_source(result.source_document)
        and watermark_service.resolve_source(result.source_document.file_path)
    )
    page_numbers = sorted(
        {
            match.page_number
            for match in result.matches
            if match.page_number is not None and match.page_number > 0
        }
    )
    return {
        "rank": rank,
        "repository_document_id": result.source_document_id,
        "source_code": source_code(result.source_document_id),
        "source_matched_page_numbers": sorted({
            match.source_page_number for match in result.matches
            if match.source_page_number and match.source_page_number > 0
        }),
        "title": source_title or "Dokumen sumber tidak ditemukan",
        "cover_title_status": source.cover_title_status if source else None,
        "document_type": result.source_document.document_type if result.source_document else None,
        "similarity_score": round(result.similarity_score, 4),
        "similarity_percentage": f"{round(result.similarity_score * 100, 2)}%",
        "matched_sentence_count": len(result.matches),
        "matched_page_numbers": page_numbers,
        "matched_page_count": len(page_numbers),
        "pdf_available": pdf_available,
        "pdf_watermarked": True,
        "pdf_url": (
            f"/api/plagiarism/check/{result.check_id}/sources/{result.source_document_id}/pdf"
            if pdf_available else None
        ),
    }


@router.get("/check/{check_id}/status")
def get_check_processing_status(
    check_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return persisted progress for a background repository check."""
    check = _get_active_check(check_id, db)
    if not check:
        raise HTTPException(status_code=404, detail="Data pengecekan tidak ditemukan.")
    if not _can_access_check(check, current_user):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki izin untuk melihat status ini.")
    queue_position = CheckQueueService().get_queue_position(db, check) if check.status == "pending" else None
    return _serialize_check_progress(check, queue_position=queue_position)

@router.get("/check/{check_id}/matches")
def get_check_matches(
    check_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    check = _get_active_check(check_id, db)
    if not check:
        raise CodedHTTPError(404, "Data pengecekan tidak ditemukan.", "check_not_found")

    if not _can_access_check(check, current_user):
        raise CodedHTTPError(403, "Anda tidak memiliki izin untuk melihat hasil ini.", "check_forbidden")

    return _serialize_check_final_result(
        check,
        _get_stored_check_results(check_id, db),
        db,
    )


@router.get("/check/{check_id}/top-matches")
def get_check_top_matches(
    check_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the three highest-scoring source documents for a historic check."""
    check = _get_active_check(check_id, db)
    if not check:
        raise HTTPException(status_code=404, detail="Data pengecekan tidak ditemukan.")
    if not _can_access_check(check, current_user):
        raise HTTPException(
            status_code=403,
            detail="Anda tidak memiliki izin untuk melihat dokumen pembanding ini.",
        )
    if check.status != "completed":
        raise HTTPException(
            status_code=409,
            detail="Dokumen pembanding tersedia setelah pengecekan selesai.",
        )

    total_repository_checked = (
        db.query(SimilarityResult)
        .filter(SimilarityResult.check_id == check_id)
        .count()
    )
    top_results = _get_stored_check_results(check_id, db, limit=3)
    target_document = check.document
    return {
        "check_id": check.id,
        "document_id": check.document_id,
        "status": check.status,
        "target_document": target_document.title if target_document else "Dokumen tidak ditemukan",
        "total_repository_checked": total_repository_checked,
        "top_match_count": len(top_results),
        "top_matches": [
            _serialize_top_comparison(result, rank)
            for rank, result in enumerate(top_results, start=1)
        ],
    }

@router.get("/check/{check_id}/sources/{source_document_id}/pdf")
def get_comparison_source_pdf(
    check_id: int,
    source_document_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    check = _get_active_check(check_id, db)
    if not check:
        raise HTTPException(404, "Data pengecekan tidak ditemukan.")
    if not _can_access_check(check, current_user):
        raise HTTPException(403, "Anda tidak memiliki izin untuk melihat dokumen pembanding ini.")
    if check.status != "completed":
        raise HTTPException(409, "Dokumen pembanding tersedia setelah pengecekan selesai.")
    top_results = _get_stored_check_results(check_id, db, limit=3)
    result = next((item for item in top_results if item.source_document_id == source_document_id), None)
    if not result or not result.source_document or not is_comparison_source(result.source_document):
        raise HTTPException(404, "PDF pembanding tidak tersedia untuk hasil ini.")
    source_path = watermark_service.resolve_source(result.source_document.file_path)
    if source_path is None:
        raise HTTPException(404, "PDF pembanding tidak tersedia untuk hasil ini.")
    watermarked_path = watermark_service.get_pdf(
        source_path, expected_sha256=result.source_document.content_sha256,
    )
    return pdf_download(
        watermarked_path, f"pembanding-{source_document_id}-watermark.pdf", request,
        missing_detail="PDF pembanding tidak tersedia untuk hasil ini.",
    )


@router.get("/check/{check_id}/highlighted-pdf", include_in_schema=False)
@router.get("/check/{check_id}/download-highlighted")
def download_highlighted_pdf(
    check_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """
    Mengunduh / membuka langsung PDF hasil pengecekan yang sudah distabilo kuning.
    Dapat diakses oleh mahasiswa pemilik berkas dan administrator.
    """
    check = _get_active_check(check_id, db)
    if not check:
        raise HTTPException(status_code=404, detail="Data pengecekan tidak ditemukan.")

    if not _can_access_check(check, current_user):
        raise HTTPException(status_code=403, detail="Anda tidak memiliki izin untuk melihat dokumen ini.")

    if check.status != "completed":
        raise HTTPException(
            status_code=409,
            detail="PDF hasil belum siap. Tunggu hingga pengecekan selesai." if check.status in {"pending", "processing"} else "PDF hasil tidak tersedia karena pengecekan belum berhasil.",
            headers={"Cache-Control": "no-store", **({"Retry-After": "5"} if check.status in {"pending", "processing"} else {})},
        )

    file_to_send = check.highlighted_file_path
    missing_detail = "File PDF hasil tidak tersedia. Silakan ulangi pengecekan."
    if not pdf_available(file_to_send):
        raise HTTPException(status_code=404, detail=missing_detail, headers={"Cache-Control": "no-store"})

    clean_filename = f"Hasil_Plagiasi_{Path(file_to_send).name}"
    return pdf_download(file_to_send, clean_filename, request, missing_detail=missing_detail)
