import asyncio
import hashlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from fastapi import HTTPException, UploadFile
from minio.error import S3Error
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers
from urllib3.exceptions import ProtocolError

from app.database.session import Base
from app.models.schemas import Document, PlagiarismCheck, SimilarityMatch, SimilarityResult, User, utc_now
from app.routes import auth, documents, plagiarism
from app.services import pdf_service, pdf_storage
from app.services.check_queue_service import CheckQueueService
from app.services.document_chunk_service import DocumentChunkService
from app.services.document_text_service import DocumentTextService
from app.services.error_service import CodedHTTPError, PDF_INTEGRITY_ERROR, coded_http_error
from app.services.repository_check_service import RepositoryCheckService, run_repository_check_in_background
from app.services.repository_import_files import discover_pdfs
from app.services.repository_import_service import RepositoryImportService
from app.services.watermark_service import WatermarkService
from app.workers.migrate_pdf_storage import cleanup_local, migrate
from test_auth_session import environment, request  # noqa: F401
from test_highlight_pdf_routes import context as highlight_context, get_pdf
from test_repository_import import InlineStructure, make_pdf


class ObjectBody(BytesIO):
    def __init__(self, body, status, headers):
        super().__init__(body)
        self.status, self.headers = status, headers
        self.released = False

    def stream(self, amount):
        return iter(lambda: self.read(amount), b"")

    def release_conn(self):
        self.released = True


