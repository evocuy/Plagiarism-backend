import pymupdf

from app.services import pdf_service as pdf_module
from app.services.pdf_service import PDFService, PDF_EXTRACTION_VERSION
from app.services.similarity_service import SimilarityService


def make_pdf(path, lines):
    with pymupdf.open() as document:
        page = document.new_page()
        for y, text in lines:
            page.insert_text((72, y), text, fontsize=11)
        document.save(str(path))
    return str(path)


def annotation_rects(path):
    with pymupdf.open(path) as document:
        page = document[0]
        return [pymupdf.Rect(annotation.rect) for annotation in page.annots() or []]


def highlighted_pdf(service, path, matches, tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "UPLOAD_DIR", tmp_path)
    return service.generate_highlighted_pdf(path, matches, "result.pdf")


def test_source_note_near_page_bottom_opens_above_the_highlight():
    labels = ["AL-1 | BAB 3 | hlm. 43", "AL-2 | BAB 3 | hlm. 64"]
    with pymupdf.open() as document:
        page = document.new_page(width=380, height=250)
        assert PDFService()._add_highlight(page, pymupdf.Rect(265, 215, 364, 232), labels)
        annotation, = page.annots()
        assert page.rect.contains(annotation.popup_rect)
        assert annotation.popup_rect.y1 < annotation.rect.y0


def test_source_labels_use_free_left_margin_and_preserve_extra_sources():
    labels = [f"AL-{i} | BAB 1 | hlm. 3" for i in range(1, 6)]
    with pymupdf.open() as document:
        page = document.new_page(width=380, height=250)
        rect = pymupdf.Rect(120, 90, 235, 105)
        page.insert_text((310, 100), "Catatan")
        service = PDFService()
        assert service._add_highlight(page, rect, labels)
        service._write_margin_labels(page, [(rect, labels)])
        annotation, = page.annots()
        assert annotation.info["subject"].splitlines() == labels
        assert page.search_for(labels[0])[0].x1 < rect.x0
        assert page.search_for(labels[2] + " +2")
        assert not page.search_for(labels[3])


def test_source_labels_never_cover_text_when_both_margins_are_full():
    labels = ["AL-1 | BAB 3 | hlm. 43"]
    with pymupdf.open() as document:
        page = document.new_page(width=380, height=250)
        page.insert_text((5, 100), "Catatan kiri")
        page.insert_text((310, 100), "Catatan kanan")
        original = page.get_text()
        rect = pymupdf.Rect(100, 90, 260, 105)
        service = PDFService()
        assert service._add_highlight(page, rect, labels)
        service._write_margin_labels(page, [(rect, labels)])
        assert page.get_text() == original
        annotation, = page.annots()
        assert annotation.info["subject"].splitlines() == labels
        hover, = page.widgets()
        assert hover.field_label == labels[0]


def test_rollovers_do_not_steal_adjacent_highlights_on_dense_pages():
    labels = [f"AL-{i} | BAB 3 | hlm. {i}" for i in range(1, 4)]
    entries = [
        (pymupdf.Rect(115, 90, 210, 105), labels[:1]),
        (pymupdf.Rect(230, 90, 460, 105), labels[1:]),
        (pymupdf.Rect(115, 110, 460, 125), labels),
        (pymupdf.Rect(115, 130, 460, 145), labels[:1]),
    ]
    with pymupdf.open() as doc:
        page = doc.new_page()
        PDFService._write_margin_labels(page, entries)
        widgets = list(page.widgets())
        assert len({w.field_name for w in widgets}) == len(entries)
        for rect, sources in entries:
            hits = [w for w in widgets if w.rect.intersects(rect)]
            assert len(hits) == 1
            assert hits[0].field_label.splitlines() == sources


def test_full_width_source_card_stays_outside_the_highlight_and_inside_the_page():
    with pymupdf.open() as doc:
        page = doc.new_page(width=380, height=250)
        entries = [
            (pymupdf.Rect(8, 0, 370, 13), ["AL-1 | BAB 3 | hlm. 43"]),
            (pymupdf.Rect(8, 235, 370, 250), ["AL-2 | BAB 3 | hlm. 64"]),
        ]
        PDFService._write_margin_labels(page, entries)
        first, last = page.widgets()
        assert page.rect.contains(first.rect) and first.rect.y1 > entries[0][0].y1
        assert page.rect.contains(last.rect) and last.rect.y0 < entries[1][0].y0
        assert not page.get_text().strip()


