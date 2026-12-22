import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException
from urllib3.exceptions import ProtocolError

from app.database.session import Base
from app.models.schemas import Document, PlagiarismCheck, SimilarityMatch, SimilarityResult, User, utc_now
from app.routes.plagiarism import (
    get_check_history,
    get_check_matches,
    get_check_processing_status,
    get_check_top_matches,
)
from app.routes import documents as document_routes
from app.services import pdf_storage
from app.services.repository_check_service import (
    RepositoryCheckService,
    run_repository_check_in_background,
)


def _make_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(bind=engine)
    return session_local()


class FakeTextService:
    def __init__(self, error=None):
        self.error = error

    def get_or_extract_text(self, _document, _db):
        if self.error:
            raise self.error
        return {
            "cleaned_text": "sistem informasi akademik",
            "chapter_validation": {"has_warning": False},
        }


class FakeChunkService:
    def get_or_build_sentence_chunks(self, _document, _db):
        return [
            {
                "sentence": "Sistem informasi akademik.",
                "clean": "sistem informasi akademik",
                "page": 1,
            }
        ]

    @staticmethod
    def to_reference_corpus(chunks, matched_source, source_document_id=None):
        return [
            {
                "clean": chunk["clean"],
                "sentence": chunk["sentence"],
                "matched_source": matched_source,
                "source_document_id": source_document_id,
                "source_chunk_index": chunk.get("chunk_index"),
                "source_page": chunk.get("page"),
                "chapter": chunk.get("chapter"),
            }
            for chunk in chunks
        ]


class FakePdfService:
    def generate_highlighted_pdf(self, **_kwargs):
        return ""


class FakeEmbeddingEngine:
    model = "test-model"

    @staticmethod
    def is_configured():
        return False


class FakeEmbeddingService:
    embedding_service = FakeEmbeddingEngine()


def _make_service(text_service):
    return RepositoryCheckService(
        pdf_service=FakePdfService(),
        document_text_service=text_service,
        document_chunk_service=FakeChunkService(),
        document_embedding_service=FakeEmbeddingService(),
    )


def test_repeat_upload_reuses_only_eligible_shortlist_for_same_owner(monkeypatch):
    with _make_session() as db:
        service = _make_service(FakeTextService())
        ranking = service.repository_candidate_service
        original = ranking.find_candidates
        calls = []

        def varying_search(**kwargs):
            sources = kwargs["repository_documents"]
            if len(sources) > kwargs["top_k"]:
                calls.append(len(sources))
                # Simulate approximate retrieval changing on each call.
                start = len(calls) % 2
                kwargs["repository_documents"] = sources[start:start + kwargs["top_k"]][::-1]
            result = original(**kwargs)
            result["total_repository_documents"] = len(sources)
            return result

        monkeypatch.setattr(ranking, "find_candidates", varying_search)
        owners = [User(identifier=name, role="mahasiswa", password="unused") for name in ("first", "second")]
        sources = [Document(title=f"source-{i}", file_path=f"source-{i}.pdf", document_type="proposal",
                            repository_status="published", source_origin="alumni", content_sha256=str(i) * 64)
                   for i in range(1, 5)]
        db.add_all(owners + sources)
        db.commit()

        def run(owner, checksum="a", limit=2):
            target = Document(title="upload", file_path="upload.pdf", user_id=owner.id,
                              content_sha256=checksum * 64, document_type="proposal")
            db.add(target)
            db.commit()
            return service.run_repository_check(
                document_id=target.id, db=db, candidate_limit=limit, auto_index_embeddings=False,
            )

        first = run(owners[0])
        second = run(owners[0])
        assert calls == [4]
        assert second["candidate_strategy"] == "reused_candidates"
        assert second["total_repository_available"] == 4
        assert first["check_id"] != second["check_id"]
        assert first["matches"] == second["matches"]
        assert [item["repository_document_id"] for item in first["matches"]] == [s.id for s in sources[1:3]]
        detail = get_check_matches(second["check_id"], current_user=owners[0], db=db)
        assert detail["submission_summary"]["sentence_count"] == 1
        assert "selection" not in detail and "report_statistics" not in detail
        assert run(owners[1])["matches"] != first["matches"]
        run(owners[0], checksum="b")
        run(owners[0], limit=1)
        sources[1].deleted_at = utc_now()
        db.commit()
        after_delete = run(owners[0])
        assert calls == [4, 4, 4, 4, 3]
        assert sources[1].id not in {m["repository_document_id"] for m in after_delete["matches"]}


