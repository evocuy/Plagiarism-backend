import hashlib
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional, List
from uuid import uuid4

from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Depends, Body, status
from sqlalchemy.orm import Session
from sqlalchemy import or_, text
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.database.session import get_db
from app.models.schemas import (
    Document,
    PlagiarismCheck,
    SimilarityResult,
    User,
    REPOSITORY_STATUS_DRAFT,
    REPOSITORY_STATUS_PUBLISHED,
    utc_now,
)
from app.routes.auth import get_current_user, require_admin
from app.services import pdf_storage
from app.services.document_chunk_service import DocumentChunkService
from app.services.document_embedding_service import DocumentEmbeddingService
from app.services.document_index_service import DocumentIndexService
from app.services.document_structure_service import DocumentStructureService
from app.services.document_text_service import DocumentTextService
from app.services.check_queue_service import CheckQueueService
from app.services.repository_import_service import IMPORT_LOCK, stored_pdf_checksum
from app.services.repository_policy_service import (
    active_alumni_filters, comparison_source_filters, is_comparison_source, repository_original_sha256,
)
from app.services.error_service import (
    CHUNK_ERROR, DELETE_ERROR, EMBEDDING_ERROR, REINDEX_ERROR, TEXT_ERROR, CodedHTTPError,
    public_error_message, report_error,
)

router = APIRouter()
logger = logging.getLogger(__name__)
document_chunk_service = DocumentChunkService()
document_text_service = DocumentTextService()
document_index_service = DocumentIndexService(
    document_text_service=document_text_service,
    document_chunk_service=document_chunk_service,
)
document_embedding_service = DocumentEmbeddingService(document_chunk_service=document_chunk_service)
document_structure_service = DocumentStructureService()
UPLOAD_DIR = Path(__file__).resolve().parent.parent.parent / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
# Keep the backend limit aligned with the student-facing upload policy.  The
# environment can raise it deliberately if the campus adopts another limit.
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_SIZE_MB", "10")) * 1024 * 1024
ALLOWED_PDF_CONTENT_TYPES = {
    "application/pdf",
    "application/x-pdf",
    "application/acrobat",
    "applications/vnd.pdf",
    "text/pdf",
}
ALLOWED_FILENAME_STEM_PUNCTUATION = {" ", "_", "-", ".", "(", ")"}


def _get_check_queue_service() -> CheckQueueService:
    """Build settings from environment so deployment limits stay configurable."""
    return CheckQueueService()


class ReindexDocumentsRequest(BaseModel):
    document_ids: Optional[List[int]] = None


class EmbedDocumentsRequest(BaseModel):
    document_ids: Optional[List[int]] = None
    refresh_chunks: bool = False
    refresh_embeddings: bool = False


def _can_access_document(document: Document, user: User, db: Session) -> bool:
    if user.role in ("admin", "super_admin"):
        return True
    if user.role == "mahasiswa":
        return document.user_id == user.id
    return False


def _visible_documents_query(current_user: User, db: Session):
    """Return only active documents visible to one authenticated user."""
    query = db.query(Document).filter(Document.deleted_at.is_(None))
    if current_user.role in ("admin", "super_admin"):
        return query
    if current_user.role == "mahasiswa":
        query = query.filter(Document.user_id == current_user.id)
    else:
        # A role/profile mismatch must never silently become a global listing.
        query = query.filter(Document.id.is_(None))
    return query


def _validate_uploaded_filename(filename: Optional[str]) -> str:
    """Return a safe display/storage filename or reject unsupported characters."""
    raw_filename = filename or ""
    if "/" in raw_filename or "\\" in raw_filename:
        raise HTTPException(status_code=400, detail="Nama file tidak valid.")

    original_filename = Path(raw_filename).name
    if not original_filename or Path(original_filename).suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Hanya file PDF yang diizinkan.")

    stem = Path(original_filename).stem
    has_letter_or_number = any(character.isalnum() for character in stem)
    has_unsupported_character = any(
        not (character.isalnum() or character in ALLOWED_FILENAME_STEM_PUNCTUATION)
        for character in stem
    )
    if not has_letter_or_number or has_unsupported_character:
        raise HTTPException(
            status_code=400,
            detail=(
                "Nama file hanya boleh berisi huruf, angka, spasi, tanda kurung, "
                "titik, garis bawah, atau tanda hubung."
            ),
        )
    return original_filename


