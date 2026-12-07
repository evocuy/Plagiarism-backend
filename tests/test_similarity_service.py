from app.services.similarity_service import SimilarityService
from app.services.tfidf_service import TfidfService
import pytest


def test_pair_similarity_identical_text_is_high():
    service = TfidfService()

    score = service.calculate_pair_similarity(
        "sistem informasi akademik kampus",
        "sistem informasi akademik kampus",
    )

    assert score == 1.0


def test_pair_similarity_empty_text_is_zero():
    service = TfidfService()

    score = service.calculate_pair_similarity("", "sistem informasi akademik")

    assert score == 0.0


def test_find_best_matches_returns_best_corpus_index():
    service = TfidfService()

    matches = service.find_best_matches(
        query_texts=["pengolahan data akademik"],
        corpus_texts=[
            "analisis struktur beton",
            "pengolahan data akademik mahasiswa",
            "perancangan taman kota",
        ],
    )

    assert matches[0]["index"] == 1
    assert matches[0]["score"] > 0.0


def test_sentence_matching_returns_source_metadata():
    service = SimilarityService()

    matches = service.find_sentence_matches(
        target_sentences=[
            {
                "page": 3,
                "sentence": "Sistem informasi akademik digunakan untuk mengelola data mahasiswa.",
            }
        ],
        reference_sentences=[
            {
                "page": 8,
                "sentence": "Sistem informasi akademik digunakan untuk mengelola data mahasiswa.",
            }
        ],
        matched_source="Dokumen Repository A",
        threshold=0.70,
    )

    assert len(matches) == 1
    assert matches[0]["page"] == 3
    assert matches[0]["matched_source"] == "Dokumen Repository A"
    assert matches[0]["similarity"] == 100.0


def test_sentence_matching_returns_partial_segment_below_sentence_threshold():
    service = SimilarityService()

    matches = service.find_sentence_matches(
        target_sentences=[
            {
                "page": 4,
                "sentence": (
                    "Sistem informasi akademik digunakan pada layanan kampus digital "
                    "untuk memantau bimbingan skripsi mahasiswa."
                ),
            }
        ],
        reference_sentences=[
            {
                "page": 9,
                "sentence": (
                    "Sistem informasi akademik digunakan untuk mengelola data nilai "
                    "jadwal pembayaran dosen kelas ruangan semester kurikulum."
                ),
            }
        ],
        matched_source="Dokumen Repository B",
        threshold=0.70,
    )

    assert len(matches) == 1
    assert matches[0]["match_type"] == "segment"
    assert matches[0]["sentence"] == "Sistem informasi akademik digunakan"
    assert matches[0]["reference_sentence"] == "Sistem informasi akademik digunakan"
    assert matches[0]["start_position"] == 0
    assert matches[0]["end_position"] == len("Sistem informasi akademik digunakan")
    assert matches[0]["similarity"] < 70.0


def test_sentence_matching_does_not_highlight_whole_sentence_for_reference_subset():
    service = SimilarityService()
    target_sentence = (
        "Sistem informasi akademik digunakan untuk mengelola data mahasiswa "
        "dengan fitur tambahan laporan nilai dan jadwal kuliah."
    )

    matches = service.find_sentence_matches(
        target_sentences=[
            {
                "page": 5,
                "sentence": target_sentence,
            }
        ],
        reference_sentences=[
            {
                "page": 12,
                "sentence": "Sistem informasi akademik digunakan untuk mengelola data mahasiswa.",
            }
        ],
        matched_source="Dokumen Repository C",
        threshold=0.70,
    )

    assert len(matches) == 1
    assert matches[0]["match_type"] == "segment"
    assert matches[0]["sentence"] != target_sentence
    assert matches[0]["sentence"] == "Sistem informasi akademik digunakan untuk mengelola data mahasiswa"


def test_sentence_matching_ignores_segment_that_only_matches_after_stopword_removal():
    service = SimilarityService()

    matches = service.find_sentence_matches(
        target_sentences=[
            {
                "page": 2,
                "sentence": "Sistem informasi akademik terintegrasi kampus digital modern.",
            }
        ],
        reference_sentences=[
            {
                "page": 4,
                "sentence": "Sistem untuk informasi bagi akademik dengan terintegrasi pada kampus digital modern.",
            }
        ],
        matched_source="Dokumen Repository D",
        threshold=0.70,
    )

    assert matches == []