def _create_pending_check(db):
    document = Document(
        title="proposal.pdf",
        document_type="proposal",
        file_path="proposal.pdf",
    )
    db.add(document)
    db.commit()
    db.refresh(document)

    check = PlagiarismCheck(
        document_id=document.id,
        overall_similarity=0.0,
        status="pending",
        progress=0,
        processing_stage="queued",
    )
    db.add(check)
    db.commit()
    db.refresh(check)
    return document, check


def test_repository_auto_index_stops_after_exhausted_storage_retry():
    with _make_session() as db:
        target = Document(id=1, title="target.pdf")
        sources = [Document(id=2, title="first.pdf"), Document(id=3, title="second.pdf")]
        indexed = []

        class StorageFailureEmbeddingService:
            embedding_service = FakeEmbeddingEngine()
            embedding_service.is_configured = lambda: True

            def ensure_document_embeddings(self, document, _db):
                indexed.append(document.id)
                if document == target:
                    return {"status": "skipped", "total_indexed_chunks": 1}
                with pdf_storage._storage_errors("read_object_body"):
                    raise ProtocolError("synthetic connection reset", ConnectionResetError())

        service = _make_service(FakeTextService())
        service.document_embedding_service = StorageFailureEmbeddingService()
        result = service._auto_index_embeddings_for_check(
            target_doc=target, repo_docs=sources, db=db, enabled=True, repository_limit=2,
        )
        assert indexed == [target.id, sources[0].id]
        assert result["total_failed"] == 1
        assert result["reason"] == "repository_storage_temporarily_unavailable"


def test_repository_check_reuses_provisional_check_and_completes_progress():
    db = _make_session()
    document, provisional_check = _create_pending_check(db)
    progress_events = []

    result = _make_service(FakeTextService()).run_repository_check(
        document_id=document.id,
        existing_check_id=provisional_check.id,
        requester_user_id=None,
        db=db,
        auto_index_embeddings=False,
        report_progress=lambda progress, stage, _message: progress_events.append((progress, stage)),
    )

    db.refresh(provisional_check)
    assert result["check_id"] == provisional_check.id
    assert provisional_check.status == "completed"
    assert provisional_check.progress == 100
    assert provisional_check.processing_stage == "completed"
    assert provisional_check.completed_at is not None
    assert provisional_check.comparison_status == "no_comparison_sources"
    status = get_check_processing_status(provisional_check.id, current_user=User(role="admin"), db=db)
    assert status["overall_similarity"] is None
    assert status["similarity_percentage"] is None
    assert "Belum ada dokumen alumni pembanding" in status["message"]
    result_payload = get_check_matches(provisional_check.id, current_user=User(role="admin"), db=db)
    assert result_payload["highest_similarity_percentage"] is None
    assert [progress for progress, _stage in progress_events] == [5, 15, 28, 35, 96, 100]