def _delete_managed_upload_file(file_path: Optional[str]) -> bool:
    """Clean up an uncommitted PDF in this backend's storage."""
    if not file_path:
        return False

    try:
        if pdf_storage.is_minio_reference(file_path):
            pdf_storage.get_minio_storage().delete(file_path)
            return True
        upload_root = UPLOAD_DIR.resolve()
        candidate = Path(file_path).resolve()
        if not candidate.is_relative_to(upload_root):
            logger.warning("Melewati penghapusan file di luar upload directory")
            return False
        if not candidate.is_file():
            return False
        candidate.unlink()
        return True
    except (OSError, RuntimeError, ValueError) as error:
        report_error(error, DELETE_ERROR, operation="delete_managed_artifact")
        return False


def _is_file_referenced_elsewhere(
    file_path: str,
    document_id: int,
    check_ids: List[int],
    db: Session,
) -> bool:
    if (
        db.query(Document.id)
        .filter(Document.id != document_id, Document.file_path == file_path)
        .first()
    ):
        return True

    highlighted_query = db.query(PlagiarismCheck.id).filter(
        PlagiarismCheck.highlighted_file_path == file_path
    )
    if check_ids:
        highlighted_query = highlighted_query.filter(~PlagiarismCheck.id.in_(check_ids))
    return highlighted_query.first() is not None