def test_narrow_margins_on_single_spaced_lines_still_show_both_sources():
    sources = ["AL-1120 | BAB 3 | hlm. 43", "AL-1001 | BAB 3 | hlm. 64"]
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        entries = [(pymupdf.Rect(70, y, 525, y + 14), sources) for y in (100, 115, 130)]
        assert PDFService._write_margin_labels(page, entries) == 3
        for hover, (rect, _) in zip(page.widgets(), entries, strict=True):
            assert hover.rect.contains(rect)
            assert not any(hover.rect.intersects(other) for other, _ in entries if rect is not other)
            active = int(doc.xref_get_key(hover.xref, "AP/R")[1].split()[0])
            assert all(s.encode() in doc.xref_stream(active) for s in sources)


def test_identical_structural_headings_do_not_create_similarity_or_highlights(tmp_path, monkeypatch):
    headings = [(72, "BAB I"), (94, "PENDAHULUAN"), (116, "1.1 Latar Belakang")]
    target_path = make_pdf(tmp_path / "target.pdf", headings + [
        (180, "Pemupukan kebun mangga memerlukan unsur hara tanah."),
    ])
    source_path = make_pdf(tmp_path / "source.pdf", headings + [
        (180, "Router jaringan komputer mengirim paket menuju server."),
    ])
    pdf = PDFService()
    similarity = SimilarityService()
    target = pdf.extract_text_from_pdf(target_path)
    source = pdf.extract_text_from_pdf(source_path)
    assert target["extraction_version"] == PDF_EXTRACTION_VERSION
    assert "Latar Belakang" not in target["full_text"]
    assert "BAB I" not in target["full_text"]
    assert target["chapter_validation"]["total_chapters_detected"] == 1
    assert similarity.calculate_text_similarity(target["full_text"], source["full_text"]) == 0
    matches = similarity.find_sentence_matches(
        pdf.extract_sentences_with_pages(target_path),
        pdf.extract_sentences_with_pages(source_path),
        "source.pdf",
    )
    assert matches == []
    output = highlighted_pdf(pdf, target_path, matches, tmp_path, monkeypatch)
    assert annotation_rects(output) == []