def test_repository_check_uses_only_published_same_type_external_sources():
    db = _make_session()
    owner = User(identifier="target-owner", password="secret", role="mahasiswa")
    other_owner = User(identifier="other-owner", password="secret", role="mahasiswa")
    db.add_all([owner, other_owner])
    db.commit()
    db.refresh(owner)
    db.refresh(other_owner)

    target = Document(
        user_id=owner.id,
        title="target.pdf",
        document_type="skripsi",
        file_path="target.pdf",
        repository_status="draft",
    )
    eligible_student_source = Document(
        user_id=other_owner.id,
        title="eligible-student.pdf",
        document_type="skripsi",
        file_path="eligible-student.pdf",
        repository_status="published",
    )
    eligible_ownerless_source = Document(
        source_origin="alumni",
        title="eligible-ownerless.pdf",
        document_type="skripsi",
        file_path="eligible-ownerless.pdf",
        repository_status="published",
        content_sha256="a" * 64,
    )
    duplicate = Document(
        source_origin="alumni",
        title="duplicate.pdf",
        document_type="skripsi",
        file_path="duplicate.pdf",
        repository_status="published",
        content_sha256=eligible_ownerless_source.content_sha256,
    )
    draft_source = Document(
        user_id=other_owner.id,
        title="draft.pdf",
        document_type="skripsi",
        file_path="draft.pdf",
        repository_status="draft",
    )
    other_type_source = Document(
        user_id=other_owner.id,
        title="proposal.pdf",
        document_type="proposal",
        file_path="proposal.pdf",
        repository_status="published",
    )
    same_owner_source = Document(
        user_id=owner.id,
        title="same-owner.pdf",
        document_type="skripsi",
        file_path="same-owner.pdf",
        repository_status="published",
    )
    deleted_source = Document(
        user_id=other_owner.id,
        title="deleted.pdf",
        document_type="skripsi",
        file_path="deleted.pdf",
        repository_status="published",
        deleted_at=utc_now(),
    )
    db.add_all(
        [
            target,
            eligible_student_source,
            eligible_ownerless_source,
            duplicate,
            draft_source,
            other_type_source,
            same_owner_source,
            deleted_source,
        ]
    )
    db.commit()

    result = _make_service(FakeTextService()).run_repository_check(
        document_id=target.id,
        requester_user_id=owner.id,
        db=db,
        auto_index_embeddings=False,
        candidate_limit=20,
    )

    expected_source_ids = {eligible_ownerless_source.id}
    persisted_source_ids = {
        source_document_id
        for (source_document_id,) in db.query(SimilarityResult.source_document_id).all()
    }
    assert result["total_repository_available"] == 1
    assert result["total_repository_checked"] == 1
    assert {item["repository_document_id"] for item in result["matches"]} == expected_source_ids
    assert persisted_source_ids == expected_source_ids
    assert get_check_matches(result["check_id"], current_user=owner, db=db)["total_repository_available"] == 1


def test_title_suggestions_are_a_snapshot_independent_of_content_scores(monkeypatch):
    monkeypatch.setenv("TITLE_SIMILARITY_THRESHOLD", "0.70")
    db = _make_session()
    owner = User(identifier="test-title", password="unused", role="mahasiswa")
    db.add(owner)
    db.flush()
    title = "Analisis Kinerja Sistem Perpustakaan Digital"
    target = Document(title="test.pdf", user_id=owner.id, file_path="test.pdf", document_type="proposal",
                      cover_title=title, cover_title_status="extracted")
    source = Document(title="a.pdf", file_path="a.pdf", source_origin="alumni", repository_status="published",
                      document_type="proposal", cover_title=title, cover_title_status="extracted")
    db.add_all([target, source,
                Document(title="b.pdf", file_path="b.pdf", document_type="skripsi", source_origin="alumni",
                         repository_status="published", cover_title=title),
                Document(title="c.pdf", file_path="c.pdf", document_type="proposal", cover_title=title,
                         source_origin="student", repository_status="published")])
    db.commit()
    service = _make_service(FakeTextService())

    def run():
        return service.run_repository_check(document_id=target.id, requester_user_id=owner.id,
                                            db=db, auto_index_embeddings=False)

    before = run()
    assert before["title_similarity"]["source_codes"] == [f"AL-{source.id}"]
    source.cover_title = "Pengukuran Kelembapan Tanah"
    db.commit()
    after = run()
    assert after["title_similarity"]["count"] == 0
    assert before["highest_similarity_percentage"] == after["highest_similarity_percentage"]
    detail = get_check_matches(before["check_id"], current_user=owner, db=db)
    assert detail["title_similarity"] == before["title_similarity"]
    assert detail["cover_title"] == title


def test_proposal_stays_without_comparison_sources_when_only_alumni_theses_exist():
    db = _make_session()
    target, _ = _create_pending_check(db)
    db.add(Document(title="alumni.pdf", file_path="alumni.pdf", document_type="skripsi",
                    source_origin="alumni", repository_status="published"))
    db.commit()
    result = _make_service(FakeTextService()).run_repository_check(
        document_id=target.id, db=db, auto_index_embeddings=False,
    )
    assert result["comparison_status"] == "no_comparison_sources"
    assert result["total_repository_available"] == 0
    assert result["highest_similarity_percentage"] is None
    assert db.query(SimilarityResult).count() == 0