async def _store_uploaded_document(
    *,
    file: UploadFile,
    document_type: str,
    user_id: Optional[int],
    repository_status: str = REPOSITORY_STATUS_DRAFT,
    source_origin: str = "student",
    db: Session,
) -> Document:
    """Validate, store, and persist one PDF without using the raw filename as a path."""
    original_filename = _validate_uploaded_filename(file.filename)

    content_type = (file.content_type or "").lower()
    if content_type and content_type not in ALLOWED_PDF_CONTENT_TYPES:
        raise HTTPException(status_code=400, detail="Tipe konten file harus berupa PDF.")

    try:
        clean_type = document_structure_service.normalize_document_type(document_type)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Tipe dokumen harus berupa Skripsi atau Proposal.") from None

    # Only ownerless alumni imports can become comparison sources.
    is_alumni_import = source_origin == "alumni" and user_id is None
    use_minio = pdf_storage.minio_enabled()
    upload_id = uuid4().hex
    staging = TemporaryDirectory(prefix="pdf-upload-") if use_minio or is_alumni_import else None
    file_path = Path(staging.name) / "input.pdf" if staging else UPLOAD_DIR / f"{upload_id}_{original_filename}"
    stored_reference = None if staging else str(file_path)
    db_doc = None
    total_bytes = 0
    content_digest = hashlib.sha256()

    try:
        with file_path.open("wb") as buffer:
            while chunk := await file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise CodedHTTPError(
                        413, f"Ukuran file PDF melebihi batas {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB.",
                        "pdf_too_large",
                    )
                buffer.write(chunk)
                content_digest.update(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="File PDF tidak boleh kosong.")

        repository_output = Path(staging.name) / "repository.pdf" if is_alumni_import else None
        options = {"repository_output": repository_output} if repository_output is not None else {}
        structure_validation = await document_structure_service.validate_pdf_structure_for_upload(file_path, clean_type, **options)
        if not structure_validation["is_valid"]:
            error_code = structure_validation["error_code"]
            status_code = 422
            if error_code == "PDF_VALIDATION_BUSY":
                status_code = 429
            elif error_code in {
                "PDF_VALIDATION_FAILED", "PDF_VALIDATION_UNAVAILABLE", "PDF_VALIDATION_INVALID_RESPONSE",
            }:
                status_code = 503
            logger.info(
                "Menolak unggahan PDF tipe=%s code=%s", clean_type, error_code,
            )
            chapter_fields = ("document_type", "expected_chapters", "detected_chapters",
                              "missing_chapters", "unexpected_chapters", "chapters_in_document_order")
            chapter_validation = {key: structure_validation[key] for key in chapter_fields if key in structure_validation}
            raise CodedHTTPError(
                status_code, structure_validation["message"], error_code,
                headers={"Retry-After": "5"} if status_code in {429, 503} else None,
                fields={"chapter_validation": chapter_validation} if chapter_validation else None,
            )

        # A student-owned upload can never become a comparison source, even
        # if a caller supplies an old published status.
        if not is_alumni_import:
            repository_status = REPOSITORY_STATUS_DRAFT
        original_sha256 = content_digest.hexdigest()
        sha256 = original_sha256
        if repository_output is not None:
            file_path = repository_output
            total_bytes, sha256 = await run_in_threadpool(pdf_storage.file_identity, file_path)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise CodedHTTPError(
                    413, f"Ukuran file PDF melebihi batas {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB.",
                    "pdf_too_large",
                )
            await _reject_duplicate_repository_upload(db, clean_type, sha256, original_sha256=original_sha256)
        if use_minio:
            storage = pdf_storage.get_minio_storage()
            prefix = f"repository/{clean_type}" if is_alumni_import else "student-uploads"
            stored_reference = storage.reference(f"{prefix}/{upload_id}.pdf")
            try:
                await run_in_threadpool(storage.upload_verified, stored_reference, file_path,
                                        size=total_bytes, sha256=sha256)
            except pdf_storage.PDFStorageError as exc:
                if is_alumni_import:
                    raise
                logger.warning("operation=student_upload_minio_fallback exception_type=%s storage_detail=%s",
                               type(exc).__name__, exc.diagnostic())
                minio_reference = stored_reference
                local_path = UPLOAD_DIR / "student-uploads" / f"{upload_id}.pdf"
                stored_reference = str(local_path)
                try:
                    await run_in_threadpool(pdf_storage.store_local_pdf, file_path, local_path)
                finally:
                    await run_in_threadpool(_delete_managed_upload_file, minio_reference)
        elif repository_output is not None:
            local_path = UPLOAD_DIR / f"{upload_id}_{original_filename}"
            stored_reference = str(local_path)
            await run_in_threadpool(pdf_storage.store_local_pdf, file_path, local_path)
        db_doc = Document(
            user_id=user_id,
            title=original_filename,
            cover_title=structure_validation.get("cover_title"),
            cover_title_status="extracted" if structure_validation.get("cover_title") else "needs_review",
            document_type=clean_type,
            file_path=stored_reference,
            content_sha256=sha256,
            source_origin="alumni" if is_alumni_import else "student",
            repository_status=repository_status,
            repository_published_at=(
                utc_now()
                if repository_status == REPOSITORY_STATUS_PUBLISHED
                else None
            ),
        )
        if repository_output is not None:
            db_doc.extraction_metadata = {"repository_import": {
                "original_sha256": original_sha256, "trim": structure_validation["repository_trim"],
            }}
        db.add(db_doc)
        db.commit()
        db.refresh(db_doc)
        return db_doc
    except Exception as exc:
        db.rollback()
        try:
            persisted = db_doc is not None and db.query(Document.id).filter(
                Document.file_path == stored_reference,
            ).first()
            if not persisted:
                await run_in_threadpool(_delete_managed_upload_file, stored_reference)
        except Exception as cleanup_error:
            report_error(cleanup_error, DELETE_ERROR, operation="cleanup_rejected_upload")
        if isinstance(exc, pdf_storage.PDFStorageError):
            raise HTTPException(503, "Penyimpanan PDF sementara tidak dapat diakses.") from None
        raise
    finally:
        if staging is not None:
            staging.cleanup()


