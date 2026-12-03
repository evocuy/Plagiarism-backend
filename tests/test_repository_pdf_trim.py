import asyncio
import hashlib
from io import BytesIO
from pathlib import Path

import pymupdf
import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

from app.models.schemas import Document, User, REPOSITORY_STATUS_PUBLISHED
from app.routes import documents
from app.services.document_structure_service import DocumentStructureService
from app.services.error_service import CodedHTTPError
from test_minio_pdf_storage import db, storage  # noqa: F401
from test_repository_import import InlineStructure, context, run  # noqa: F401


def _make_source(path, kind, *, shared_boundaries=False, closing_after_figure=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    chapters = ("I", "II", "III") if kind == "proposal" else ("I", "II", "III", "IV", "V")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Sampul Dokumen")
        pdf.new_page().insert_text((72, 72), "Abstrak dan halaman pengesahan.")
        pdf.new_page().insert_text((72, 72), "DAFTAR ISI\nBAB I ........... 4\nDAFTAR PUSTAKA ........... 9")
        for index, chapter in enumerate(chapters, start=1):
            page = pdf.new_page()
            if shared_boundaries and index == 1:
                page.insert_text((72, 38), "Ujung kata pengantar pada halaman yang sama.")
            page.insert_text((72, 100), f"BAB {chapter}\n"
                             f"Materi isi bab nomor {index} membahas evaluasi layanan akademik.")
        if kind == "skripsi":
            pdf.new_page().insert_text((72, 72), "BAB VI\nMateri bab tambahan di luar pembanding.")
        if shared_boundaries:
            page.insert_text((72, 260), "DAFTAR PUSTAKA\nRujukan hanya muncul di daftar pustaka.")
            page.set_rotation(90)
        elif closing_after_figure:
            page = pdf.new_page()
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, 10, 10, bytes([200, 0, 0]) * 100, False)
            page.insert_image(pymupdf.Rect(72, 72, 172, 172), pixmap=pixmap)
            page.insert_text((72, 260), "DAFTAR PUSTAKA\nRujukan hanya muncul di daftar pustaka.")
        else:
            pdf.new_page().insert_text((72, 72), "DAFTAR PUSTAKA\nRujukan hanya muncul di daftar pustaka.")
        pdf.new_page().insert_text((72, 72), "LAMPIRAN A\nDokumentasi hanya muncul di lampiran.")
        pdf.save(path)
    return path


@pytest.mark.parametrize(("kind", "last_chapter"), [("proposal", 3), ("skripsi", 5)])
def test_repository_validation_keeps_cover_and_required_chapter_pages(tmp_path, kind, last_chapter):
    source = _make_source(tmp_path / "source.pdf", kind)
    output = tmp_path / "output.pdf"
    service = DocumentStructureService()
    result = asyncio.run(service.validate_pdf_structure_for_upload(source, kind, repository_output=output))

    assert result["is_valid"], result
    assert result["detected_chapters"] == list(range(1, last_chapter + 1))
    assert result["repository_trim"]["original_body_start"] == 4
    assert result["repository_trim"]["original_body_end"] == last_chapter + 3
    assert result["repository_trim"]["stored_pages"] == last_chapter + 1
    with pymupdf.open(output) as pdf:
        pages = [page.get_text() for page in pdf]
    assert pages[0].strip() == "Sampul Dokumen"
    assert len(pages) == last_chapter + 1
    assert all(f"Materi isi bab nomor {index}" in pages[index] for index in range(1, last_chapter + 1))
    assert all("Abstrak" not in page and "DAFTAR" not in page and "LAMPIRAN" not in page for page in pages)