def test_repository_check_marks_provisional_check_failed_without_exposing_raw_error():
    db = _make_session()
    document, provisional_check = _create_pending_check(db)

    try:
        _make_service(FakeTextService(error=RuntimeError("internal parser detail"))).run_repository_check(
            document_id=document.id,
            existing_check_id=provisional_check.id,
            requester_user_id=None,
            db=db,
            auto_index_embeddings=False,
        )
    except Exception:
        pass
    else:
        raise AssertionError("Expected repository check to fail")

    db.refresh(provisional_check)
    assert provisional_check.status == "failed"
    assert provisional_check.processing_stage == "failed"
    assert provisional_check.error_message.startswith("Pengecekan gagal diproses. Silakan coba lagi. (ID error: ")
    assert "internal parser detail" not in provisional_check.error_message


def test_background_runner_opens_and_closes_its_own_session():
    calls = []

    class FakeSession:
        def close(self):
            calls.append("closed")

    class FakeService:
        def run_repository_check(self, **kwargs):
            calls.append(kwargs)

    run_repository_check_in_background(
        document_id=7,
        check_id=11,
        requester_user_id=3,
        auto_index_embeddings=False,
        session_factory=FakeSession,
        service_factory=FakeService,
    )

    assert calls[0]["document_id"] == 7
    assert calls[0]["existing_check_id"] == 11
    assert calls[0]["requester_user_id"] == 3
    assert calls[-1] == "closed"


def test_visual_highlight_deduplication_keeps_one_annotation_per_target_segment():
    matches = [
        {
            "page": 13,
            "sentence": "Kalimat yang sama persis.",
            "start_position": 0,
            "end_position": 25,
            "source_document_id": 4,
        },
        {
            "page": 13,
            "sentence": "Kalimat yang sama persis.",
            "start_position": 0,
            "end_position": 25,
            "source_document_id": 6,
        },
    ]

    visual_matches = RepositoryCheckService._deduplicate_visual_highlight_matches(matches)

    assert visual_matches == [{**matches[0], "source_labels": ["AL-4", "AL-6"]}]


def test_status_endpoint_returns_progress_only_to_the_check_owner():
    db = _make_session()
    owner = User(identifier="owner", password="secret", role="mahasiswa")
    other_student = User(identifier="other", password="secret", role="mahasiswa")
    db.add_all([owner, other_student])
    db.commit()
    db.refresh(owner)
    db.refresh(other_student)

    document = Document(
        user_id=owner.id,
        title="proposal.pdf",
        document_type="proposal",
        file_path="proposal.pdf",
    )
    db.add(document)
    db.commit()
    db.refresh(document)
    check = PlagiarismCheck(
        document_id=document.id,
        user_id=owner.id,
        overall_similarity=0.0,
        status="processing",
        progress=55,
        processing_stage="comparing_documents",
        processing_message="Membandingkan dokumen 1 dari 2.",
    )
    db.add(check)
    db.commit()
    db.refresh(check)

    payload = get_check_processing_status(check.id, current_user=owner, db=db)
    assert payload["progress"] == 55
    assert payload["stage"] == "comparing_documents"
    assert payload["is_finished"] is False
    assert payload["queue_position"] is None

    check.status = "pending"
    db.commit()
    assert get_check_processing_status(check.id, current_user=owner, db=db)["queue_position"] == 1

    try:
        get_check_processing_status(check.id, current_user=other_student, db=db)
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("Expected another student to be denied")