async def _reject_duplicate_repository_upload(
    db: Session, document_type: str, sha256: str, *, original_sha256: str | None = None,
) -> None:
    # The same key protects batch imports. This lock lives through the PDF write
    # and row commit so concurrent uploads cannot both admit the same content.
    if db.get_bind().dialect.name == "postgresql" and not db.scalar(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": IMPORT_LOCK},
    ):
        raise CodedHTTPError(409, "Pengunggahan repositori lain sedang berjalan. Coba lagi.", "repository_upload_busy")

    active = db.query(Document.id, Document.file_path).filter(
        *active_alumni_filters(), Document.document_type == document_type,
    )
    checksums = {sha256, original_sha256 or sha256}
    duplicate = active.filter(or_(
        Document.content_sha256.in_(checksums), repository_original_sha256().in_(checksums),
    )).first()
    if duplicate is None:
        legacy = active.filter(or_(Document.content_sha256.is_(None), Document.content_sha256 == "")).all()
        for candidate in legacy:
            digest = await run_in_threadpool(stored_pdf_checksum, candidate.file_path, UPLOAD_DIR, MAX_UPLOAD_BYTES)
            if digest in checksums:
                duplicate = candidate
                break

    if duplicate is not None:
        raise CodedHTTPError(409, "PDF yang sama sudah ada di repositori untuk jenis ini.", "repository_duplicate")

