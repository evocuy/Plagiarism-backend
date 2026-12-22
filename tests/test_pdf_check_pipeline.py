"""Exercise real PDF extraction, persisted caches, matching and annotations."""
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database.session import Base
from app.models.schemas import Document, DocumentChunk, SimilarityMatch, PlagiarismCheck, User, utc_now
from app.routes.plagiarism import get_check_matches, get_check_top_matches
from app.services import pdf_service
from app.services.pdf_service import PDF_EXTRACTION_VERSION
from app.services.repository_check_service import RepositoryCheckService


def _pdf(path, text):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), text, fontsize=11)
        pdf.save(path)


def test_appendix_header_does_not_truncate_a_later_required_chapter():
    pages = [
        "Sampul", "BAB I", "LAMPIRAN A", "BAB II", "BAB III", "BAB IV", "BAB V",
        "Lampiran A memuat rincian percobaan.", "87\nLAMPIRAN A", "Data pendukung.",
    ]
    assert pdf_service.PDFService().detect_content_pages(pages, "skripsi", page_texts=pages) == (1, 7)


@pytest.mark.parametrize("kind,expected_chapters", [("skripsi", 5), ("proposal", 3)])
def test_copy_reaches_final_chapter_and_keeps_numeric_body_line(tmp_path, monkeypatch, kind, expected_chapters):
    monkeypatch.setattr(pdf_service, "UPLOAD_DIR", tmp_path)
    path = tmp_path / "sample.pdf"
    numeric = "187.100 jiwa dengan laju pertumbuhan penduduk sebesar 1,71% per"
    paragraphs = [
        "Lampiran A memuat informasi tambahan tentang pengumpulan data penduduk.",
        "Pengolahan data memerlukan metode pemilihan sampel yang konsisten.",
        numeric + "\ntahun tercatat dalam laporan.",
        "Analisis dilakukan memakai perangkat pengolahan data statistik terbaru.",
        "Pengujian menunjukkan bahwa sistem mampu memenuhi kebutuhan pengguna.",
    ][:expected_chapters]
    paragraphs.append("Lampiran ini berisi uraian pendukung kegiatan riset tersebut.")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 70), "Sampul")
        for chapter, paragraph in enumerate(paragraphs[:expected_chapters], 1):
            pdf.new_page().insert_text((60, 70), f"BAB {chapter}\n{paragraph}", fontsize=10)
        pdf.new_page().insert_text((60, 70), paragraphs[-1], fontsize=10)
        pdf.new_page().insert_text((60, 70), "123\nDAFTAR\nPUSTAKA\nDaftar ini tidak boleh tersorot.")
        pdf.save(path)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(identifier="owner", password="unused", role="mahasiswa")
        db.add(owner)
        db.flush()
        target = Document(title="sample", document_type=kind, file_path=str(path), user_id=owner.id)
        source = Document(title="copy", document_type=kind, file_path=str(path), source_origin="alumni",
                          repository_status="published", extraction_metadata={
                              "text_extraction_version": 4, "chunk_extraction_version": 4,
                          }, extracted_text=paragraphs[0], cleaned_text="lama", text_extracted_at=utc_now())
        db.add_all([target, source])
        db.commit()
        run = RepositoryCheckService().run_repository_check(document_id=target.id, db=db, auto_index_embeddings=False)
        check = db.get(PlagiarismCheck, run["check_id"])
        detail = get_check_matches(check.id, current_user=owner, db=db)
        assert check.overall_similarity > .99
        assert detail["title_similarity"]["message"] == "Perbandingan judul belum tersedia untuk pemeriksaan ini."
        assert detail["title_similarity"]["count"] is None
        assert source.extraction_metadata["checked_pages_range"]["end_page"] == expected_chapters + 2
        matches = detail["results"][0]["matches"]
        assert {m["source_chapter"] for m in matches} == {f"bab_{i+1}" for i in range(expected_chapters)}
        assert {m["source_page_number"] for m in matches} == set(range(2, expected_chapters + 3))
        assert any(m["submitted_text"].startswith(numeric) for m in matches)
        total = sum(len(paragraph.split()) for paragraph in paragraphs)
        assert detail["submission_summary"] == run["submission_summary"] == {
            "word_count": total, "sentence_count": len(paragraphs), "extraction_version": PDF_EXTRACTION_VERSION,
        }
        summary = detail["highlight_summary"]
        assert summary["highlighted_word_count_basis"] == "rendered_pdf_words"
        assert summary["highlighted_word_count"] == run["highlight_summary"]["highlighted_word_count"] == total
        with pymupdf.open(check.highlighted_file_path) as pdf:
            # Count centers independently of the saved offsets and summary.
            seen = set()
            for page in pdf:
                annotations = [a for a in (page.annots() or []) if a.type[1] == "Highlight"]
                for index, (x0, y0, x1, y1, *_) in enumerate(page.get_text("words")):
                    center = pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2)
                    if any(a.rect.contains(center) for a in annotations):
                        seen.add((page.number, index))
            assert len(seen) == total
    engine.dispose()


