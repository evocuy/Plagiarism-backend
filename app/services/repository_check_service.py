"""Repository similarity checking with persistent processing progress."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database.session import SessionLocal
from app.models.schemas import (
    Document,
    PlagiarismCheck,
    REPOSITORY_STATUS_PUBLISHED,
    SimilarityMatch,
    SimilarityResult,
    utc_now,
)
from app.services import pdf_storage
from app.services.document_chunk_service import DocumentChunkService
from app.services.document_embedding_service import DocumentEmbeddingService
from app.services.document_text_service import DocumentTextService
from app.services.pdf_service import PDFService, PDF_EXTRACTION_VERSION
from app.services.repository_candidate_service import RepositoryCandidateService
from app.services.similarity_result_service import SimilarityResultService, source_code, source_label
from app.services.similarity_service import SimilarityService
from app.services.title_similarity_service import compare_titles
from app.services.repository_policy_service import comparison_source_filters, is_comparison_source
from app.services.error_service import CHECK_ERROR, EMBEDDING_ERROR, TEXT_ERROR, report_error


ProgressReporter = Callable[[int, str, str], None]


def _submission_statistics(extracted, chunks):
    """Measure the checked body exactly once, independent of matched sources."""
    return {
        "submission": {
            "sentence_count": len(chunks),
            "word_count": len((extracted.get("full_text") or "").split()),
            "extraction_version": PDF_EXTRACTION_VERSION,
        }
    }


class RepositoryCheckService:
    """Run a repository check and persist its observable processing state.

    The same service is used by the synchronous legacy endpoint and the
    background upload flow.  Passing ``existing_check_id`` lets the latter
    continue the provisional check created before the HTTP response.
    """

    def __init__(
        self,
        pdf_service: Optional[PDFService] = None,
        similarity_service: Optional[SimilarityService] = None,
        similarity_result_service: Optional[SimilarityResultService] = None,
        document_chunk_service: Optional[DocumentChunkService] = None,
        document_text_service: Optional[DocumentTextService] = None,
        repository_candidate_service: Optional[RepositoryCandidateService] = None,
        document_embedding_service: Optional[DocumentEmbeddingService] = None,
    ):
        self.pdf_service = pdf_service or PDFService()
        self.similarity_service = similarity_service or SimilarityService()
        self.similarity_result_service = similarity_result_service or SimilarityResultService()
        self.document_chunk_service = document_chunk_service or DocumentChunkService(
            pdf_service=self.pdf_service,
            similarity_service=self.similarity_service,
        )
        self.document_text_service = document_text_service or DocumentTextService(
            pdf_service=self.pdf_service,
            similarity_service=self.similarity_service,
        )
        self.repository_candidate_service = repository_candidate_service or RepositoryCandidateService(
            document_chunk_service=self.document_chunk_service,
        )
        self.document_embedding_service = document_embedding_service or DocumentEmbeddingService(
            document_chunk_service=self.document_chunk_service,
        )
        self.logger = logging.getLogger(__name__)

    def run_repository_check(
        self,
        *,
        document_id: int,
        db: Session,
        requester_user_id: Optional[int] = None,
        existing_check_id: Optional[int] = None,
        candidate_limit: int = 20,
        auto_index_embeddings: bool = True,
        auto_index_repository_limit: int = 50,
        report_progress: Optional[ProgressReporter] = None,
    ) -> Dict[str, Any]:
        """Compare one document against the repository and save its results."""
        target_doc = (
            db.query(Document)
            .filter(Document.id == document_id, Document.deleted_at.is_(None))
            .first()
        )
        if not target_doc:
            raise HTTPException(status_code=404, detail="Dokumen target tidak ditemukan.")

        target_owner_id = target_doc.user_id or requester_user_id
        check_record = self._get_or_create_check(
            db=db,
            document_id=target_doc.id,
            effective_user_id=target_owner_id,
            existing_check_id=existing_check_id,
        )

        try:
            self._set_progress(
                check_record,
                db,
                5,
                "preparing",
                "Menyiapkan pengecekan dokumen.",
                report_progress,
            )
            self._set_progress(
                check_record,
                db,
                15,
                "extracting_text",
                "Mengekstrak teks dari dokumen.",
                report_progress,
            )
            try:
                target_data = self.document_text_service.get_or_extract_text(target_doc, db)
                clean_target = self.similarity_service.repository_scoring_text(target_data)
            except Exception as exc:
                raise report_error(exc, TEXT_ERROR, operation="check_target_extraction").http_exception() from None

            self._set_progress(
                check_record,
                db,
                28,
                "building_chunks",
                "Menyiapkan potongan teks untuk perbandingan.",
                report_progress,
            )
            target_chunks = self.document_chunk_service.get_or_build_sentence_chunks(target_doc, db)
            check_record.report_statistics = _submission_statistics(target_data, target_chunks)

            repo_query = db.query(Document).filter(
                Document.id != document_id,
                *comparison_source_filters(),
                Document.document_type == target_doc.document_type,
            )
            if target_owner_id is not None:
                # Jangan membandingkan revisi mahasiswa terhadap dokumen
                # miliknya sendiri. ``IS NULL`` sengaja dipertahankan agar
                # dokumen alumni/admin tanpa pemilik tetap menjadi sumber.
                repo_query = repo_query.filter(
                    or_(
                        Document.user_id.is_(None),
                        Document.user_id != target_owner_id,
                    )
                )
            repo_docs = []
            checksums = set()
            for document in repo_query.order_by(Document.id).all():
                if document.content_sha256:
                    if document.content_sha256 in checksums:
                        continue
                    checksums.add(document.content_sha256)
                repo_docs.append(document)

            check_record.title_similarity = compare_titles(target_doc, repo_docs)
            selection_key = self._selection_key(
                target_doc, repo_docs, candidate_limit, auto_index_embeddings, auto_index_repository_limit,
            )
            previous = self._previous_candidates(db, check_record, target_doc, repo_docs, selection_key)
            self._set_progress(
                check_record,
                db,
                35,
                "indexing_embeddings",
                "Menyiapkan indeks dokumen repositori.",
                report_progress,
            )
            # When every repository document will be compared, candidate
            # retrieval cannot remove any document.  Skip embedding API work
            # and the per-sentence pgvector queries in that common small-repo
            # case; the final TF-IDF score and exact-match detail still run for
            # every repository document.
            candidate_ranking_needed = len(repo_docs) > candidate_limit and not previous
            embedding_auto_index = (
                self._auto_index_embeddings_for_check(
                    target_doc=target_doc,
                    repo_docs=repo_docs,
                    db=db,
                    enabled=auto_index_embeddings,
                    repository_limit=auto_index_repository_limit,
                    report_progress=lambda progress, stage, message: self._set_progress(
                        check_record,
                        db,
                        progress,
                        stage,
                        message,
                        report_progress,
                    ),
                )
                if repo_docs and auto_index_embeddings and candidate_ranking_needed
                else self._empty_embedding_status(
                    enabled=auto_index_embeddings,
                    repository_limit=auto_index_repository_limit,
                    reason=(
                        "reused_candidates"
                        if previous
                        else "skipped_candidate_limit_covers_repository"
                        if repo_docs and candidate_ranking_needed is False and auto_index_embeddings
                        else "disabled_by_request"
                        if not auto_index_embeddings
                        else "repository_empty"
                    ),
                )
            )

            if not repo_docs:
                check_record.comparison_status = "no_comparison_sources"
                check_record.overall_similarity = 0.0
                self._set_progress(
                    check_record,
                    db,
                    96,
                    "generating_highlight",
                    "Menyiapkan salinan PDF hasil pengecekan.",
                    report_progress,
                )
                try:
                    highlighted_file = self._generate_highlighted_pdf(
                        check_record=check_record,
                        target_doc=target_doc,
                        plagiarized_sentences=[],
                        db=db,
                    )
                except Exception as highlight_error:
                    report_error(highlight_error, CHECK_ERROR, operation="empty_repository_highlight")
                    highlighted_file = self._generate_fallback_highlighted_pdf(
                        check_record=check_record,
                        target_doc=target_doc,
                        db=db,
                    )
                self._complete_check(check_record, db, report_progress)
                return {
                    "check_id": check_record.id,
                    "target_document": target_doc.title,
                    "submission_summary": check_record.report_statistics["submission"],
                    "title_similarity": check_record.title_similarity,
                    "highest_similarity_percentage": None,
                    "comparison_status": "no_comparison_sources",
                    "total_repository_checked": 0,
                    "total_repository_available": 0,
                    "total_repository_chunks": 0,
                    "total_target_embedding_chunks": 0,
                    "total_repository_embedding_chunks": 0,
                    "candidate_limit": candidate_limit,
                    "candidate_strategy": "none",
                    "candidate_strategy_reason": "repository_empty",
                    "semantic_search_used": False,
                    "semantic_fallback_reason": None,
                    "embedding_auto_index": embedding_auto_index,
                    "chapter_aware": False,
                    "target_chapters": [],
                    "matches": [],
                    "total_plagiarized_sentences": 0,
                    "highlight_summary": self.similarity_result_service.summarize_highlight_matches(
                        [], rendered=check_record.report_statistics.get("rendered"),
                    ),
                    "message": "Dokumen berhasil disimpan. Belum ada dokumen lain di repositori kampus untuk dibandingkan.",
                    "highlighted_pdf_available": pdf_storage.pdf_available(highlighted_file),
                    "chapter_validation": target_data.get("chapter_validation"),
                }

            self._set_progress(
                check_record,
                db,
                50,
                "selecting_candidates",
                "Mencari dokumen repositori yang relevan.",
                report_progress,
            )
            candidate_result = self.repository_candidate_service.find_candidates(
                target_document=target_doc,
                repository_documents=previous or repo_docs,
                db=db,
                top_k=candidate_limit,
            )
            candidate_docs = [candidate["document"] for candidate in candidate_result["candidates"]]
            if previous:
                candidate_result.update(
                    total_repository_documents=len(repo_docs),
                    candidate_strategy="reused_candidates",
                    candidate_strategy_reason="same_upload_and_repository",
                    semantic_fallback_reason=None,
                )
            if selection_key and candidate_docs:
                check_record.report_statistics = {
                    **check_record.report_statistics,
                    "selection": {"key": selection_key, "ids": [doc.id for doc in candidate_docs]},
                }
            repo_sentences_all = candidate_result["reference_corpus"]

            results = []
            max_score = 0.0
            best_evidence = None
            total_candidates = len(candidate_docs)
            for index, repo_doc in enumerate(sorted(candidate_docs, key=lambda doc: doc.id), start=1):
                progress = 60 + int(18 * index / max(total_candidates, 1))
                self._set_progress(
                    check_record,
                    db,
                    progress,
                    "comparing_documents",
                    f"Membandingkan dokumen {index} dari {total_candidates}.",
                    report_progress,
                )
                try:
                    repo_data = self.document_text_service.get_or_extract_text(repo_doc, db)
                    clean_repo = self.similarity_service.repository_scoring_text(repo_data)
                    score, evidence = self.similarity_service.tfidf_service.score_repository_pair(
                        clean_target, clean_repo,
                    )
                    if best_evidence is None or score > max_score:
                        max_score = score
                        best_evidence = {**evidence, "source_code": source_code(repo_doc.id)}
                    results.append(
                        {
                            "repository_document_id": repo_doc.id,
                            "source_code": source_code(repo_doc.id),
                            "title": repo_doc.cover_title or repo_doc.title,
                            "similarity_score": score,
                            "similarity_percentage": f"{round(score * 100, 2)}%",
                        }
                    )
                except pdf_storage.PDFIntegrityError:
                    raise
                except Exception as repo_err:
                    report_error(repo_err, CHECK_ERROR, operation="compare_repository_source")

            if not results:
                raise RuntimeError("Tidak ada sumber yang berhasil dibandingkan.")
            results.sort(key=lambda item: (-item["similarity_score"], item["repository_document_id"]))
            check_record.overall_similarity = max_score
            check_record.score_explanation = {
                **best_evidence,
                "description": (
                    "Skor tertinggi dihitung dari kata dan pasangan kata berurutan dalam teks bersih. "
                    "Kata yang sama di banyak bagian dapat menaikkan skor walau hanya sedikit "
                    "frasa panjang yang sama persis dan dapat disorot."
                ),
            }
            db.add(check_record)
            db.commit()
            db.refresh(check_record)

            self._set_progress(
                check_record,
                db,
                82,
                "saving_results",
                "Menyimpan hasil kemiripan.",
                report_progress,
            )
            result_records_by_doc_id = {}
            for item in results:
                result_record = self.similarity_result_service.create_result(
                    db=db,
                    check_id=check_record.id,
                    source_document_id=item["repository_document_id"],
                    similarity_score=item["similarity_score"],
                )
                result_records_by_doc_id[item["repository_document_id"]] = result_record

            highlighted_file = None
            plagiarized_sentences: List[Dict[str, Any]] = []
            highlight_summary = self.similarity_result_service.summarize_highlight_matches([])
            try:
                self._set_progress(
                    check_record,
                    db,
                    87,
                    "matching_sentences",
                    "Mencari kalimat yang sama persis.",
                    report_progress,
                )
                lexical_matches = self.similarity_service.find_sentence_matches_per_source(
                    target_sentences=target_chunks,
                    reference_corpus=repo_sentences_all,
                    threshold=0.70,
                )
                # Highlight hanya merepresentasikan kecocokan teks leksikal.
                plagiarized_sentences = self._merge_highlight_matches(lexical_matches)
                highlight_summary = self.similarity_result_service.summarize_highlight_matches(
                    plagiarized_sentences
                )

                self._set_progress(
                    check_record,
                    db,
                    93,
                    "saving_matches",
                    "Menyimpan detail kalimat yang terdeteksi.",
                    report_progress,
                )
                matches_by_source_document_id: Dict[int, List[Dict[str, Any]]] = {}
                for match in plagiarized_sentences:
                    source_document_id = match.get("source_document_id")
                    if source_document_id is not None:
                        matches_by_source_document_id.setdefault(source_document_id, []).append(match)

                for source_document_id, matches in matches_by_source_document_id.items():
                    result_record = result_records_by_doc_id.get(source_document_id)
                    if result_record:
                        self.similarity_result_service.create_matches(
                            db=db,
                            result_id=result_record.id,
                            matches=matches,
                        )

                self._set_progress(
                    check_record,
                    db,
                    96,
                    "generating_highlight",
                    "Membuat PDF dengan penanda kalimat.",
                    report_progress,
                )
                highlighted_file = self._generate_highlighted_pdf(
                    check_record=check_record,
                    target_doc=target_doc,
                    plagiarized_sentences=self._deduplicate_visual_highlight_matches(
                        plagiarized_sentences
                    ),
                    db=db,
                )
            except Exception as highlight_error:
                # Similarity result remains useful even if the optional PDF artifact fails.
                report_error(highlight_error, CHECK_ERROR, operation="repository_highlight")
                highlighted_file = self._generate_fallback_highlighted_pdf(
                    check_record=check_record,
                    target_doc=target_doc,
                    db=db,
                )

            self._complete_check(check_record, db, report_progress)
            highlight_summary.update((check_record.report_statistics or {}).get("rendered", {}))
            return {
                "check_id": check_record.id,
                "target_document": target_doc.title,
                "submission_summary": check_record.report_statistics["submission"],
                "title_similarity": check_record.title_similarity,
                "score_explanation": check_record.score_explanation,
                "highest_similarity_percentage": f"{round(max_score * 100, 2)}%",
                "total_repository_checked": len(results),
                "total_repository_available": candidate_result["total_repository_documents"],
                "total_repository_chunks": candidate_result["total_repository_chunks"],
                "total_target_embedding_chunks": candidate_result["total_target_embedding_chunks"],
                "total_repository_embedding_chunks": candidate_result["total_repository_embedding_chunks"],
                "candidate_limit": candidate_limit,
                "candidate_strategy": candidate_result["candidate_strategy"],
                "candidate_strategy_reason": candidate_result["candidate_strategy_reason"],
                "semantic_search_used": candidate_result["semantic_search_used"],
                "semantic_fallback_reason": candidate_result["semantic_fallback_reason"],
                "embedding_auto_index": embedding_auto_index,
                "chapter_aware": candidate_result["chapter_aware"],
                "target_chapters": candidate_result["target_chapters"],
                "matches": results,
                "total_plagiarized_sentences": len(plagiarized_sentences),
                "highlight_summary": highlight_summary,
                "highlighted_pdf_available": pdf_storage.pdf_available(highlighted_file),
                "chapter_validation": target_data.get("chapter_validation"),
            }
        except Exception as exc:
            self._mark_failed(check_record.id, db, exc)
            raise

    def run_direct_check(
        self,
        *,
        document_id: int,
        reference_document_id: int,
        db: Session,
        requester_user_id: Optional[int] = None,
        existing_check_id: Optional[int] = None,
        report_progress: Optional[ProgressReporter] = None,
    ) -> Dict[str, Any]:
        """Compare one target against one published source through the queue.

        The legacy direct-comparison API used to run this expensive work in the
        FastAPI request process. Keeping it here lets the same single worker,
        quota, status polling, and retry behaviour protect that API too.
        """
        target_doc = (
            db.query(Document)
            .filter(Document.id == document_id, Document.deleted_at.is_(None))
            .first()
        )
        if not target_doc:
            raise HTTPException(status_code=404, detail="Dokumen target tidak ditemukan.")

        target_owner_id = target_doc.user_id or requester_user_id
        check_record = self._get_or_create_check(
            db=db,
            document_id=target_doc.id,
            effective_user_id=target_owner_id,
            existing_check_id=existing_check_id,
        )

        try:
            reference_doc = (
                db.query(Document)
                .filter(
                    Document.id == reference_document_id,
                    Document.deleted_at.is_(None),
                )
                .first()
            )
            if not reference_doc:
                raise HTTPException(status_code=404, detail="Dokumen referensi tidak ditemukan.")
            if reference_doc.id == target_doc.id:
                raise HTTPException(
                    status_code=409,
                    detail="Dokumen tidak dapat dibandingkan dengan dirinya sendiri.",
                )
            if not is_comparison_source(reference_doc):
                raise HTTPException(
                    status_code=409,
                    detail="Dokumen referensi harus berasal dari repositori alumni yang dikelola admin.",
                )
            if reference_doc.document_type != target_doc.document_type:
                raise HTTPException(
                    status_code=409,
                    detail="Dokumen referensi harus memiliki jenis dokumen yang sama.",
                )
            if (
                target_owner_id is not None
                and reference_doc.user_id is not None
                and reference_doc.user_id == target_owner_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Dokumen tidak dapat dibandingkan dengan dokumen milik mahasiswa yang sama.",
                )

            self._set_progress(
                check_record,
                db,
                15,
                "extracting_text",
                "Mengekstrak teks dari dokumen.",
                report_progress,
            )
            target_data = self.document_text_service.get_or_extract_text(target_doc, db)
            reference_data = self.document_text_service.get_or_extract_text(reference_doc, db)

            self._set_progress(
                check_record,
                db,
                45,
                "comparing_documents",
                "Membandingkan dua dokumen.",
                report_progress,
            )
            score = self.similarity_service.calculate_clean_text_similarity(
                target_data["cleaned_text"],
                reference_data["cleaned_text"],
            )
            check_record.overall_similarity = score
            check_record.reference_document_id = reference_doc.id
            check_record.updated_at = utc_now()
            check_record.heartbeat_at = check_record.updated_at
            db.add(check_record)
            db.commit()
            db.refresh(check_record)

            self._set_progress(
                check_record,
                db,
                62,
                "saving_results",
                "Menyimpan hasil kemiripan.",
                report_progress,
            )
            result_record = self.similarity_result_service.create_result(
                db=db,
                check_id=check_record.id,
                source_document_id=reference_doc.id,
                similarity_score=score,
            )

            self._set_progress(
                check_record,
                db,
                78,
                "matching_sentences",
                "Mencari kalimat yang sama persis.",
                report_progress,
            )
            target_chunks = self.document_chunk_service.get_or_build_sentence_chunks(target_doc, db)
            check_record.report_statistics = _submission_statistics(target_data, target_chunks)
            reference_chunks = self.document_chunk_service.get_or_build_sentence_chunks(reference_doc, db)
            lexical_matches = self.similarity_service.find_sentence_matches(
                target_sentences=target_chunks,
                reference_sentences=reference_chunks,
                matched_source=reference_doc.cover_title or reference_doc.title,
                source_document_id=reference_doc.id,
                threshold=0.70,
            )
            plagiarized_sentences = self._merge_highlight_matches(lexical_matches)
            highlight_summary = self.similarity_result_service.summarize_highlight_matches(
                plagiarized_sentences
            )
            self.similarity_result_service.create_matches(
                db=db,
                result_id=result_record.id,
                matches=plagiarized_sentences,
            )

            self._set_progress(
                check_record,
                db,
                96,
                "generating_highlight",
                "Membuat PDF dengan penanda kalimat.",
                report_progress,
            )
            try:
                highlighted_file = self._generate_highlighted_pdf(
                    check_record=check_record,
                    target_doc=target_doc,
                    plagiarized_sentences=self._deduplicate_visual_highlight_matches(
                        plagiarized_sentences
                    ),
                    db=db,
                )
            except Exception as highlight_error:
                report_error(highlight_error, CHECK_ERROR, operation="direct_check_highlight")
                highlighted_file = self._generate_fallback_highlighted_pdf(
                    check_record=check_record,
                    target_doc=target_doc,
                    db=db,
                )

            self._complete_check(check_record, db, report_progress)
            highlight_summary.update((check_record.report_statistics or {}).get("rendered", {}))
            return {
                "check_id": check_record.id,
                "target_document": target_doc.title,
                "submission_summary": check_record.report_statistics["submission"],
                "reference_document": reference_doc.title,
                "similarity_score": round(score, 4),
                "similarity_percentage": f"{round(score * 100, 2)}%",
                "status": check_record.status,
                "total_plagiarized_sentences": len(plagiarized_sentences),
                "highlight_summary": highlight_summary,
                "highlighted_pdf_available": pdf_storage.pdf_available(highlighted_file),
                "chapter_validation": target_data.get("chapter_validation"),
            }
        except Exception as exc:
            self._mark_failed(check_record.id, db, exc)
            raise

    def _get_or_create_check(
        self,
        *,
        db: Session,
        document_id: int,
        effective_user_id: Optional[int],
        existing_check_id: Optional[int],
    ) -> PlagiarismCheck:
        if existing_check_id is not None:
            check_record = db.query(PlagiarismCheck).filter(PlagiarismCheck.id == existing_check_id).first()
            if not check_record or check_record.document_id != document_id:
                raise ValueError("Check proses tidak cocok dengan dokumen yang diproses.")
            for result in list(check_record.similarity_results):
                db.delete(result)
        else:
            check_record = PlagiarismCheck(
                document_id=document_id,
                user_id=effective_user_id,
                overall_similarity=0.0,
            )
            db.add(check_record)

        check_record.status = "processing"
        check_record.comparison_status = "available"
        check_record.title_similarity = None
        check_record.score_explanation = None
        check_record.report_statistics = None
        check_record.progress = 0
        check_record.processing_stage = "queued"
        check_record.processing_message = "Pengecekan sedang menunggu untuk diproses."
        check_record.error_message = None
        check_record.overall_similarity = 0.0
        check_record.highlighted_file_path = None
        check_record.started_at = utc_now()
        check_record.completed_at = None
        check_record.updated_at = utc_now()
        check_record.heartbeat_at = check_record.updated_at
        db.commit()
        db.refresh(check_record)
        return check_record

    def _set_progress(
        self,
        check_record: PlagiarismCheck,
        db: Session,
        progress: int,
        stage: str,
        message: str,
        report_progress: Optional[ProgressReporter] = None,
    ) -> None:
        bounded_progress = max(0, min(99, int(progress)))
        check_record.status = "processing"
        check_record.progress = max(int(check_record.progress or 0), bounded_progress)
        check_record.processing_stage = stage
        check_record.processing_message = message
        check_record.error_message = None
        check_record.started_at = check_record.started_at or utc_now()
        check_record.updated_at = utc_now()
        check_record.heartbeat_at = check_record.updated_at
        db.add(check_record)
        db.commit()
        db.refresh(check_record)
        self._notify_progress(report_progress, check_record.progress, stage, message)

    def _complete_check(
        self,
        check_record: PlagiarismCheck,
        db: Session,
        report_progress: Optional[ProgressReporter],
    ) -> None:
        check_record.status = "completed"
        check_record.progress = 100
        check_record.processing_stage = "completed"
        check_record.processing_message = (
            "Belum ada dokumen alumni pembanding untuk jenis dokumen ini. Kemiripan belum dapat ditentukan."
            if check_record.comparison_status == "no_comparison_sources"
            else "Pengecekan kemiripan selesai."
        )
        check_record.error_message = None
        check_record.completed_at = utc_now()
        check_record.updated_at = utc_now()
        check_record.heartbeat_at = check_record.updated_at
        db.add(check_record)
        db.commit()
        db.refresh(check_record)
        self._notify_progress(report_progress, 100, "completed", check_record.processing_message)

    def _mark_failed(self, check_id: int, db: Session, error: Exception) -> None:
        public_error = report_error(error, CHECK_ERROR, operation="repository_check_failed")
        try:
            db.rollback()
            check_record = db.query(PlagiarismCheck).filter(PlagiarismCheck.id == check_id).first()
            if not check_record:
                return
            check_record.status = "failed"
            check_record.processing_stage = "failed"
            check_record.processing_message = "Pengecekan gagal diproses. Silakan coba lagi."
            check_record.error_message = public_error.text
            check_record.updated_at = utc_now()
            check_record.heartbeat_at = check_record.updated_at
            db.add(check_record)
            db.commit()
        except Exception as persist_error:
            report_error(persist_error, CHECK_ERROR, operation="persist_failed_check")

    def _selection_key(self, target, sources, limit, auto_index, index_limit):
        """Version the shortlist by the exact input files and search configuration."""
        if (len(sources) <= limit or target.user_id is None or not target.content_sha256
                or any(not doc.content_sha256 for doc in sources)):
            return None
        ranking = self.repository_candidate_service
        embeddings = self.document_embedding_service.embedding_service
        inputs = (
            PDF_EXTRACTION_VERSION, target.content_sha256, target.document_type, limit, auto_index, index_limit,
            embeddings.model, embeddings.is_configured(),
            getattr(ranking, "hnsw_ef_search", None), getattr(ranking, "semantic_min_coverage", None),
            getattr(ranking, "semantic_matches_per_chunk", None),
            [(doc.id, doc.content_sha256) for doc in sources],
        )
        return hashlib.sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()

    @staticmethod
    def _previous_candidates(db, check, target, sources, key):
        """Reuse only the owner's completed shortlist. Recompute scores, spans and PDF."""
        if not key or check.user_id != target.user_id:
            return None
        statistics = (
            db.query(PlagiarismCheck.report_statistics)
            .join(Document, Document.id == PlagiarismCheck.document_id)
            .filter(
                PlagiarismCheck.id != check.id,
                PlagiarismCheck.user_id == target.user_id,
                PlagiarismCheck.status == "completed",
                PlagiarismCheck.reference_document_id.is_(None),
                Document.user_id == target.user_id,
                Document.deleted_at.is_(None),
                Document.content_sha256 == target.content_sha256,
                PlagiarismCheck.report_statistics["selection"]["key"].as_string() == key,
            )
            .order_by(PlagiarismCheck.id.desc()).limit(1).scalar()
        )
        if not statistics:
            return None
        ids = statistics["selection"].get("ids")
        if not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids):
            return None
        eligible = {doc.id: doc for doc in sources}
        if len(set(ids)) != len(ids) or any(i not in eligible for i in ids):
            return None
        return [eligible[i] for i in ids]

    def _auto_index_embeddings_for_check(
        self,
        *,
        target_doc: Document,
        repo_docs: Sequence[Document],
        db: Session,
        enabled: bool,
        repository_limit: int,
        report_progress: Optional[ProgressReporter] = None,
    ) -> Dict[str, Any]:
        status: Dict[str, Any] = {
            "enabled": enabled,
            "configured": self.document_embedding_service.embedding_service.is_configured(),
            "embedding_model": self.document_embedding_service.embedding_service.model,
            "repository_limit": repository_limit,
            "target": None,
            "repository": [],
            "total_repository_considered": 0,
            "total_failed": 0,
            "reason": None,
        }
        if not enabled:
            status["reason"] = "disabled_by_request"
            return status
        if not status["configured"]:
            status["reason"] = "embedding_config_not_configured"
            return status

        self._notify_progress(report_progress, 36, "indexing_embeddings", "Mengindeks dokumen yang diunggah.")
        try:
            target_result = self.document_embedding_service.ensure_document_embeddings(target_doc, db)
            status["target"] = self._summarize_embedding_index_result(target_result)
            if target_result.get("status") == "failed":
                status["total_failed"] += 1
            target_indexed_chunks = target_result.get("total_indexed_chunks") or 0
            target_newly_indexed = (target_result.get("index_result") or {}).get("total_indexed") or 0
            if target_result.get("status") == "failed" or (
                target_indexed_chunks == 0
                and target_newly_indexed == 0
                and target_result.get("reason") in {"previous_embedding_errors", "embedding_config_not_configured"}
            ):
                status["reason"] = "target_embedding_unavailable_tfidf_fallback"
                return status
        except Exception as err:
            db.rollback()
            error = report_error(err, EMBEDDING_ERROR, operation="check_target_embeddings")
            status["target"] = {
                "document_id": target_doc.id,
                "title": target_doc.title,
                "status": "failed",
                "reason": "embedding_index_failed",
                "error_id": error.error_id,
            }
            status["total_failed"] += 1
            status["reason"] = "target_embedding_failed_tfidf_fallback"
            return status

        repository_docs_to_index = list(repo_docs[:repository_limit]) if repository_limit else []
        status["total_repository_considered"] = len(repository_docs_to_index)
        if not repository_docs_to_index:
            status["reason"] = status["reason"] or "repository_auto_index_empty"
            return status

        total_to_index = len(repository_docs_to_index)
        for index, document in enumerate(repository_docs_to_index, start=1):
            progress = 36 + int(12 * index / max(total_to_index, 1))
            self._notify_progress(
                report_progress,
                progress,
                "indexing_embeddings",
                f"Mengindeks dokumen repositori {index} dari {total_to_index}.",
            )
            try:
                result = self.document_embedding_service.ensure_document_embeddings(document, db)
                status["repository"].append(self._summarize_embedding_index_result(result))
                if result.get("status") == "failed":
                    status["total_failed"] += 1
            except Exception as err:
                db.rollback()
                error = report_error(err, EMBEDDING_ERROR, operation="check_repository_embeddings")
                status["repository"].append(
                    {
                        "document_id": document.id,
                        "title": document.title,
                        "status": "failed",
                        "reason": "embedding_index_failed",
                        "error_id": error.error_id,
                    }
                )
                status["total_failed"] += 1
                if isinstance(err, pdf_storage.PDFStorageError) and err.retryable:
                    # Repository auto-indexing is optional. Avoid retrying an
                    # unavailable object store for every document in this check.
                    status["reason"] = "repository_storage_temporarily_unavailable"
                    break

        status["reason"] = status["reason"] or "best_effort_completed"
        return status

    @staticmethod
    def _summarize_embedding_index_result(result: Dict[str, Any]) -> Dict[str, Any]:
        index_result = result.get("index_result") or {}
        return {
            "document_id": result.get("document_id"),
            "title": result.get("title"),
            "status": result.get("status"),
            "reason": result.get("reason"),
            "total_chunks": result.get("total_chunks"),
            "total_indexed_chunks": result.get("total_indexed_chunks"),
            "total_pending_chunks": result.get("total_pending_chunks"),
            "total_failed_chunks": result.get("total_failed_chunks"),
            "total_indexed": index_result.get("total_indexed", 0),
            "total_failed": index_result.get("total_failed", 0),
        }

    def _empty_embedding_status(
        self,
        *,
        enabled: bool,
        repository_limit: int,
        reason: str = "repository_empty",
    ) -> Dict[str, Any]:
        return {
            "enabled": enabled,
            "configured": self.document_embedding_service.embedding_service.is_configured(),
            "embedding_model": self.document_embedding_service.embedding_service.model,
            "repository_limit": repository_limit,
            "target": None,
            "repository": [],
            "total_repository_considered": 0,
            "total_failed": 0,
            "reason": reason,
        }

    def repair_highlighted_pdf(self, check_id: int, db: Session, *, refresh_existing: bool = False) -> str:
        """Render stored matches again, skipping available reports unless explicitly requested."""
        check = (
            db.query(PlagiarismCheck)
            .join(Document, Document.id == PlagiarismCheck.document_id)
            .filter(PlagiarismCheck.id == check_id, Document.deleted_at.is_(None))
            .with_for_update(of=(PlagiarismCheck, Document))
            .one_or_none()
        )
        if check is None:
            return "not_found"
        if check.status != "completed":
            return "not_completed"

        reference = check.highlighted_file_path
        if pdf_storage.is_minio_reference(reference):
            available = pdf_storage.get_minio_storage().exists(reference)
        else:
            available = pdf_storage.pdf_available(reference)
        if available and not refresh_existing:
            return "already_available"

        stored_matches = (
            db.query(
                SimilarityMatch.submitted_text,
                SimilarityMatch.page_number,
                SimilarityMatch.page_start_position,
                SimilarityMatch.page_end_position,
                SimilarityResult.source_document_id,
                SimilarityMatch.source_chapter,
                SimilarityMatch.source_page_number,
            )
            .join(SimilarityResult, SimilarityResult.id == SimilarityMatch.result_id)
            .filter(SimilarityResult.check_id == check_id)
            .order_by(SimilarityMatch.id)
        )
        matches = ({
            "sentence": match.submitted_text,
            "page": match.page_number,
            "page_start_position": match.page_start_position,
            "page_end_position": match.page_end_position,
            "source_document_id": match.source_document_id,
            "source_chapter": match.source_chapter,
            "source_page": match.source_page_number,
        } for match in stored_matches)
        visual_matches = self._deduplicate_visual_highlight_matches(matches)
        if available and not any(match["source_labels"] for match in visual_matches):
            return "no_source_matches"
        self._generate_highlighted_pdf(
            check_record=check,
            target_doc=check.document,
            plagiarized_sentences=visual_matches,
            db=db,
            require_source_hover=available,
        )
        return "repaired"

    def _generate_highlighted_pdf(
        self,
        *,
        check_record: PlagiarismCheck,
        target_doc: Document,
        plagiarized_sentences: Iterable[Dict[str, Any]],
        db: Session,
        require_source_hover: bool = False,
    ) -> str:
        # A detached attempt must never overwrite a later attempt's PDF.
        attempt = f"_attempt_{check_record.attempt_count}" if check_record.attempt_count else ""
        output_filename = f"highlighted_check_{check_record.id}{attempt}_{Path(target_doc.file_path).stem}.pdf"
        render_stats = {}
        with pdf_storage.verified_pdf_source(target_doc.file_path, target_doc.content_sha256) as source:
            highlighted_file = self.pdf_service.generate_highlighted_pdf(
                source_pdf_path=source,
                plagiarized_sentences=plagiarized_sentences,
                output_filename=output_filename,
                require_source_hover=require_source_hover,
                render_stats=render_stats,
            )
        if render_stats:
            check_record.report_statistics = {**(check_record.report_statistics or {}), "rendered": render_stats}
        check_record.highlighted_file_path = highlighted_file
        check_record.updated_at = utc_now()
        check_record.heartbeat_at = check_record.updated_at
        db.add(check_record)
        db.commit()
        db.refresh(check_record)
        return highlighted_file

    def _generate_fallback_highlighted_pdf(
        self,
        *,
        check_record: PlagiarismCheck,
        target_doc: Document,
        db: Session,
    ) -> Optional[str]:
        try:
            return self._generate_highlighted_pdf(
                check_record=check_record,
                target_doc=target_doc,
                plagiarized_sentences=[],
                db=db,
            )
        except Exception as fallback_error:
            self.logger.warning(
                "Gagal membuat fallback PDF untuk check %s: %s",
                check_record.id,
                fallback_error,
            )
            return None

    @staticmethod
    def _merge_highlight_matches(*match_groups: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        seen = set()
        for group in match_groups:
            for match in group or []:
                key = (
                    match.get("page"),
                    (match.get("sentence") or "").strip().lower(),
                    match.get("source_document_id"),
                    (match.get("reference_sentence") or "").strip().lower(),
                    match.get("match_type"),
                    match.get("page_start_position"),
                    match.get("page_end_position"),
                )
                if key not in seen:
                    seen.add(key)
                    merged.append(match)
        return merged

    @staticmethod
    def _deduplicate_visual_highlight_matches(
        matches: Iterable[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Keep one PDF annotation for a target segment shared by many sources."""
        visual_matches = {}
        for match in matches or []:
            sentence = " ".join((match.get("sentence") or "").split()).casefold()
            if not sentence:
                continue
            start, end = match.get("page_start_position"), match.get("page_end_position")
            if start is None or end is None:
                start, end = match.get("start_position"), match.get("end_position")
            key = (match.get("page"), sentence, start, end)
            if key not in visual_matches:
                visual_matches[key] = {**match, "source_labels": []}
            labels = visual_matches[key]["source_labels"]
            label = source_label(match)
            if label and label not in labels:
                labels.append(label)
        return list(visual_matches.values())

    def _notify_progress(
        self,
        report_progress: Optional[ProgressReporter],
        progress: int,
        stage: str,
        message: str,
    ) -> None:
        if not report_progress:
            return
        try:
            report_progress(progress, stage, message)
        except Exception as callback_error:
            self.logger.warning("Gagal mengirim pembaruan progress: %s", callback_error)


def run_repository_check_in_background(
    *,
    document_id: int,
    check_id: int,
    requester_user_id: Optional[int],
    candidate_limit: int = 20,
    auto_index_embeddings: bool = True,
    auto_index_repository_limit: int = 50,
    session_factory=SessionLocal,
    service_factory=RepositoryCheckService,
) -> None:
    """Execute a persisted check using a database session owned by the task."""
    logger = logging.getLogger(__name__)
    db = session_factory()
    try:
        service = service_factory()
        service.run_repository_check(
            document_id=document_id,
            db=db,
            requester_user_id=requester_user_id,
            existing_check_id=check_id,
            candidate_limit=candidate_limit,
            auto_index_embeddings=auto_index_embeddings,
            auto_index_repository_limit=auto_index_repository_limit,
        )
    except Exception as exc:
        # The service normally persists this state itself.  This fallback also
        # covers errors before its processing loop can start.
        public_error = report_error(exc, CHECK_ERROR, operation="background_check_failed")
        try:
            db.rollback()
            check_record = db.query(PlagiarismCheck).filter(PlagiarismCheck.id == check_id).first()
            if check_record and check_record.status != "completed":
                check_record.status = "failed"
                check_record.processing_stage = "failed"
                check_record.processing_message = "Pengecekan gagal diproses. Silakan coba lagi."
                check_record.error_message = public_error.text
                check_record.updated_at = utc_now()
                check_record.heartbeat_at = check_record.updated_at
                db.add(check_record)
                db.commit()
        except Exception as persist_error:
            report_error(persist_error, CHECK_ERROR, operation="persist_background_failure")
    finally:
        db.close()


def run_direct_check_in_background(
    *,
    document_id: int,
    reference_document_id: int,
    check_id: int,
    requester_user_id: Optional[int],
    session_factory=SessionLocal,
    service_factory=RepositoryCheckService,
    **_ignored: Any,
) -> None:
    """Execute the legacy two-document comparison outside the API process."""
    logger = logging.getLogger(__name__)
    db = session_factory()
    try:
        service = service_factory()
        service.run_direct_check(
            document_id=document_id,
            reference_document_id=reference_document_id,
            db=db,
            requester_user_id=requester_user_id,
            existing_check_id=check_id,
        )
    except Exception as exc:
        public_error = report_error(exc, CHECK_ERROR, operation="background_direct_check_failed")
        try:
            db.rollback()
            check_record = db.query(PlagiarismCheck).filter(PlagiarismCheck.id == check_id).first()
            if check_record and check_record.status != "completed":
                check_record.status = "failed"
                check_record.processing_stage = "failed"
                check_record.processing_message = "Pengecekan gagal diproses. Silakan coba lagi."
                check_record.error_message = public_error.text
                check_record.updated_at = utc_now()
                check_record.heartbeat_at = check_record.updated_at
                db.add(check_record)
                db.commit()
        except Exception as persist_error:
            report_error(persist_error, CHECK_ERROR, operation="persist_direct_failure")
    finally:
        db.close()