class MemoryS3:
    def __init__(self):
        self.files = {}
        self.last_response = None

    def fput_object(self, bucket, key, filename, **kwargs):
        self.files[bucket, key] = Path(filename).read_bytes()

    def remove_object(self, bucket, key):
        self.files.pop((bucket, key), None)

    def stat_object(self, bucket, key):
        if (bucket, key) not in self.files:
            raise S3Error(None, "NoSuchKey", "Missing", None, None, None)
        return SimpleNamespace(size=len(self.files[bucket, key]))

    def get_object(self, bucket, key, request_headers=None):
        self.stat_object(bucket, key)
        body = self.files[bucket, key]
        status, headers = 200, {}
        if request_headers:
            start, end = map(int, request_headers["Range"].removeprefix("bytes=").split("-"))
            headers["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            body, status = body[start:end + 1], 206
        headers["Content-Length"] = str(len(body))
        self.last_response = ObjectBody(body, status, headers)
        return self.last_response


@pytest.fixture
def storage(monkeypatch):
    storage = pdf_storage.MinioPDFStorage(MemoryS3(), "test-private")
    monkeypatch.setenv("MINIO_ENABLED", "true")
    monkeypatch.setattr(pdf_storage, "get_minio_storage", lambda: storage)
    return storage


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


@pytest.mark.parametrize("second_read_valid", [True, False])
def test_verified_read_rechecks_replacement_once_without_exposing_it(
    storage, tmp_path, monkeypatch, caplog, second_read_valid,
):
    original = make_pdf(tmp_path / "source.pdf").read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    ref = storage.reference("repository/proposal/private-sample.pdf")
    # Both responses have valid PDF syntax and complete HTTP bodies. Ensure a
    # shorter second response cannot inherit trailing bytes from the first.
    wrong = original + b"\n% unexpected replacement"
    reads, pauses = [], []

    def get_object(bucket, key, request_headers=None):
        assert (bucket, key) == (storage.bucket, storage.object_key(ref))
        assert not request_headers
        payload = original if reads and second_read_valid else wrong
        response = ObjectBody(payload, 200, {"Content-Length": str(len(payload))})
        reads.append(response)
        return response

    monkeypatch.setattr(storage.client, "get_object", get_object)
    monkeypatch.setattr(pdf_storage, "sleep", pauses.append)
    if second_read_valid:
        with storage.materialize(ref, expected_sha256=digest) as path:
            assert path.read_bytes() == original
        assert not path.exists()
    else:
        with pytest.raises(pdf_storage.PDFIntegrityError):
            with storage.materialize(ref, expected_sha256=digest):
                pytest.fail("An unverified response reached the PDF parser")
    assert len(reads) == 2
    assert len(pauses) == 1
    assert all(response.closed and response.released for response in reads)
    assert "verify_download" in caplog.text
    assert "private-sample" not in caplog.text and digest not in caplog.text


def test_stale_alumni_chunks_and_scoring_use_one_verified_download(storage, db, tmp_path, monkeypatch):
    original = make_pdf(tmp_path / "source.pdf").read_bytes()
    ref = storage.reference("repository/proposal/private.pdf")
    doc = Document(title="source", document_type="proposal", file_path=ref, source_origin="alumni",
                   repository_status="published", content_sha256=hashlib.sha256(original).hexdigest(),
                   extraction_metadata={"text_extraction_version": 4, "chunk_extraction_version": 4,
                                        "repository_import": {"trim": True}})
    db.add(doc)
    db.commit()
    calls = []

    def read_once(*args, **kwargs):
        calls.append(1)
        assert len(calls) == 1
        return ObjectBody(original, 200, {"Content-Length": str(len(original))})

    monkeypatch.setattr(storage.client, "get_object", read_once)
    chunks = DocumentChunkService().get_or_build_sentence_chunks(doc, db)
    db.expire_all()
    result = DocumentTextService().get_or_extract_text(doc, db)
    assert chunks and result["cleaned_text"] and chunks[0]["sentence"] in result["full_text"]
    assert result["text_extraction_version"] == result["chunk_extraction_version"] == pdf_service.PDF_EXTRACTION_VERSION
    assert result["repository_import"] == {"trim": True}
    assert len(calls) == 1


@pytest.mark.parametrize("second_reset", [False, True])
def test_interrupted_source_keeps_old_cache_and_stops_scoring(storage, db, monkeypatch, caplog, second_reset):
    ref = storage.reference("repository/proposal/private.pdf")
    doc = Document(title="source", document_type="proposal", file_path=ref, source_origin="alumni",
                   repository_status="published", content_sha256="a" * 64, extracted_text="old text",
                   extraction_metadata={"text_extraction_version": 4, "chunk_extraction_version": 4})
    db.add(doc)
    db.commit()

    def interrupted(_amount):
        yield b"partial"
        raise ProtocolError("private transport error", ConnectionResetError())

    first = ObjectBody(b"", 200, {"Content-Length": "1234567", "x-amz-request-id": "0123456789abcdef"})
    second = ObjectBody(b"untrusted response", 200, {"x-amz-request-id": "private value"})
    first.stream = interrupted
    if second_reset:
        second.stream = interrupted
    responses = iter([first, second])
    monkeypatch.setattr(storage.client, "get_object", lambda *a, **kw: next(responses))
    monkeypatch.setattr(pdf_storage, "sleep", lambda delay: None)
    expected = pdf_storage.PDFStorageError if second_reset else pdf_storage.PDFInterruptedDownload
    with pytest.raises(expected) as err:
        RepositoryCheckService().repository_candidate_service._build_reference_corpus([doc], db)
    assert type(err.value) is expected
    assert first.released and second.released
    assert "s3_request_id=0123456789abcdef" in caplog.text
    assert "pdf_read_failed" in caplog.text and "s3_request_id=-" in caplog.text
    assert "private" not in caplog.text and "untrusted" not in caplog.text
    db.expire_all()
    assert doc.extracted_text == "old text" and not doc.chunks
    assert doc.extraction_metadata["chunk_extraction_version"] == 4


def test_substitute_pdf_with_http_200_cannot_replace_index_or_generate_reports(storage, db, tmp_path):
    reference = storage.reference("repository/proposal/original.pdf")
    key = (storage.bucket, storage.object_key(reference))
    original = make_pdf(tmp_path / "proposal" / "original.pdf").read_bytes()
    storage.client.files[key] = original
    document = Document(
        title="test", document_type="proposal", file_path=reference,
        content_sha256=hashlib.sha256(original).hexdigest(),
    )
    db.add(document)
    db.commit()
    texts, chunks = DocumentTextService(), DocumentChunkService()
    initial = texts.get_or_extract_text(document, db)
    original_chunks = chunks.get_or_build_sentence_chunks(document, db)
    assert original_chunks
    with pymupdf.open() as substitute:
        substitute.new_page().insert_text((60, 80), "This is a replacement message instead of the stored document.")
        storage.client.files[key] = substitute.tobytes()
    for operation in (texts.get_or_extract_text, chunks.get_or_build_sentence_chunks):
        with pytest.raises(pdf_storage.PDFStorageError) as err:
            operation(document, db, refresh_cache=True)
        assert err.value.operation == "verify_download"
        assert storage.client.last_response.status == 200 and storage.client.last_response.released
        db.expire_all()
        assert document.extracted_text == initial["full_text"]
        assert chunks.get_or_build_sentence_chunks(document, db) == original_chunks
    document.extraction_metadata = {**document.extraction_metadata, "chunk_extraction_version": 4}
    db.commit()
    with pytest.raises(pdf_storage.PDFIntegrityError):
        RepositoryCheckService().repository_candidate_service._build_reference_corpus([document], db)
    check = PlagiarismCheck(document_id=document.id, overall_similarity=.5, status="completed")
    db.add(check)
    db.commit()
    with pytest.raises(pdf_storage.PDFStorageError, match="tidak sesuai"):
        RepositoryCheckService()._generate_highlighted_pdf(
            check_record=check, target_doc=document, plagiarized_sentences=[], db=db,
        )
    with pytest.raises(HTTPException) as err:
        WatermarkService(upload_dir=tmp_path).get_pdf(reference, expected_sha256=document.content_sha256)
    assert err.value.status_code == 503
    assert not check.highlighted_file_path
    assert list(storage.client.files) == [key]
    storage.client.files[key] = original
    assert texts.get_or_extract_text(document, db, refresh_cache=True)["full_text"] == initial["full_text"]


@pytest.mark.parametrize("bad_reads", [1, 2])
def test_worker_retries_verified_input_or_keeps_the_failure_id(
    storage, db, tmp_path, monkeypatch, caplog, bad_reads,
):
    original = make_pdf(tmp_path / "source.pdf").read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    student = User(identifier="student", password="unused", role="mahasiswa")
    db.add(student)
    db.flush()
    target = Document(title="upload", document_type="proposal", user_id=student.id,
                      file_path=storage.reference("student-uploads/private.pdf"), content_sha256=digest)
    source = Document(title="reference", document_type="proposal", source_origin="alumni",
                      repository_status="published", file_path=storage.reference("repository/private.pdf"),
                      content_sha256=digest)
    db.add_all([target, source])
    db.flush()
    check = PlagiarismCheck(document_id=target.id, user_id=student.id, overall_similarity=0, status="processing")
    db.add(check)
    db.commit()
    for doc in (target, source):
        storage.client.files[storage.bucket, storage.object_key(doc.file_path)] = original
    reads = []
    get_object = storage.client.get_object

    def get(*args, **kwargs):
        if len(reads) < bad_reads:
            reads.append(args[:2])
            return ObjectBody(b"private response", 200, {"Content-Length": "16"})
        return get_object(*args, **kwargs)

    monkeypatch.setattr(storage.client, "get_object", get)
    monkeypatch.setattr(pdf_storage, "sleep", lambda _seconds: None)
    run_repository_check_in_background(
        document_id=target.id, check_id=check.id, requester_user_id=student.id,
        session_factory=sessionmaker(bind=db.get_bind()), auto_index_embeddings=False,
    )
    db.expire_all()
    result = plagiarism.get_check_processing_status(check.id, current_user=student, db=db)
    assert len(reads) == bad_reads
    assert db.query(PlagiarismCheck).count() == 1
    assert "private response" not in caplog.text and "private.pdf" not in caplog.text
    if bad_reads == 1:
        assert result["status"] == "completed" and check.overall_similarity > .99
        assert check.highlighted_file_path and not check.error_message
    else:
        assert result["status"] == "failed" and result["message"] == PDF_INTEGRITY_ERROR
        assert result["error"] == check.error_message
        failure_id = result["error"].split("(ID error: ")[1].rstrip(")")
        assert len(failure_id) == 32
        assert f"operation=repository_check_failed error_id={failure_id} exception_type=PDFIntegrityError" in caplog.text
        assert "background_check_failed" not in caplog.text
        assert not check.highlighted_file_path and not target.extracted_text and not target.chunks


@pytest.mark.parametrize("highlight_upload", ["ok", "reset", "object_missing"])
def test_upload_import_check_and_watermark_storage(tmp_path, monkeypatch, storage, db, highlight_upload):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    source = make_pdf(tmp_path / "inbox" / "proposal" / "alumni.pdf")
    admin = User(identifier="cihuy", password="unused", role="admin")
    student = User(identifier="student", password="unused", role="mahasiswa")
    db.add_all([admin, student])
    db.commit()
    structure = InlineStructure()
    monkeypatch.setattr(documents, "document_structure_service", structure)
    monkeypatch.setattr(documents, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(pdf_service, "UPLOAD_DIR", uploads)
    fput_object = storage.client.fput_object

    def put(bucket, key, filename, **kwargs):
        if key.startswith("plagiarism/highlights/"):
            if highlight_upload == "reset":
                raise ProtocolError("synthetic transport failure", ConnectionResetError())
            if highlight_upload == "object_missing":
                return None
        return fput_object(bucket, key, filename, **kwargs)

    monkeypatch.setattr(storage.client, "fput_object", put)

    importer = RepositoryImportService(db, uploads, min_free_bytes=0, structure_service=structure)
    inputs = discover_pdfs(tmp_path / "inbox")
    assert importer.run(inputs)["imported"] == 1
    assert importer.run(inputs)["existing"] == 1
    alumni = db.query(Document).filter_by(source_origin="alumni").one()
    student = db.query(User).filter_by(identifier="student").one()
    assert "/repository/proposal/" in alumni.file_path
    upload = UploadFile(BytesIO(source.read_bytes()), filename="student.pdf",
                        headers=Headers({"content-type": "application/pdf"}))
    accepted = asyncio.run(documents.upload_and_check_document(
        file=upload, document_type="proposal", user_id=None, candidate_limit=20,
        auto_index_embeddings=False, auto_index_repository_limit=0, current_user=student, db=db,
    ))
    target = db.get(Document, accepted["document_id"])
    assert "/student-uploads/" in target.file_path
    result = RepositoryCheckService().run_repository_check(
        document_id=target.id, requester_user_id=student.id, existing_check_id=accepted["check_id"],
        db=db, auto_index_embeddings=False,
    )
    check = db.get(PlagiarismCheck, accepted["check_id"])
    assert check.status == "completed" and check.overall_similarity > 0.99
    assert result["highlighted_pdf_available"] is True
    history = plagiarism.get_check_history(current_user=student, db=db)
    assert history[0]["highlighted_pdf_available"] is True
    assert history[0]["highlighted_pdf_url"] == f"/api/plagiarism/check/{check.id}/download-highlighted"
    if highlight_upload == "ok":
        assert "/highlights/" in check.highlighted_file_path
        assert list(uploads.rglob("*.pdf")) == []
    else:
        highlight = Path(check.highlighted_file_path)
        assert highlight.parent == uploads / "highlighted"
        assert list(uploads.rglob("*.pdf")) == [highlight]
        assert list(highlight.parent.iterdir()) == [highlight]
        with pymupdf.open(highlight) as pdf:
            assert any(page.first_annot for page in pdf)
        response = plagiarism.download_highlighted_pdf(check.id, current_user=student, db=db)
        assert response.path == str(highlight)
    watermark = WatermarkService(uploads)
    watermarked_ref = watermark.get_pdf(alumni.file_path)
    assert "/watermark-cache/" in watermarked_ref
    assert watermark.get_pdf(alumni.file_path) == watermarked_ref
    with storage.materialize(watermarked_ref) as path, pymupdf.open(path) as marked:
        assert len(marked[0].get_images()) == 1


def test_repair_preserves_matches_and_restores_download(highlight_context, tmp_path, storage):
    context = highlight_context
    body = "Sistem informasi akademik mengelola catatan mahasiswa."
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 180), body)
        source = tmp_path / "unmarked.pdf"
        pdf.save(source)
    context.document.file_path = str(source)
    context.check.highlighted_file_path = None
    context.check.completed_at = utc_now()
    completed_at = context.check.completed_at
    result = SimilarityResult(check_id=context.check.id, source_document_id=context.document.id, similarity_score=0.2)
    context.db.add(result)
    context.db.flush()
    context.db.add(SimilarityMatch(result_id=result.id, source_text=body, submitted_text=body,
                                  similarity_score=1.0, page_number=1,
                                  page_start_position=0, page_end_position=len(body)))
    context.db.commit()

    service = RepositoryCheckService()
    assert get_pdf(context, "highlighted-pdf", user=context.owner)[0] == 404
    assert service.repair_highlighted_pdf(context.check.id, context.db) == "repaired"
    check = context.check
    assert check.status == "completed" and check.overall_similarity == 0.2
    assert check.completed_at == completed_at
    assert len(check.similarity_results[0].matches) == 1
    assert plagiarism.get_check_history(current_user=context.owner, db=context.db)[0]["highlighted_pdf_available"]
    status, _, data = get_pdf(context, "highlighted-pdf", user=context.owner)
    assert status == 200
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        assert pdf[0].first_annot is not None
    assert get_pdf(context, "highlighted-pdf", user=context.outsider)[0] == 403
    assert service.repair_highlighted_pdf(check.id, context.db) == "already_available"
    # Mimic an older, still available report. The normal repair path skips
    # existing objects. Refreshing only the PDF must leave the assessment intact.
    key = storage.bucket, storage.object_key(check.highlighted_file_path)
    storage.client.files[key] = source.read_bytes()
    assert service.repair_highlighted_pdf(check.id, context.db) == "already_available"
    assert storage.client.files[key] == source.read_bytes()
    assert service.repair_highlighted_pdf(check.id, context.db, refresh_existing=True) == "repaired"
    assert check.completed_at == completed_at and check.overall_similarity == 0.2
    assert len(check.similarity_results[0].matches) == 1
    with pymupdf.open(stream=storage.client.files[key], filetype="pdf") as pdf:
        assert pdf[0].first_widget is not None

    # A stale text range must never replace a working report with a blank one.
    before = storage.client.files[key]
    check.similarity_results[0].matches[0].page_number = 300
    context.db.flush()
    with pytest.raises(ValueError, match="tidak ada sorotan interaktif"):
        service.repair_highlighted_pdf(check.id, context.db, refresh_existing=True)
    assert storage.client.files[key] == before