def test_matches_endpoint_returns_final_payload_after_progress_completes():
    db = _make_session()
    owner = User(identifier="owner", password="secret", role="mahasiswa")
    source_owner = User(identifier="source-owner", password="secret", role="mahasiswa")
    db.add_all([owner, source_owner])
    db.commit()
    db.refresh(owner)
    db.refresh(source_owner)

    target = Document(
        user_id=owner.id,
        title="target.pdf",
        document_type="proposal",
        file_path="target.pdf",
        extraction_metadata={
            "chapter_validation": {
                "has_warning": False,
                "detected_chapters": [{"chapter": 1, "page": 1}],
            }
        },
    )
    source = Document(
        source_origin="alumni",
        title="source.pdf",
        document_type="proposal",
        file_path="source.pdf",
        repository_status="published",
    )
    db.add_all([target, source])
    db.commit()
    db.refresh(target)
    db.refresh(source)

    check = PlagiarismCheck(
        document_id=target.id,
        user_id=owner.id,
        overall_similarity=0.816,
        status="completed",
        progress=100,
        processing_stage="completed",
        processing_message="Pengecekan kemiripan selesai.",
    )
    db.add(check)
    db.commit()
    db.refresh(check)

    result = SimilarityResult(
        check_id=check.id,
        source_document_id=source.id,
        similarity_score=0.816,
    )
    db.add(result)
    db.commit()
    db.refresh(result)
    db.add(
        SimilarityMatch(
            result_id=result.id,
            source_text="Kalimat sumber yang sama.",
            submitted_text="Kalimat target yang sama.",
            similarity_score=0.915,
            page_number=3,
            start_position=0,
            end_position=25,
        )
    )
    db.commit()

    payload = get_check_matches(check.id, current_user=owner, db=db)

    assert payload["status"] == "completed"
    assert payload["target_document"] == "target.pdf"
    assert payload["highest_similarity_percentage"] == "81.6%"
    assert payload["similarity_metric"] == "max_document_tfidf_cosine"
    assert payload["total_repository_checked"] == 1
    assert payload["total_repository_available"] == 1
    assert payload["matches"] == [
        {
            "repository_document_id": source.id,
            "source_code": f"AL-{source.id}",
            "title": "source.pdf",
            "similarity_score": 0.816,
            "similarity_percentage": "81.6%",
        }
    ]
    assert payload["total_plagiarized_sentences"] == 1
    assert payload["highlight_summary"]["highlighted_match_count"] == 1
    assert payload["highlight_summary"]["highlighted_page_numbers"] == [3]
    assert payload["highlight_summary"]["source_documents"][0]["title"] == "source.pdf"
    assert payload["chapter_validation"]["has_warning"] is False
    assert payload["results"][0]["matches"][0]["submitted_text"] == "Kalimat target yang sama."
    legacy = payload["results"][0]["matches"][0]
    assert legacy["source_code"] == f"AL-{source.id}"
    assert legacy["source_chapter"] is None and legacy["source_page_number"] is None


def test_top_matches_endpoint_returns_only_three_highest_sources_for_history():
    db = _make_session()
    owner = User(identifier="owner", password="secret", role="mahasiswa")
    outsider = User(identifier="outsider", password="secret", role="mahasiswa")
    db.add_all([owner, outsider])
    db.commit()
    db.refresh(owner)
    db.refresh(outsider)

    target = Document(
        user_id=owner.id,
        title="target.pdf",
        document_type="skripsi",
        file_path="target.pdf",
    )
    sources = [
        Document(title=f"source-{number}.pdf", document_type="skripsi", file_path=f"source-{number}.pdf")
        for number in range(1, 5)
    ]
    db.add_all([target, *sources])
    db.commit()
    db.refresh(target)
    for source in sources:
        db.refresh(source)

    check = PlagiarismCheck(
        document_id=target.id,
        user_id=owner.id,
        overall_similarity=0.91,
        status="completed",
        progress=100,
    )
    db.add(check)
    db.commit()
    db.refresh(check)

    scores = [0.32, 0.91, 0.65, 0.80]
    for source, score in zip(sources, scores):
        result = SimilarityResult(
            check_id=check.id,
            source_document_id=source.id,
            similarity_score=score,
        )
        db.add(result)
        db.flush()
        db.add(
            SimilarityMatch(
                result_id=result.id,
                source_text="Kalimat sumber.",
                submitted_text=("Teks terpanjang paling banyak ditemukan dalam sumber ini."
                                if source.id == sources[0].id else "Kalimat target."),
                similarity_score=0.9,
                page_number=2,
            )
        )
    db.commit()

    payload = get_check_top_matches(check.id, current_user=owner, db=db)
    history = get_check_history(current_user=owner, db=db)
    evidence = get_check_matches(check.id, current_user=owner, db=db)["highlight_summary"]["source_documents"]
    assert evidence[0]["document_id"] == sources[0].id and evidence[0]["similarity_rank"] == 4

    assert payload["total_repository_checked"] == 4
    assert payload["top_match_count"] == 3
    assert payload["top_matches"][0]["source_code"] == f"AL-{sources[1].id}"
    assert [item["title"] for item in payload["top_matches"]] == [
        "source-2.pdf",
        "source-4.pdf",
        "source-3.pdf",
    ]
    assert [item["rank"] for item in payload["top_matches"]] == [1, 2, 3]
    assert payload["top_matches"][0]["matched_sentence_count"] == 1
    assert payload["top_matches"][0]["matched_page_numbers"] == [2]
    assert history[0]["top_matches_url"] == f"/api/plagiarism/check/{check.id}/top-matches"

    empty_check = PlagiarismCheck(
        document_id=target.id,
        user_id=owner.id,
        overall_similarity=0.0,
        status="completed",
        progress=100,
    )
    processing_check = PlagiarismCheck(
        document_id=target.id,
        user_id=owner.id,
        overall_similarity=0.0,
        status="processing",
        progress=50,
    )
    db.add_all([empty_check, processing_check])
    db.commit()
    db.refresh(empty_check)
    db.refresh(processing_check)

    empty_payload = get_check_top_matches(empty_check.id, current_user=owner, db=db)
    history_by_id = {
        item["id"]: item for item in get_check_history(current_user=owner, db=db)
    }
    assert empty_payload["top_match_count"] == 0
    assert empty_payload["top_matches"] == []
    assert history_by_id[empty_check.id]["top_matches_url"] == (
        f"/api/plagiarism/check/{empty_check.id}/top-matches"
    )
    assert history_by_id[processing_check.id]["top_matches_url"] is None

    try:
        get_check_top_matches(processing_check.id, current_user=owner, db=db)
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        raise AssertionError("Expected an unfinished check to reject top-match access")

    try:
        get_check_top_matches(check.id, current_user=outsider, db=db)
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("Expected an unrelated student to be denied")

    try:
        get_check_top_matches(99999, current_user=owner, db=db)
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("Expected an unknown check to return 404")