@router.post("/upload")
async def upload_document(
    file: UploadFile = File(...),
    document_type: str = Form(...),
    # Kept in the multipart contract for older clients, but never trusted for
    # ownership. Repository documents deliberately have no student owner.
    user_id: Optional[int] = Form(None),
    auto_index_embeddings: bool = Form(False),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    db_doc = await _store_uploaded_document(
        file=file,
        document_type=document_type,
        user_id=None,
        repository_status=REPOSITORY_STATUS_PUBLISHED,
        source_origin="alumni",
        db=db,
    )

    text_cache_status = "completed"
    text_cache_error = None
    chunk_cache_status = "completed"
    chunk_count = 0
    chunk_cache_error = None
    embedding_auto_index = {
        "enabled": auto_index_embeddings,
        "configured": document_embedding_service.embedding_service.is_configured(),
        "embedding_model": document_embedding_service.embedding_service.model,
        "status": "skipped",
        "reason": "disabled_by_request",
    }
    try:
        await run_in_threadpool(document_text_service.get_or_extract_text, db_doc, db)
    except Exception as err:
        text_cache_status = "failed"
        text_cache_error = report_error(err, TEXT_ERROR, operation="upload_text_cache").text

    try:
        chunks = await run_in_threadpool(document_chunk_service.get_or_build_sentence_chunks, db_doc, db)
        chunk_count = len(chunks)
    except Exception as err:
        chunk_cache_status = "failed"
        chunk_cache_error = report_error(err, CHUNK_ERROR, operation="upload_chunk_cache").text

    if auto_index_embeddings:
        try:
            result = await run_in_threadpool(document_embedding_service.ensure_document_embeddings, db_doc, db)
            index_result = result.get("index_result") or {}
            embedding_auto_index = {
                "enabled": True,
                "configured": document_embedding_service.embedding_service.is_configured(),
                "embedding_model": document_embedding_service.embedding_service.model,
                "status": result.get("status"),
                "reason": result.get("reason"),
                "total_chunks": result.get("total_chunks"),
                "total_pending_chunks": result.get("total_pending_chunks"),
                "total_indexed": index_result.get("total_indexed", 0),
                "total_failed": index_result.get("total_failed", 0),
            }
        except Exception as err:
            db.rollback()
            error = report_error(err, EMBEDDING_ERROR, operation="upload_embeddings")
            embedding_auto_index = {
                "enabled": True,
                "configured": document_embedding_service.embedding_service.is_configured(),
                "embedding_model": document_embedding_service.embedding_service.model,
                "status": "failed",
                "reason": "embedding_index_failed",
                "error_id": error.error_id,
            }

    return {
        "id": db_doc.id,
        "user_id": db_doc.user_id,
        "filename": db_doc.title,
        "cover_title": db_doc.cover_title,
        "cover_title_status": db_doc.cover_title_status,
        "document_type": db_doc.document_type,
        "source_origin": db_doc.source_origin,
        "repository_status": db_doc.repository_status,
        "repository_published_at": (
            db_doc.repository_published_at.isoformat()
            if db_doc.repository_published_at
            else None
        ),
        # Clients only need a display name; never disclose the server path.
        "file_path": db_doc.title,
        "text_cache_status": text_cache_status,
        "text_cache_error": text_cache_error,
        "chunk_cache_status": chunk_cache_status,
        "chunk_count": chunk_count,
        "chunk_cache_error": chunk_cache_error,
        "embedding_auto_index": embedding_auto_index,
        "message": (
            f"File berhasil diunggah sebagai dokumen {db_doc.document_type.upper()} "
            "alumni dan diterbitkan ke repositori pembanding."
        ),
    }


@router.post("/upload-and-check", status_code=status.HTTP_202_ACCEPTED)
async def upload_and_check_document(
    file: UploadFile = File(...),
    document_type: str = Form(...),
    user_id: Optional[int] = Form(None),
    candidate_limit: int = Form(20),
    auto_index_embeddings: bool = Form(True),
    auto_index_repository_limit: int = Form(50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Store a PDF and enqueue one durable repository check."""
    if current_user.role not in ("admin", "super_admin", "mahasiswa"):
        raise HTTPException(status_code=403, detail="Akses ditolak.")
    queue_service = _get_check_queue_service()
    settings = queue_service.settings
    if not 1 <= candidate_limit <= settings.max_candidate_limit:
        raise HTTPException(
            status_code=400,
            detail=(
                f"candidate_limit harus berada di antara 1 dan "
                f"{settings.max_candidate_limit}."
            ),
        )
    if not 0 <= auto_index_repository_limit <= settings.max_auto_index_repository_limit:
        raise HTTPException(
            status_code=400,
            detail=(
                "auto_index_repository_limit harus berada di antara 0 dan "
                f"{settings.max_auto_index_repository_limit}."
            ),
        )

    # For this asynchronous flow the authenticated uploader owns the job.
    # ``user_id`` is kept in the form contract for client compatibility.
    effective_user_id = current_user.id
    queue_service.assert_can_enqueue(db, effective_user_id)
    db_doc = await _store_uploaded_document(
        file=file,
        document_type=document_type,
        user_id=effective_user_id,
        repository_status=REPOSITORY_STATUS_DRAFT,
        source_origin="student",
        db=db,
    )

    document_id, stored_reference = db_doc.id, db_doc.file_path
    try:
        check_record, queue_position = queue_service.enqueue(
            db=db,
            document_id=document_id,
            user_id=effective_user_id,
            candidate_limit=candidate_limit,
            auto_index_embeddings=(
                auto_index_embeddings and settings.auto_index_embeddings
            ),
            auto_index_repository_limit=auto_index_repository_limit,
        )
    except Exception:
        db.rollback()
        if not db.query(PlagiarismCheck.id).filter(PlagiarismCheck.document_id == document_id).first():
            db.delete(db_doc)
            db.commit()
            await run_in_threadpool(_delete_managed_upload_file, stored_reference)
        raise

    return {
        "check_id": check_record.id,
        "document_id": db_doc.id,
        "filename": db_doc.title,
        "cover_title": db_doc.cover_title,
        "cover_title_status": db_doc.cover_title_status,
        "document_type": db_doc.document_type,
        "source_origin": db_doc.source_origin,
        "repository_status": db_doc.repository_status,
        "repository_published_at": None,
        "status": check_record.status,
        "progress": check_record.progress,
        "stage": check_record.processing_stage,
        "message": check_record.processing_message,
        "queue_position": queue_position,
        "status_url": f"/api/plagiarism/check/{check_record.id}/status",
        "result_url": f"/api/plagiarism/check/{check_record.id}/matches",
        "poll_after_ms": settings.poll_after_ms,
    }

# Keep both URL forms to avoid FastAPI's automatic slash redirect.  The API is
# served behind HTTPS, and a proxy that rewrites that redirect to HTTP can make
# browsers drop/block an authenticated request before it reaches this handler.
@router.get("", include_in_schema=False)
@router.get("/")
def get_all_documents(
    repository_only: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    - Mahasiswa: hanya dokumen miliknya.
    - Admin: seluruh dokumen.
    """
    query = _visible_documents_query(current_user, db)
    if repository_only:
        query = query.filter(*comparison_source_filters())
    docs = query.order_by(Document.created_at.desc()).all()
    results = []
    for doc in docs:
        results.append({
            "id": doc.id,
            "user_id": doc.user_id,
            "owner_name": doc.user.name if doc.user else "Anonim",
            "owner_identifier": doc.user.identifier if doc.user else "-",
            "title": doc.title,
            "cover_title": doc.cover_title,
            "cover_title_status": doc.cover_title_status,
            "document_type": doc.document_type,
            "source_origin": doc.source_origin,
            "repository_status": doc.repository_status,
            "repository_published_at": (
                doc.repository_published_at.isoformat()
                if doc.repository_published_at
                else None
            ),
            "is_repository_published": is_comparison_source(doc),
            # Keep the legacy response key for the frontend, but return only a
            # display-safe filename rather than the internal storage path.
            "file_path": doc.title,
            "text_cache_status": "completed" if doc.text_extracted_at else "pending",
            "text_extraction_error": public_error_message(doc.text_extraction_error, TEXT_ERROR),
            "chunk_count": len(doc.chunks),
            "created_at": doc.created_at.isoformat() if doc.created_at else None,
        })
    return results


@router.post("/reindex")
def reindex_documents(
    request: Optional[ReindexDocumentsRequest] = Body(default=None),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    document_ids = request.document_ids if request else None
    query = _visible_documents_query(admin, db)
    if document_ids:
        query = query.filter(Document.id.in_(document_ids))

    documents = query.order_by(Document.id.asc()).all()
    results = []
    failed = []

    for document in documents:
        try:
            results.append(document_index_service.reindex_document(document, db))
        except Exception as err:
            error = report_error(err, REINDEX_ERROR, operation="batch_reindex")
            failed.append({
                "document_id": document.id,
                "title": document.title,
                "error": error.text,
                "error_id": error.error_id,
            })

    return {
        "total_requested": len(document_ids) if document_ids else len(documents),
        "total_reindexed": len(results),
        "total_failed": len(failed),
        "results": results,
        "failed": failed,
    }


@router.post("/embeddings")
def index_document_embeddings(
    request: Optional[EmbedDocumentsRequest] = Body(default=None),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not document_embedding_service.embedding_service.is_configured():
        raise HTTPException(
            status_code=500,
            detail="Embedding config belum lengkap. Pastikan EMBED_URL, EMBED_API_KEY, dan EMBED_MODEL tersedia.",
        )

    document_ids = request.document_ids if request else None
    refresh_chunks = request.refresh_chunks if request else False
    refresh_embeddings = request.refresh_embeddings if request else False

    query = _visible_documents_query(admin, db)
    if document_ids:
        query = query.filter(Document.id.in_(document_ids))

    documents = query.order_by(Document.id.asc()).all()
    results = []
    failed = []

    for document in documents:
        try:
            results.append(
                document_embedding_service.index_document_embeddings(
                    document=document,
                    db=db,
                    refresh_chunks=refresh_chunks,
                    refresh_embeddings=refresh_embeddings,
                )
            )
        except Exception as err:
            error = report_error(err, EMBEDDING_ERROR, operation="batch_embeddings")
            failed.append({
                "document_id": document.id,
                "title": document.title,
                "error": error.text,
                "error_id": error.error_id,
            })

    return {
        "embedding_model": document_embedding_service.embedding_service.model,
        "total_requested": len(document_ids) if document_ids else len(documents),
        "total_processed": len(results),
        "total_failed": len(failed),
        "results": results,
        "failed": failed,
    }


@router.post("/{document_id}/reindex")
def reindex_document(
    document_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    document = (
        db.query(Document)
        .filter(Document.id == document_id, Document.deleted_at.is_(None))
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

    try:
        result = document_index_service.reindex_document(document, db)
    except Exception as err:
        raise report_error(err, REINDEX_ERROR, operation="reindex_document").http_exception() from None

    return result


@router.post("/{document_id}/embeddings")
def index_single_document_embeddings(
    document_id: int,
    request: Optional[EmbedDocumentsRequest] = Body(default=None),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not document_embedding_service.embedding_service.is_configured():
        raise HTTPException(
            status_code=500,
            detail="Embedding config belum lengkap. Pastikan EMBED_URL, EMBED_API_KEY, dan EMBED_MODEL tersedia.",
        )

    document = (
        db.query(Document)
        .filter(Document.id == document_id, Document.deleted_at.is_(None))
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

    try:
        return document_embedding_service.index_document_embeddings(
            document=document,
            db=db,
            refresh_chunks=request.refresh_chunks if request else False,
            refresh_embeddings=request.refresh_embeddings if request else False,
        )
    except Exception as err:
        raise report_error(err, EMBEDDING_ERROR, operation="document_embeddings").http_exception() from None

@router.delete("/clear")
def clear_all_documents(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    # A reset is an explicit local-development tool, never an online production
    # maintenance endpoint even when the caller holds an administrator JWT.
    if (
        os.getenv("APP_ENV", "development").strip().lower() != "development"
        or os.getenv("ENABLE_DESTRUCTIVE_RESET", "false").strip().lower() != "true"
    ):
        raise HTTPException(status_code=404, detail="Endpoint tidak tersedia.")
    db.execute(text("TRUNCATE TABLE documents, plagiarism_checks RESTART IDENTITY CASCADE;"))
    db.commit()

    for file_path in UPLOAD_DIR.glob("*.pdf"):
        try:
            file_path.unlink()
        except Exception:
            pass

    return {"message": "Seluruh isi tabel database dan file di folder uploads berhasil dibersihkan, ID telah di-reset ke 1."}


@router.delete("/{document_id}")
def delete_document(
    document_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin-only soft deletion that keeps the document and its artifacts recoverable."""
    document = (
        db.query(Document)
        .filter(Document.id == document_id, Document.deleted_at.is_(None))
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

    check_records = (
        db.query(PlagiarismCheck)
        .filter(PlagiarismCheck.document_id == document_id)
        .all()
    )
    if any(check.status in {"pending", "processing"} for check in check_records):
        raise HTTPException(
            status_code=409,
            detail="Dokumen tidak dapat dihapus saat pengecekan masih diproses.",
        )
    try:
        document_title = document.title
        document.deleted_at = utc_now()
        db.commit()
        db.refresh(document)
    except Exception as error:
        db.rollback()
        raise report_error(error, DELETE_ERROR, operation="delete_document").http_exception() from None

    return {
        "document_id": document_id,
        "title": document_title,
        "soft_deleted": True,
        "soft_deleted_at": document.deleted_at.isoformat() if document.deleted_at else None,
        "deleted_check_count": 0,
        "deleted_file_count": 0,
        "message": (
            f"Dokumen '{document_title}' berhasil dinonaktifkan. "
            "File dan data pengecekan tetap tersimpan."
        ),
    }
