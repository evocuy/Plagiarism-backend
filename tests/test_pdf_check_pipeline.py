"""Exercise real PDF extraction, persisted caches, matching and annotations."""
from pathlib import Path

import pymupdf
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