def test_trim_preserves_body_on_pages_shared_with_preliminaries_and_references(tmp_path):
    source = _make_source(tmp_path / "mixed.pdf", "proposal", shared_boundaries=True)
    output = tmp_path / "output.pdf"

    result = DocumentStructureService().prepare_repository_pdf(source, "proposal", output)

    assert result["is_valid"], result
    with pymupdf.open(output) as pdf:
        assert len(pdf) == 4
        assert "Ujung kata pengantar" not in pdf[1].get_text()
        assert "Materi isi bab nomor 1" in pdf[1].get_text()
        assert pdf[-1].rotation == 90
        assert "Materi isi bab nomor 3" in pdf[-1].get_text()
        assert "DAFTAR PUSTAKA" not in pdf[-1].get_text()
        assert "Rujukan hanya" not in pdf[-1].get_text()


def test_trim_preserves_figure_before_bibliography_on_a_shared_page(tmp_path):
    source = _make_source(tmp_path / "figure.pdf", "proposal", closing_after_figure=True)
    output = tmp_path / "output.pdf"

    result = DocumentStructureService().prepare_repository_pdf(source, "proposal", output)

    assert result["is_valid"], result
    with pymupdf.open(output) as pdf:
        assert len(pdf) == 5
        assert len(pdf[-1].get_image_info()) == 1
        assert not pdf[-1].get_text().strip()


def test_batch_reimport_restores_trimmed_pdf_and_preserves_embedding_pages(context):
    source = _make_source(context.root / "proposal" / "source.pdf", "proposal")
    original = source.read_bytes()
    summary = run(context, with_embeddings=True)
    assert summary["imported"] == 1 and summary["embedding_completed"] == 1
    document = context.db.query(Document).one()
    document_id = document.id
    stored = Path(document.file_path)
    prepared = stored.read_bytes()
    assert document.content_sha256 == hashlib.sha256(prepared).hexdigest()
    assert document.extraction_metadata["repository_import"]["original_sha256"] == hashlib.sha256(original).hexdigest()
    assert document.extraction_metadata["total_pages"] == 4
    assert {chunk.page_number for chunk in document.chunks} == {2, 3, 4}
    assert all(chunk.embedding_generated_at for chunk in document.chunks)

    stored.unlink()
    summary = run(context, with_embeddings=True)
    assert summary["existing"] == 1 and summary["failed"] == 0
    assert context.db.query(Document).one().id == document_id
    assert stored.read_bytes() == prepared
    assert source.read_bytes() == original


@pytest.mark.parametrize("minio_enabled", [False, True])
def test_admin_and_student_use_their_own_pdf_versions(tmp_path, monkeypatch, db, storage, minio_enabled):
    source = _make_source(tmp_path / "source.pdf", "proposal")
    original = source.read_bytes()
    uploads = tmp_path / "uploads"
    monkeypatch.setattr(documents, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(documents, "document_structure_service", InlineStructure())
    monkeypatch.setenv("MINIO_ENABLED", str(minio_enabled))
    owner = User(identifier="student", password="unused", role="mahasiswa")
    db.add(owner)
    db.commit()

    def upload(user_id, origin):
        file = UploadFile(BytesIO(original), filename="proposal.pdf",
                          headers=Headers({"content-type": "application/pdf"}))
        return asyncio.run(documents._store_uploaded_document(
            file=file, document_type="proposal", user_id=user_id,
            source_origin=origin, repository_status=REPOSITORY_STATUS_PUBLISHED, db=db,
        ))

    alumni = upload(None, "alumni")
    student = upload(owner.id, "student")
    if minio_enabled:
        alumni_pdf = storage.client.files[storage.bucket, storage.object_key(alumni.file_path)]
        student_pdf = storage.client.files[storage.bucket, storage.object_key(student.file_path)]
    else:
        alumni_pdf = Path(alumni.file_path).read_bytes()
        student_pdf = Path(student.file_path).read_bytes()
    assert student_pdf == original
    assert alumni.content_sha256 == hashlib.sha256(alumni_pdf).hexdigest()
    with pymupdf.open(stream=alumni_pdf, filetype="pdf") as pdf:
        assert len(pdf) == 4
    with pytest.raises(CodedHTTPError) as error:
        upload(None, "alumni")
    assert error.value.error_code == "repository_duplicate"
    assert db.query(Document).count() == 2