def test_sentence_matching_counts_identical_sources_independently():
    service = SimilarityService()
    target_sentences = [
        {
            "page": 13,
            "sentence": "Sistem informasi akademik digunakan untuk mengelola data mahasiswa.",
        },
        {
            "page": 24,
            "sentence": "Aplikasi ini membantu proses bimbingan skripsi mahasiswa.",
        },
    ]
    reference_corpus = []
    for source_document_id in (4, 6):
        for target in target_sentences:
            reference_corpus.append(
                {
                    "clean": service.clean_text(target["sentence"]),
                    "sentence": target["sentence"],
                    "matched_source": "duplicate.pdf",
                    "source_document_id": source_document_id,
                }
            )

    matches = service.find_sentence_matches_per_source(
        target_sentences=target_sentences,
        reference_corpus=reference_corpus,
        threshold=0.70,
    )
    matches_by_source = {
        source_document_id: [
            match
            for match in matches
            if match["source_document_id"] == source_document_id
        ]
        for source_document_id in (4, 6)
    }

    assert len(matches_by_source[4]) == 2
    assert len(matches_by_source[6]) == 2
    assert [match["page"] for match in matches_by_source[4]] == [13, 24]
    assert [match["page"] for match in matches_by_source[6]] == [13, 24]


@pytest.mark.parametrize("text", ["BAB I", "Latar Belakang", "kampus"])
def test_exact_sentence_cannot_bypass_minimum_match_length(text):
    service = SimilarityService()
    assert service.find_sentence_matches(
        [{"sentence": text, "page": 1}], [{"sentence": text}], "source"
    ) == []


def test_exact_sentence_is_found_when_cleaned_scores_are_tied():
    service = SimilarityService()
    sentence = "Sensor mengukur kelembapan tanah dan mencatat suhu udara."
    variants = [sentence.replace(" dan ", f" {word} ") for word in ("atau", "yang", "akan", "ini")]
    corpus = service.build_sentence_reference_corpus(
        [{"sentence": text} for text in [sentence, *variants]], "source.pdf",
    )
    assert len({row["clean"] for row in corpus}) == 1
    matches = service.find_sentence_matches_against_references([{"sentence": sentence}], corpus)
    assert [match["sentence"] for match in matches] == [sentence]
    assert matches[0]["match_type"] == "sentence"


def test_partial_match_preserves_exact_page_occurrence():
    service = SimilarityService()
    target = "Penelitian mengevaluasi sistem informasi akademik menggunakan survei."
    matches = service.find_sentence_matches(
        [{"sentence": target, "page": 2, "page_start_position": 100,
          "page_end_position": 100 + len(target)}],
        [{"sentence": "Pengembangan sistem informasi akademik berbasis web."}],
        "source",
    )
    assert len(matches) == 1
    match = matches[0]
    assert match["sentence"] == "sistem informasi akademik"
    assert target[match["start_position"]:match["end_position"]] == match["sentence"]
    assert match["page_start_position"] == 100 + match["start_position"]
    assert match["page_end_position"] == 100 + match["end_position"]


def test_matching_edges_do_not_include_different_words():
    target = "Pada acuan teknis sistem menghitung volume data untuk evaluasi."
    reference = "Dalam acuan teknis sistem menghitung volume data untuk pengujian."
    matches = SimilarityService().find_sentence_matches(
        [{"sentence": target}], [{"sentence": reference}], "source",
    )

    assert len(matches) == 1
    assert matches[0]["sentence"] == "acuan teknis sistem menghitung volume data untuk"
    assert matches[0]["reference_sentence"] == matches[0]["sentence"]


def test_matching_edges_are_not_extended_for_short_segment():
    target = "Sebagai acuan metode sensor merekam suhu harian untuk evaluasi kinerja jaringan komputer."
    reference = "Sebagai acuan metode sensor untuk penelitian lain."
    matches = SimilarityService().find_sentence_matches(
        [{"sentence": target}], [{"sentence": reference}], "source",
    )

    assert [match["sentence"] for match in matches] == ["acuan metode sensor"]


def test_later_chunk_from_same_source_can_supply_matching_edge(monkeypatch):
    service = SimilarityService()
    monkeypatch.setattr(service.tfidf_service, "find_top_matches", lambda **kwargs: [[
        {"index": 0, "score": 0.90}, {"index": 1, "score": 0.89},
    ]])
    target = "Sebagai acuan teknis sistem menghitung volume data untuk evaluasi."
    references = [
        {"sentence": "Dalam acuan teknis sistem menghitung volume data untuk pengujian."},
        {"sentence": "Sebagai acuan teknis sistem menghitung volume data untuk pengujian."},
    ]
    matches = service.find_sentence_matches([{"sentence": target}], references, "source")

    assert len(matches) == 1
    assert matches[0]["sentence"] == "Sebagai acuan teknis sistem menghitung volume data untuk"
    assert matches[0]["reference_full_sentence"] == references[1]["sentence"]


def test_exact_sentence_preserves_each_occurrence_on_same_page():
    service = SimilarityService()
    sentence = "Sistem informasi akademik membantu mahasiswa."
    matches = service.find_sentence_matches(
        [{"sentence": sentence, "page": 1, "page_start_position": start,
          "page_end_position": start + len(sentence)} for start in (0, 100)],
        [{"sentence": sentence}], "source",
    )
    assert [match["page_start_position"] for match in matches] == [0, 100]