def test_upload_and_check_returns_pending_check_for_database_worker(monkeypatch):
    db = _make_session()
    owner = User(identifier="uploader", password="secret", role="mahasiswa")
    db.add(owner)
    db.commit()
    db.refresh(owner)

    document = Document(
        user_id=owner.id,
        title="proposal.pdf",
        document_type="proposal",
        file_path="proposal.pdf",
    )
    db.add(document)
    db.commit()
    db.refresh(document)

    async def fake_store_uploaded_document(**_kwargs):
        return document

    monkeypatch.setattr(document_routes, "_store_uploaded_document", fake_store_uploaded_document)
    payload = asyncio.run(
        document_routes.upload_and_check_document(
            file=object(),
            document_type="proposal",
            user_id=None,
            candidate_limit=20,
            auto_index_embeddings=False,
            auto_index_repository_limit=0,
            current_user=owner,
            db=db,
        )
    )

    check = db.query(PlagiarismCheck).filter(PlagiarismCheck.id == payload["check_id"]).first()
    assert payload["status"] == "pending"
    assert payload["progress"] == 0
    assert payload["status_url"] == f"/api/plagiarism/check/{check.id}/status"
    assert payload["result_url"] == f"/api/plagiarism/check/{check.id}/matches"
    assert payload["queue_position"] == 1
    assert payload["poll_after_ms"] == 5000
    assert check.status == "pending"
    assert check.document_id == document.id
    assert check.candidate_limit == 20


def test_upload_and_check_rejects_active_student_before_storing_new_file(monkeypatch):
    db = _make_session()
    owner = User(identifier="uploader", password="secret", role="mahasiswa")
    db.add(owner)
    db.commit()
    db.refresh(owner)

    existing_document = Document(
        user_id=owner.id,
        title="existing.pdf",
        document_type="proposal",
        file_path="existing.pdf",
    )
    db.add(existing_document)
    db.flush()
    db.add(
        PlagiarismCheck(
            document_id=existing_document.id,
            user_id=owner.id,
            overall_similarity=0.0,
            status="pending",
            processing_stage="queued",
        )
    )
    db.commit()
    store_called = False

    async def fake_store_uploaded_document(**_kwargs):
        nonlocal store_called
        store_called = True
        raise AssertionError("File baru tidak boleh disimpan ketika ada check aktif")

    monkeypatch.setattr(document_routes, "_store_uploaded_document", fake_store_uploaded_document)

    try:
        asyncio.run(
            document_routes.upload_and_check_document(
                file=object(),
                document_type="proposal",
                user_id=None,
                candidate_limit=20,
                auto_index_embeddings=False,
                auto_index_repository_limit=0,
                current_user=owner,
                db=db,
            )
        )
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        raise AssertionError("Expected an active check to block another upload")

    assert store_called is False
