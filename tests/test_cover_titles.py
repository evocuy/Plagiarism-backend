import json
from types import SimpleNamespace

import pymupdf
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database.session import Base
from app.models.schemas import Document
from app.services.cover_title_service import title_from_lines
from app.services.document_structure_service import DocumentStructureService
from app.services.title_similarity_service import compare_titles
from app.workers.backfill_cover_titles import backfill


TITLE = "Analisis Sentimen Ulasan Aplikasi Perpustakaan"


def make_cover(path):
    with pymupdf.open() as pdf:
        cover = pdf.new_page()
        for y, text in [(60, "SEMINAR PROPOSAL"), (265, "Analisis Sentimen"),
                        (281, "Ulasan Aplikasi Perpustakaan"), (320, "Contoh Pribadi"),
                        (336, "2200000000"), (380, "Dosen Pembimbing"), (395, "Orang Fiktif")]:
            cover.insert_text((70, y), text, fontsize=12)
        for chapter in ("I", "II", "III"):
            page = pdf.new_page()
            page.insert_text((72, 72), f"BAB {chapter}\nMetode evaluasi untuk ulasan pengguna perpustakaan digital.")
        pdf.save(path)


def test_validation_and_import_only_return_title_from_cover(tmp_path):
    path = tmp_path / "source.pdf"
    make_cover(path)
    service = DocumentStructureService()
    for result in (service.validate_pdf_structure(path, "proposal"),
                   service.prepare_repository_pdf(path, "proposal", tmp_path / "prepared.pdf")):
        assert result["is_valid"]
        assert result["cover_title"] == TITLE
        for private in ("Contoh Pribadi", "Orang Fiktif", "2200000000"):
            assert private not in json.dumps(result)


def test_explicit_author_label_and_wrapped_author():
    lines = [(60, "SKRIPSI", 14), (240, TITLE, 14)]
    assert title_from_lines(lines + [(265, "Disusun oleh", 11), (280, "Nama Contoh", 11)]) == TITLE
    assert title_from_lines(lines + [
        (280, "Nama Satu", 11), (294, "Nama Dua", 11), (310, "NIM: 2200000000", 11),
    ]) == TITLE


@pytest.mark.parametrize("rows", [
    [], [(80, "BAB I", 14), (95, TITLE, 14), (110, "Oleh", 12)],
    [(60, "SKRIPSI", 14), (250, "Nama Contoh", 11), (270, "2200000000", 11)],
    [(60, "SKRIPSI", 14), (230, TITLE, 14), (246, "NamaContoh", 11), (261, "2200000000", 11)],
    [(60, "SKRIPSI", 14), (230, TITLE, 14), (280, "Dosen Pembimbing", 11), (300, "Nama", 11)],
    [(60, "SKRIPSI", 14), (230, TITLE, 14), (280, "Seseorang", 11)],
])
def test_ambiguous_layouts_fail_closed(rows):
    assert title_from_lines(rows) is None


def test_backfill_is_opt_in_idempotent_and_never_reads_private_or_retired_sources(tmp_path):
    path = tmp_path / "source.pdf"
    make_cover(path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for origin in ("alumni", "student", "alumni_archive"):
            db.add(Document(title="file.pdf", file_path=str(path), repository_status="published",
                            source_origin=origin))
        db.add(Document(title="gone", file_path=str(tmp_path / "gone.pdf"),
                        source_origin="alumni", repository_status="published"))
        db.commit()
        assert backfill(db) == {"selected": 2, "updated": 0, "extracted": 1, "failed": 1}
        assert not db.query(Document).filter(Document.cover_title.is_not(None)).count()
        assert backfill(db, apply=True, limit=1)["updated"] == 1
        assert backfill(db, apply=True) == {"selected": 1, "updated": 0, "failed": 1}
        doc = db.query(Document).filter_by(cover_title_status="extracted").one()
        assert doc.cover_title == TITLE and doc.title == "file.pdf"
        assert db.query(Document).filter_by(cover_title_status="pending").count() == 3
    engine.dispose()


def test_title_scores_compare_beyond_shortlist_and_distinguish_missing_titles(monkeypatch):
    monkeypatch.setenv("TITLE_SIMILARITY_THRESHOLD", "0.70")
    target = SimpleNamespace(cover_title=TITLE)
    sources = [SimpleNamespace(id=i, cover_title="Manajemen Pengiriman Barang") for i in range(1, 24)]
    sources.extend([SimpleNamespace(id=24, cover_title=TITLE.upper() + " Digital"),
                    SimpleNamespace(id=25, cover_title="ULASAN APLIKASI PERPUSTAKAAN, Analisis Sentimen"),
                    SimpleNamespace(id=26, cover_title=None)])
    result = compare_titles(target, sources)
    assert result["source_codes"] == ["AL-25", "AL-24"]
    assert result["label"] == "2 judul alumni mirip"
    assert (result["status"], result["compared_count"], result["missing_source_count"]) == ("partial", 25, 1)
    assert compare_titles(target, sources[:2])["count"] == 0
    assert compare_titles(target, sources[-1:])["count"] is None
    assert compare_titles(target, [])["status"] == "no_comparison_sources"
    assert compare_titles(sources[-1], sources)["status"] == "target_title_unavailable"
    monkeypatch.setenv("TITLE_SIMILARITY_THRESHOLD", "1")
    assert compare_titles(target, sources)["source_codes"] == ["AL-25"]
