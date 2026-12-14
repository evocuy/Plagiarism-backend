"""Provisional synthetic calibration cases. These do not measure campus accuracy."""
import json

import pymupdf
import pytest
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database.session import Base
from app.models.schemas import Document, User
from app.routes.plagiarism import get_check_matches
from app.services import pdf_service
from app.services.repository_check_service import RepositoryCheckService
from app.services.similarity_service import SimilarityService


BASE = (
    "Penelitian ini mengembangkan sistem informasi perpustakaan untuk mencatat peminjaman buku mahasiswa. "
    "Petugas memindai kode batang koleksi melalui kamera dan memverifikasi nomor anggota. "
    "Aplikasi menghitung denda keterlambatan berdasarkan selisih tanggal pengembalian terhadap jadwal yang ditetapkan. "
    "Pengujian dilakukan di perpustakaan Melati dengan tiga skenario transaksi dan evaluasi akurasi pemindaian. "
    "Hasil pengujian menunjukkan bahwa pencatatan transaksi menjadi lebih cepat dan kesalahan input berkurang."
)
SWAPPED = BASE.replace("perpustakaan", "laboratorium").replace("buku", "alat").replace("Melati", "Anggrek").replace("koleksi","peralatan")
SAME_TOPIC = (
    "Pengunjung perpustakaan mencari buku melalui sistem informasi yang menampilkan peta rak. "
    "Dalam penelitian ini mahasiswa diminta menilai kemudahan penggunaan aplikasi pada layar ponsel. "
    "Hasil wawancara mengungkapkan kendala keterbacaan nomor koleksi dan pencarian judul. "
    "Saran petugas perpustakaan digunakan untuk menyederhanakan menu serta memperbesar ikon navigasi."
)
UNRELATED = "Kebun sayur memakai sensor kelembapan untuk mengatur jadwal penyiraman tanaman cabai secara otomatis."


def test_score_components_sum_to_cosine_and_account_for_order():
    service = SimilarityService()
    clean = service.repository_scoring_text({"full_text": BASE})
    scores = {}
    analyze = TfidfVectorizer(ngram_range=(1, 2)).build_analyzer()

    def features(text):
        return [feature for sentence in text.splitlines() for feature in analyze(sentence)]

    cases = {"copy": BASE, "object": SWAPPED, "topic": SAME_TOPIC, "unrelated": UNRELATED,
             "reverse": " ".join(reversed(BASE.split()))}
    for case, raw in cases.items():
        compared = service.repository_scoring_text({"full_text": raw})
        score, info = service.tfidf_service.score_repository_pair(clean, compared)
        scores[case] = score
        matrix = TfidfVectorizer(analyzer=features, sublinear_tf=True).fit_transform([clean, compared])
        assert score == pytest.approx(cosine_similarity(matrix[0:1], matrix[1:2])[0][0])
        assert info["word_contribution"] + info["word_pair_contribution"] == pytest.approx(score, abs=1e-7)
        assert "melati" not in json.dumps(info).lower()
    assert scores["copy"] > .90
    assert scores["object"] > scores["topic"] + .30
    assert scores["object"] > scores["reverse"]
    assert scores["topic"] > scores["unrelated"]
    assert scores["copy"] >= service.calculate_clean_text_similarity(clean, clean) - 1e-8


def test_no_pair_spans_sentence_or_page_boundaries():
    service = SimilarityService()
    clean = service.repository_scoring_text({"full_text": "merah hijau. biru kuning\nputih ungu"})
    score, info = service.tfidf_service.score_repository_pair(clean, clean)
    assert score == pytest.approx(1)
    assert info["shared_words"] == 6 and info["shared_word_pairs"] == 3
    score, info = service.tfidf_service.score_repository_pair(clean, "hijau biru kuning putih")
    assert info["shared_word_pairs"] == 1


@pytest.mark.parametrize("left,right", [("", "kata"), ("i", "a"), ("???", "!!"), ("satu", "dua")])
def test_no_shared_features(left, right):
    score, info = SimilarityService().tfidf_service.score_repository_pair(left, right)
    assert score == info["shared_words"] == info["shared_word_pairs"] == 0


def test_changed_object_keeps_source_in_results_and_explanation(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_service, "UPLOAD_DIR", tmp_path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        owner = User(identifier="test-score", password="unused", role="mahasiswa")
        db.add(owner)
        db.flush()
        docs = []
        for i, body in enumerate((SWAPPED, SAME_TOPIC, UNRELATED, BASE)):
            path = tmp_path / f"item-{i}.pdf"
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((72, 72), "SEMINAR PROPOSAL")
                page = pdf.new_page()
                page.insert_text((72, 72), "BAB I")
                assert page.insert_textbox((72, 120, 510, 750), body, fontsize=11) > 0
                pdf.save(path)
            doc = Document(title=path.name, document_type="proposal", file_path=str(path),
                           user_id=None if i else owner.id, source_origin="alumni" if i else "student",
                           repository_status="published" if i else "draft")
            db.add(doc)
            docs.append(doc)
        db.commit()
        checked = RepositoryCheckService().run_repository_check(
            document_id=docs[0].id, requester_user_id=owner.id, db=db,
            candidate_limit=1, auto_index_embeddings=False,
        )
        detail = get_check_matches(checked["check_id"], current_user=owner, db=db)
        assert detail["total_repository_available"] == 3
        result, = detail["results"]
        assert result["source_document_id"] == docs[-1].id
        info = detail["score_explanation"]
        assert info == checked["score_explanation"]
        assert info["source_code"] == result["source_code"]
        assert info["shared_word_pairs"] > 0
        assert info["word_contribution"] + info["word_pair_contribution"] == pytest.approx(
            detail["overall_similarity"], abs=1e-7)
        assert detail["overall_similarity"] == result["similarity_score"]
    engine.dispose()