def test_copied_body_under_latar_belakang_still_matches(tmp_path, monkeypatch):
    body = "Pengolahan citra digital mendeteksi kematangan buah secara otomatis."
    path = make_pdf(tmp_path / "target.pdf", [
        (72, "BAB I"), (94, "PENDAHULUAN"), (116, "1.1 Latar Belakang"), (180, body),
    ])
    service = PDFService()
    chunks = service.extract_sentences_with_pages(path)
    assert len(chunks) == 1
    assert chunks[0]["sentence"] == body
    assert chunks[0]["page_start_position"] == 0
    assert chunks[0]["page_end_position"] == len(body)
    matches = SimilarityService().find_sentence_matches(chunks, chunks, "source.pdf")
    assert len(matches) == 1
    output = highlighted_pdf(service, path, matches, tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 1
    assert rectangles[0].y0 > 150


def test_phrase_in_heading_and_body_only_highlights_body(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "target.pdf", [
        (72, "Metode Pengumpulan Data"),
        (180, "Metode Pengumpulan Data dilakukan melalui observasi lapangan."),
    ])
    output = highlighted_pdf(PDFService(), path, [{
        "page": 1, "sentence": "Metode Pengumpulan Data",
        "page_start_position": 0, "page_end_position": len("Metode Pengumpulan Data"),
    }], tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 1
    assert rectangles[0].y0 > 150


def test_three_word_sentence_in_copied_body_is_highlighted(tmp_path, monkeypatch):
    sentence = "Pengamatan lapangan berlangsung."
    source = make_pdf(tmp_path / "source.pdf", [(72, "BAB I"), (180, sentence)])
    service = PDFService()
    chunks = service.extract_sentences_with_pages(source)
    matches = SimilarityService().find_sentence_matches(chunks, chunks, "source.pdf")
    assert [match["sentence"] for match in matches] == [sentence]
    assert len(annotation_rects(highlighted_pdf(service, source, matches, tmp_path, monkeypatch))) == 1


def test_page_positions_select_only_second_identical_body_sentence(tmp_path, monkeypatch):
    sentence = "Sistem informasi akademik mengelola data mahasiswa."
    path = make_pdf(tmp_path / "target.pdf", [(180, sentence), (220, sentence)])
    service = PDFService()
    chunks = service.extract_sentences_with_pages(path)
    assert len(chunks) == 2
    assert chunks[1]["page_start_position"] > chunks[0]["page_end_position"]
    output = highlighted_pdf(service, path, [chunks[1]], tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 1
    assert rectangles[0].y0 > 200


def test_ambiguous_legacy_match_is_not_highlighted(tmp_path, monkeypatch):
    sentence = "Sistem informasi akademik mengelola data mahasiswa."
    path = make_pdf(tmp_path / "target.pdf", [(180, sentence), (220, sentence)])
    output = highlighted_pdf(PDFService(), path, [{"page": 1, "sentence": sentence}], tmp_path, monkeypatch)
    assert annotation_rects(output) == []


def test_wrapped_body_sentence_keeps_positions_and_highlights_both_lines(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "target.pdf", [
        (72, "1.2 Tujuan Penelitian"),
        (180, "Sistem informasi akademik digunakan untuk mengelola"),
        (198, "data mahasiswa dan mempercepat proses bimbingan."),
    ])
    service = PDFService()
    chunks = service.extract_sentences_with_pages(path)
    assert len(chunks) == 1
    output = highlighted_pdf(service, path, chunks, tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 2
    assert all(rectangle.y0 > 150 for rectangle in rectangles)


def test_mostly_copied_sentence_highlights_equal_words_at_both_edges(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "target.pdf", [
        (72, "2.1 Kerangka Teori"),
        (180, "Sebagai acuan, sistem menganalisis hasil"),
        (198, "pengukuran sensor pada laboratorium."),
    ])
    service = PDFService()
    target_chunks = service.extract_sentences_with_pages(path)
    matches = SimilarityService().find_sentence_matches(
        target_chunks,
        [{"sentence": "Sebagai acuan, sistem menganalisis hasil pengukuran sensor pada lapangan."}],
        "source.pdf",
    )
    assert len(matches) == 1
    match = matches[0]
    target_body = service.extract_text_from_pdf(path)["pages"][0]["body_text"]
    assert target_body[match["page_start_position"]:match["page_end_position"]] == match["sentence"]

    output = highlighted_pdf(service, path, matches, tmp_path, monkeypatch)
    with pymupdf.open(output) as document:
        page = document[0]
        quads = [pymupdf.Quad(annot.vertices).rect for annot in page.annots()]
        highlighted_words = []
        for x0, y0, x1, y1, word, *_ in page.get_text("words"):
            center = pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2)
            if any(center in quad for quad in quads):
                highlighted_words.append(word)

    assert len(quads) == 2
    assert highlighted_words == "Sebagai acuan, sistem menganalisis hasil pengukuran sensor pada".split()


def test_exact_copy_highlights_at_least_95_percent_of_known_body_words(tmp_path, monkeypatch):
    lines = [
        "Sebagai acuan, sistem menganalisis hasil pengukuran sensor pada laboratorium.",
        "Pada pengujian kedua, petugas memeriksa seluruh laporan penggunaan perangkat.",
        "Hubungan antarvariabel diukur menggunakan pendekatan statistik yang sama.",
        "Hasil pengamatan tersebut menunjukkan perubahan pada tingkat kelembapan.",
    ]
    path = make_pdf(tmp_path / "copy.pdf", [(72, "BAB II")] + [
        (140 + i * 24, text) for i, text in enumerate(lines)
    ])
    pdf = PDFService()
    chunks = pdf.extract_sentences_with_pages(path)
    matches = SimilarityService().find_sentence_matches(
        chunks, [{"sentence": text} for text in lines], "reference.pdf",
    )
    output = highlighted_pdf(pdf, path, matches, tmp_path, monkeypatch)
    with pymupdf.open(output) as result:
        page = result[0]
        boxes = [pymupdf.Quad(a.vertices).rect for a in page.annots()]
        copied = [word for word in page.get_text("words") if word[1] > 110]
        assert len(copied) == sum(len(line.split()) for line in lines)
        covered = [word[4] for word in copied if any(
            pymupdf.Point((word[0] + word[2]) / 2, (word[1] + word[3]) / 2) in box for box in boxes
        )]
        assert len(covered) / len(copied) >= .95
        assert {"Sebagai", "Pada", "Hubungan"}.issubset(covered)


def test_missing_first_chapter_never_turns_a_cover_into_a_chunk(tmp_path):
    path = tmp_path / "missing-chapter.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 90), "Nama mahasiswa dan dosen pembimbing pada halaman depan.")
        pdf.new_page().insert_text((72, 90), "BAB II\nSistem informasi mengelola kunjungan perpustakaan.")
        pdf.save(path)
    chunks = PDFService().extract_sentences_with_pages(str(path))
    assert [chunk["page"] for chunk in chunks] == [2]


def test_removed_heading_is_a_sentence_boundary_and_prose_is_preserved(tmp_path):
    path = make_pdf(tmp_path / "target.pdf", [
        (72, "Latar belakang penelitian ini membahas kebutuhan masyarakat"),
        (116, "1.2 Kajian Teknologi Informasi"),
        (180, "BAB I menjelaskan kebutuhan sistem informasi akademik."),
    ])
    service = PDFService()
    chunks = service.extract_sentences_with_pages(path)
    assert [chunk["sentence"] for chunk in chunks] == [
        "Latar belakang penelitian ini membahas kebutuhan masyarakat",
        "BAB I menjelaskan kebutuhan sistem informasi akademik.",
    ]
    assert "1.2 Kajian" not in service.extract_text_from_pdf(path)["full_text"]
    assert "1.2 Kajian" in service.extract_text_from_pdf(path, filter_bab=False)["full_text"]


def test_invalid_offsets_do_not_fall_back_to_broad_text_search(tmp_path, monkeypatch):
    sentence = "Sistem informasi akademik mengelola data mahasiswa."
    path = make_pdf(tmp_path / "target.pdf", [(180, sentence)])
    output = highlighted_pdf(PDFService(), path, [{
        "page": 1, "sentence": sentence,
        "page_start_position": 1, "page_end_position": len(sentence) + 1,
    }], tmp_path, monkeypatch)
    assert annotation_rects(output) == []


def test_partial_match_highlights_last_word_with_trailing_punctuation(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "target.pdf", [
        (180, 'Penelitian memakai "sistem informasi akademik".'),
    ])
    service = PDFService()
    matches = SimilarityService().find_sentence_matches(
        service.extract_sentences_with_pages(path),
        [{"sentence": "Sistem informasi akademik bermanfaat untuk mahasiswa."}],
        "source.pdf",
    )
    assert len(matches) == 1
    assert matches[0]["sentence"] == "sistem informasi akademik"
    output = highlighted_pdf(service, path, matches, tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 1
    with pymupdf.open(path) as document:
        page = document[0]
        words = page.get_text("words")
        first_word = next(word for word in words if word[4] == '"sistem')
        last_word = next(word for word in words if word[4] == 'akademik".')
        assert rectangles[0].x0 <= first_word[0]
        assert rectangles[0].x1 >= last_word[2]


def test_offsets_inside_unmatched_letters_do_not_highlight_whole_word(tmp_path, monkeypatch):
    path = make_pdf(tmp_path / "target.pdf", [(180, "Menggunakan sistem informasi akademiknya.")])
    service = PDFService()
    body = service.extract_text_from_pdf(path)["full_text"]
    start = body.index("sistem")
    text = "sistem informasi akademik"
    output = highlighted_pdf(service, path, [{
        "sentence": text, "page": 1,
        "page_start_position": start, "page_end_position": start + len(text),
    }], tmp_path, monkeypatch)
    rectangles = annotation_rects(output)
    assert len(rectangles) == 1
    with pymupdf.open(path) as document:
        page = document[0]
        last_word = next(word for word in page.get_text("words") if word[4] == "akademiknya.")
        last_word_start = last_word[0]
    with pymupdf.open(output) as document:
        page = document[0]
        annotation = next(page.annots())
        # Annotation.rect includes a decorative margin; vertices give the
        # actual text quadrilateral and must stop before the unmatched word.
        assert max(point[0] for point in annotation.vertices) < last_word_start