def test_pdf_word_count_unions_overlaps_and_ignores_failed_annotations(tmp_path, monkeypatch):
    service = pdf_service.PDFService()
    path = tmp_path / "overlap.pdf"
    body = "Analisis 187.100 sampel dengan toleransi 1,71% per tahun."
    with pymupdf.open() as pdf:
        for _ in range(3):
            pdf.new_page().insert_text((60, 70), body, fontsize=11)
        pdf.save(path)
    add = service._add_highlight
    monkeypatch.setattr(service, "_add_highlight", lambda page, rect, labels: page.number != 2 and add(page, rect, labels))
    stats = {}
    service._write_highlighted_pdf(str(path), [
        {"page": 1, "sentence": "Analisis 187.100 sampel dengan"},
        {"page": 1, "sentence": "sampel dengan toleransi 1,71% per tahun."},
        {"page": 1, "sentence": "teks hilang"},
        {"page": 2, "sentence": body},
        {"page": 3, "sentence": body},
    ], tmp_path / "highlighted.pdf", stats)
    assert stats["highlighted_word_count"] == len(body.split()) * 2
    assert stats["highlighted_match_count"] == 3
    assert stats["highlighted_page_numbers"] == [1, 2]


def test_real_check_filters_headings_and_preserves_body_match_locations(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_service, "UPLOAD_DIR", tmp_path)
    target_path, source_path = tmp_path / "target.pdf", tmp_path / "source.pdf"
    heading = "BAB I\nPENDAHULUAN\n1.1 Latar Belakang\n"
    body = "Sistem informasi akademik membantu mahasiswa mengelola jadwal kuliah."
    _pdf(target_path, heading + body + "\n" + body)
    _pdf(source_path, heading + body)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(identifier="test-student", password="unused", role="mahasiswa")
        db.add(owner)
        db.flush()
        target = Document(title="target.pdf", document_type="proposal", file_path=str(target_path), user_id=owner.id)
        source = Document(title="source.pdf", document_type="proposal", file_path=str(source_path), repository_status="published", source_origin="alumni")
        # Simulate a deployed pre-fix repository cache.
        source.extracted_text = heading + body
        source.cleaned_text = "bab pendahuluan latar belakang"
        source.text_extracted_at = utc_now()
        db.add_all([target, source])
        db.flush()
        db.add(DocumentChunk(document_id=source.id, chunk_type="sentence", chunk_index=0,
                             raw_text=heading + body, cleaned_text="bab pendahuluan latar belakang", page_number=1))
        db.commit()
        result = RepositoryCheckService().run_repository_check(
            document_id=target.id, db=db, requester_user_id=owner.id, auto_index_embeddings=False,
        )
        check = db.get(PlagiarismCheck, result["check_id"])
        assert check.status == "completed"
        assert check.overall_similarity > .99
        matches = db.query(SimilarityMatch).all()
        assert len(matches) == 2
        assert all(match.submitted_text == body for match in matches)
        assert sorted(match.page_start_position for match in matches) == [0, len(body) + 1]
        assert "BAB" not in source.extracted_text
        assert source.extraction_metadata["chunk_extraction_version"] == PDF_EXTRACTION_VERSION
        assert source.extraction_metadata["text_extraction_version"] == PDF_EXTRACTION_VERSION
        response = get_check_matches(check.id, current_user=owner, db=db)
        assert response["highlight_summary"]["highlighted_match_count"] == 2
        assert len(response["results"][0]["matches"]) == 2
        with pymupdf.open(check.highlighted_file_path) as pdf:
            page = pdf[0]
            annotations = list(page.annots() or [])
            assert len(annotations) == 2
            # Heading occupies first three text lines; annotations belong to body only.
            assert all(annotation.rect.y0 > 100 for annotation in annotations)
    engine.dispose()