@pytest.mark.parametrize(("storage_failure", "queue_fails"), [
    ("reset", False),
    ("object_missing", False),
    ("reset", True),
])
def test_student_upload_falls_back_and_keeps_queue_consistent(
    tmp_path, monkeypatch, storage, db, storage_failure, queue_fails,
):
    uploads = tmp_path / "uploads"
    source = make_pdf(tmp_path / "student.pdf")
    pdf_bytes = source.read_bytes()
    student = User(identifier="student", password="unused", role="mahasiswa")
    db.add(student)
    db.commit()
    monkeypatch.setattr(documents, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(documents, "document_structure_service", InlineStructure())
    upload = UploadFile(BytesIO(pdf_bytes), filename="student.pdf",
                        headers=Headers({"content-type": "application/pdf"}))
    real_put = storage.client.fput_object

    def failed_student_put(bucket, key, filename, **kwargs):
        if key.startswith("plagiarism/student-uploads/"):
            if storage_failure == "object_missing":
                return None
            storage.client.files[bucket, key] = b"incomplete object"
            raise ProtocolError("synthetic write failure", ConnectionResetError())
        return real_put(bucket, key, filename, **kwargs)

    monkeypatch.setattr(storage.client, "fput_object", failed_student_put)

    def upload_and_check():
        return asyncio.run(documents.upload_and_check_document(
            file=upload, document_type="proposal", user_id=None, candidate_limit=20,
            auto_index_embeddings=False, auto_index_repository_limit=0, current_user=student, db=db,
        ))

    if queue_fails:
        def reject_enqueue(*_args, **_kwargs):
            raise HTTPException(status_code=409, detail="synthetic queue rejection")

        monkeypatch.setattr(CheckQueueService, "enqueue", reject_enqueue)
        with pytest.raises(HTTPException) as error:
            upload_and_check()
        assert error.value.status_code == 409
        assert db.query(Document).count() == db.query(PlagiarismCheck).count() == 0
        assert list(uploads.rglob("*.pdf")) == []
        assert storage.client.files == {}
        return

    accepted = upload_and_check()
    target = db.get(Document, accepted["document_id"])
    check = db.get(PlagiarismCheck, accepted["check_id"])
    assert check.status == "pending" and check.document_id == target.id
    assert target.source_origin == "student" and target.repository_status == "draft"
    assert target.user_id == student.id == check.user_id
    local_pdf = Path(target.file_path)
    assert local_pdf.parent == uploads / "student-uploads"
    assert local_pdf.read_bytes() == pdf_bytes
    assert target.content_sha256 == pdf_storage.file_identity(local_pdf)[1]
    assert storage.client.files == {}

    RepositoryCheckService().run_repository_check(
        document_id=target.id, requester_user_id=student.id, existing_check_id=check.id,
        db=db, auto_index_embeddings=False,
    )
    assert check.status == "completed" and pdf_storage.pdf_available(check.highlighted_file_path)


def test_remote_highlight_keeps_owner_checks_and_range(highlight_context, storage):
    context = highlight_context
    reference = storage.reference("highlights/synthetic.pdf")
    storage.upload(reference, context.artifact)
    context.check.highlighted_file_path = reference
    context.db.commit()

    assert get_pdf(context, "highlighted-pdf", user=context.outsider)[0] == 403
    code, headers, body = get_pdf(context, "highlighted-pdf", user=context.owner,
                                  headers={"Range": "bytes=0-255"})
    assert code == 206 and headers["content-range"].startswith("bytes 0-255/")
    assert body == context.artifact.read_bytes()[:256]
    assert storage.client.last_response.closed and storage.client.last_response.released
    storage.delete(reference)
    assert get_pdf(context, "highlighted-pdf", user=context.owner)[0] == 404


@pytest.mark.parametrize("write_fails", [True, False])
def test_watermark_remains_available_after_cache_put_failure(tmp_path, monkeypatch, storage, write_fails):
    source = make_pdf(tmp_path / "source.pdf")
    reference = storage.reference("repository/proposal/test.pdf")
    storage.upload(reference, source)

    def failed_cache_write(*_args, **_kwargs):
        if write_fails:
            raise ProtocolError("synthetic reset", ConnectionResetError())
        # Simulate an early HTTP 200 where the object was never written.

    monkeypatch.setattr(storage.client, "fput_object", failed_cache_write)
    service = WatermarkService(tmp_path)
    local_path = service.get_pdf(reference)
    assert local_path.parent == tmp_path / "watermarked"
    with pymupdf.open(local_path) as pdf:
        assert all(len(page.get_images()) == 1 for page in pdf)
    monkeypatch.setattr("app.services.watermark_service.subprocess.run", lambda *_a, **_k: pytest.fail("cache must be reused"))
    assert service.get_pdf(reference) == local_path


@pytest.mark.parametrize("has_checksum", [True, False])
def test_repo_upload_rejects_identical_active_pdf_before_put(tmp_path, monkeypatch, storage, db, has_checksum):
    pdf_bytes = make_pdf(tmp_path / "source.pdf").read_bytes()
    monkeypatch.setattr(documents, "document_structure_service", InlineStructure())

    def upload():
        file = UploadFile(BytesIO(pdf_bytes), filename="synthetic.pdf",
                          headers=Headers({"content-type": "application/pdf"}))
        return asyncio.run(documents._store_uploaded_document(
            file=file, document_type="proposal", user_id=None, repository_status="published",
            source_origin="alumni", db=db,
        ))

    first = upload()
    if not has_checksum:
        first.content_sha256 = None
        db.commit()
    with pytest.raises(CodedHTTPError) as error:
        upload()
    assert error.value.status_code == 409 and error.value.error_code == "repository_duplicate"
    assert db.query(Document).count() == 1 and len(storage.client.files) == 1


def test_other_student_gets_structured_forbidden_detail_response(highlight_context):
    context = highlight_context
    context.app.add_exception_handler(CodedHTTPError, coded_http_error)
    url = f"/api/plagiarism/check/{context.check.id}/matches"
    code, _, response = request(context.app, "GET", url, cookie=auth.create_access_token(context.outsider))
    assert code == 403 and response["error_code"] == "check_forbidden"
    assert response["detail"] == "Anda tidak memiliki izin untuk melihat hasil ini."
    code, _, absent = request(context.app, "GET", "/api/plagiarism/check/9999/matches",
                              cookie=auth.create_access_token(context.owner))
    assert code == 404 and absent["error_code"] == "check_not_found"


def test_pdf_validation_response_identifies_wrong_type_and_missing_chapters(environment, tmp_path, monkeypatch):
    app, db = environment
    app.include_router(documents.router, prefix="/api/documents")
    app.add_exception_handler(CodedHTTPError, coded_http_error)
    monkeypatch.setenv("STUDENT_AUTH_PROVIDER", "local")
    monkeypatch.setenv("MINIO_ENABLED", "false")
    monkeypatch.setattr(documents, "UPLOAD_DIR", tmp_path)
    student = db.query(User).filter_by(identifier="student").one()
    pdf_bytes = make_pdf(tmp_path / "proposal.pdf").read_bytes()
    multipart = (
        b"--test-pdf\r\nContent-Disposition: form-data; name=\"document_type\"\r\n\r\nskripsi\r\n"
        b"--test-pdf\r\nContent-Disposition: form-data; name=\"file\"; filename=\"proposal.pdf\"\r\n"
        b"Content-Type: application/pdf\r\n\r\n" + pdf_bytes + b"\r\n--test-pdf--\r\n"
    )
    code, _, body = request(
        app, "POST", "/api/documents/upload-and-check", cookie=auth.create_access_token(student),
        headers={"content-type": "multipart/form-data; boundary=test-pdf"}, raw_body=multipart,
    )
    assert code == 422 and body["error_code"] == "INVALID_CHAPTER_STRUCTURE"
    assert isinstance(body["detail"], str)
    assert body["chapter_validation"]["document_type"] == "skripsi"
    assert body["chapter_validation"]["detected_chapters"] == [1, 2, 3]
    assert body["chapter_validation"]["missing_chapters"] == [4, 5]
    assert list(tmp_path.iterdir()) == [tmp_path / "proposal.pdf"]


@pytest.mark.parametrize(("first_outcome", "expected_puts"), [
    ("reset_before_store", 2), ("acknowledged_without_object", 2), ("response_lost_after_store", 1),
])
def test_verified_upload_recovers_from_an_uncertain_put(tmp_path, storage, monkeypatch, first_outcome, expected_puts):
    path = make_pdf(tmp_path / "source.pdf")
    reference = storage.reference("highlights/synthetic.pdf")
    real_put = storage.client.fput_object
    attempts = []

    def put(bucket, key, filename, **kwargs):
        attempts.append(key)
        if len(attempts) == 1:
            if first_outcome == "acknowledged_without_object":
                return
            if first_outcome == "response_lost_after_store":
                real_put(bucket, key, filename, **kwargs)
            raise ProtocolError("synthetic reset", ConnectionResetError())
        real_put(bucket, key, filename, **kwargs)

    monkeypatch.setattr(storage.client, "fput_object", put)
    size, digest = pdf_storage.file_identity(path)
    storage.upload_verified(reference, path, size=size, sha256=digest)
    assert attempts == [storage.object_key(reference)] * expected_puts
    assert storage.verify(reference, size, digest)


def test_storage_error_keeps_safe_diagnostics_for_operators(tmp_path, storage, monkeypatch):
    attempts = []

    def deny(*args, **kwargs):
        attempts.append(1)
        raise S3Error(SimpleNamespace(status=403), "AccessDenied", "synthetic internal detail",
                      "/private-object", "synthetic-request-id", None)

    monkeypatch.setattr(storage.client, "fput_object", deny)
    path = make_pdf(tmp_path / "source.pdf")
    size, digest = pdf_storage.file_identity(path)
    with pytest.raises(pdf_storage.PDFStorageError) as error:
        storage.upload_verified(storage.reference("repository/proposal/example.pdf"), path, size=size, sha256=digest)
    assert len(attempts) == 1
    assert error.value.diagnostic() == {
        "storage_operation": "put_object",
        "storage_error_type": "S3Error",
        "s3_code": "AccessDenied",
        "http_status": 403,
    }
    assert "synthetic internal detail" not in str(error.value)


@pytest.mark.parametrize(("first_http_status", "first_exit_code", "expected_puts"), [
    ("000", 28, 2), ("000", 56, 2), ("403", 0, 1),
])
def test_curl_upload_keeps_signed_url_private_and_retries_transport_error(
    tmp_path, storage, monkeypatch, first_http_status, first_exit_code, expected_puts,
):
    path = make_pdf(tmp_path / "source.pdf")
    reference = storage.reference("highlights/synthetic.pdf")
    key = storage.object_key(reference)
    signed_url = f"https://minio.invalid/{storage.bucket}/{key}?X-Amz-Signature=synthetic"
    monkeypatch.setattr(storage, "curl_executable", "synthetic-curl")
    monkeypatch.setattr(storage.client, "presigned_put_object", lambda *_args, **_kwargs: signed_url, raising=False)
    attempts = []

    def curl(args, **kwargs):
        assert args[0:2] == ["synthetic-curl", "--disable"]
        assert args[-2:] == ["--config", "-"]
        assert all("X-Amz-Signature" not in arg for arg in args)
        assert kwargs["input"] == f'url = "{signed_url}"\n'
        assert kwargs["stderr"] == pdf_storage.subprocess.DEVNULL
        assert Path(args[args.index("--upload-file") + 1]) == path.resolve()
        attempts.append(key)
        if len(attempts) == 1:
            return SimpleNamespace(returncode=first_exit_code, stdout=first_http_status)
        storage.client.files[storage.bucket, key] = path.read_bytes()
        return SimpleNamespace(returncode=0, stdout="200")

    monkeypatch.setattr(pdf_storage.subprocess, "run", curl)
    size, digest = pdf_storage.file_identity(path)
    if first_http_status == "403":
        with pytest.raises(pdf_storage.PDFStorageError) as error:
            storage.upload_verified(reference, path, size=size, sha256=digest)
        assert error.value.diagnostic()["http_status"] == 403
        assert "X-Amz-Signature" not in str(error.value)
    else:
        storage.upload_verified(reference, path, size=size, sha256=digest)
        assert storage.verify(reference, size, digest)
    assert attempts == [key] * expected_puts


def test_lost_put_response_with_truncated_verification_retries_only_the_read(tmp_path, storage, monkeypatch):
    path = make_pdf(tmp_path / "source.pdf")
    reference = storage.reference("highlights/synthetic.pdf")
    bucket_key = (storage.bucket, storage.object_key(reference))
    payload = path.read_bytes()
    requests = []
    partial = ObjectBody(payload[:16], 200, {"Content-Length": str(len(payload))})
    get_object = storage.client.get_object

    def curl(*_args, **_kwargs):
        requests.append("put")
        storage.client.files[bucket_key] = payload
        return SimpleNamespace(returncode=56, stdout="000")

    def download(*args, **kwargs):
        requests.append("get")
        return partial if requests.count("get") == 1 else get_object(*args, **kwargs)

    monkeypatch.setattr(storage, "curl_executable", "synthetic-curl")
    monkeypatch.setattr(storage.client, "presigned_put_object", lambda *_a, **_k: "https://minio.invalid/", raising=False)
    monkeypatch.setattr(pdf_storage.subprocess, "run", curl)
    monkeypatch.setattr(storage.client, "get_object", download)
    size, digest = pdf_storage.file_identity(path)
    storage.upload_verified(reference, path, size=size, sha256=digest)
    assert requests == ["put", "get", "get"]
    assert partial.closed and partial.released


def test_materialize_restarts_from_zero_after_connection_reset(tmp_path, storage, monkeypatch):
    path = make_pdf(tmp_path / "source.pdf")
    reference = storage.reference("repository/proposal/synthetic.pdf")
    storage.upload(reference, path)
    partial = ObjectBody(b"", 200, {"Content-Length": str(path.stat().st_size)})
    get_object = storage.client.get_object

    def interrupted_body(_amount):
        yield b"incomplete data"
        raise ProtocolError("synthetic reset", ConnectionResetError())

    monkeypatch.setattr(partial, "stream", interrupted_body)
    responses = []

    def download(*args, **kwargs):
        response = get_object(*args, **kwargs) if responses else partial
        responses.append(response)
        return response

    monkeypatch.setattr(storage.client, "get_object", download)
    with storage.materialize(reference) as local:
        assert local.read_bytes() == path.read_bytes()
    assert len(responses) == 2
    assert all(response.closed and response.released for response in responses)


def test_curl_upload_keeps_sdk_for_files_requiring_multipart(tmp_path, storage, monkeypatch):
    path = make_pdf(tmp_path / "source.pdf")
    size, digest = pdf_storage.file_identity(path)
    monkeypatch.setattr(storage, "curl_executable", "synthetic-curl")
    monkeypatch.setattr(pdf_storage, "MAX_SINGLE_PUT_BYTES", size - 1)
    reference = storage.reference("repository/skripsi/synthetic.pdf")
    storage.upload_verified(reference, path, size=size, sha256=digest)
    assert storage.verify(reference, size, digest)


def test_migration_verifies_references_before_cleaning_local_files(tmp_path, storage, db):
    source = make_pdf(tmp_path / "repository" / "proposal" / "source.pdf")
    highlight = make_pdf(tmp_path / "highlighted" / "result.pdf")
    watermark = make_pdf(tmp_path / "watermarked" / (64 * "a" + ".pdf"))
    document = Document(title="source.pdf", document_type="proposal", file_path=str(source),
                        source_origin="alumni", repository_status="published")
    db.add(document)
    db.flush()
    check = PlagiarismCheck(document_id=document.id, status="completed", overall_similarity=0.55,
                            highlighted_file_path=str(highlight))
    db.add(check)
    db.commit()
    assert migrate(db, tmp_path)["ready_to_copy"] == 3
    assert storage.client.files == {}

    with (tmp_path / "report.jsonl").open("w+", encoding="utf-8") as report:
        assert migrate(db, tmp_path, storage=storage, report=report)["copied"] == 3
        assert all(path.is_file() for path in (source, highlight, watermark))
        assert "/repository/proposal/" in document.file_path
        assert check.overall_similarity == 0.55 and "/highlights/" in check.highlighted_file_path
        key = (storage.bucket, storage.object_key(check.highlighted_file_path))
        storage.client.files[key] = b"damaged"
        report.seek(0)
        counts = cleanup_local(db, tmp_path, storage, report)
        assert counts["removed"] == 2 and counts["verification_failed"] == 1
        assert highlight.is_file()
        storage.upload(check.highlighted_file_path, highlight)
        report.seek(0)
        counts = cleanup_local(db, tmp_path, storage, report)
        assert counts["removed"] == 1 and counts["already_removed"] == 2
        assert not highlight.exists()