def test_shared_passage_keeps_both_source_locations_in_api_and_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_service, "UPLOAD_DIR", tmp_path)
    body = "Sebagai acuan, sistem menganalisis hasil pengukuran sensor pada laboratorium."
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        owner = User(identifier="test-student", password="unused", role="mahasiswa")
        db.add(owner)
        db.flush()
        documents = []
        for index, chapter in enumerate(["I", "II", "III"]):
            path = tmp_path / f"private-{index}.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((70, 90), "Identitas pribadi 2400000000")
                for _ in range(index):
                    pdf.new_page()
                pdf.new_page().insert_text((72, 108), f"BAB {chapter}\n{body}", fontsize=10)
                pdf.save(path)
            doc = Document(title=path.name, file_path=str(path), document_type="proposal",
                           user_id=None if index else owner.id, source_origin="alumni" if index else "student",
                           repository_status="published" if index else "draft")
            documents.append(doc)
            db.add(doc)
        db.commit()
        service = RepositoryCheckService()
        checked = service.run_repository_check(document_id=documents[0].id, db=db, requester_user_id=owner.id,
                                               auto_index_embeddings=False)
        check = db.get(PlagiarismCheck, checked["check_id"])
        detail = get_check_matches(check.id, current_user=owner, db=db)
        top = get_check_top_matches(check.id, current_user=owner, db=db)
        assert len(detail["results"]) == len(top["top_matches"]) == 2
        expected = {f"AL-{documents[i].id}": (f"bab_{i+1}", i+2) for i in (1, 2)}
        for result in detail["results"]:
            match, = result["matches"]
            assert match["page_number"] == 2
            assert match["source_code"] == result["source_code"]
            assert (match["source_chapter"], match["source_page_number"]) == expected[result["source_code"]]
        for source in top["top_matches"]:
            assert source["source_matched_page_numbers"] == [expected[source["source_code"]][1]]
            assert source["matched_page_numbers"] == [2]
        for repair in (False, True):
            if repair:
                (tmp_path / "highlighted" / Path(check.highlighted_file_path).name).unlink()
                assert service.repair_highlighted_pdf(check.id, db) == "repaired"
            with pymupdf.open(check.highlighted_file_path) as pdf:
                page = pdf[1]
                annotation, = page.annots()
                labels = {
                    f"AL-{documents[1].id} | BAB 2 | hlm. 3",
                    f"AL-{documents[2].id} | BAB 3 | hlm. 4",
                }
                assert annotation.info["title"] == "Sumber"
                assert not annotation.info["content"]  # No fixed-size PDFium hover box.
                assert set(annotation.info["subject"].splitlines()) == labels
                rich_text = pdf.xref_get_key(annotation.xref, "RC")[1]
                assert all(label in rich_text for label in labels)
                assert labels.issubset(page.get_text().splitlines())
                assert annotation.has_popup and not annotation.is_open
                popup = annotation.popup_rect
                assert 0 < popup.width <= 160 and 0 < popup.height <= 60
                assert page.rect.contains(popup)
                assert popup.y0 > annotation.rect.y1
                assert "private-" not in page.get_text()
                hover, = page.widgets()
                assert hover.field_type == pymupdf.PDF_WIDGET_TYPE_BUTTON
                assert hover.field_flags & pymupdf.PDF_FIELD_IS_NO_EXPORT
                assert set(hover.field_label.splitlines()) == labels
                assert hover.rect.contains((annotation.rect.tl + annotation.rect.br) / 2)
                assert pdf.xref_get_key(hover.xref, "A")[0] == "null"
                assert pdf.xref_get_key(hover.xref, "AA")[0] == "null"
                normal = pdf.xref_get_key(hover.xref, "AP/N")
                rollover = pdf.xref_get_key(hover.xref, "AP/R")
                assert normal[0] == rollover[0] == "xref" and normal != rollover
                assert pdf.xref_get_key(hover.xref, "MK/RI") == rollover
                assert b"AL-" not in pdf.xref_stream(int(normal[1].split()[0]))
                stream = pdf.xref_stream(int(rollover[1].split()[0]))
                assert all(line.encode() in stream for line in labels)
    engine.dispose()
