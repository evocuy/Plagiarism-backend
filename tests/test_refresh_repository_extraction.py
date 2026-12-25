import pymupdf
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database.session import Base
from app.models.schemas import Document, DocumentChunk, utc_now
from app.services.pdf_service import PDF_EXTRACTION_VERSION
from app.services.embedding_service import EmbeddingService
from app.workers import refresh_repository_extraction as worker


def test_selected_alumni_only_dry_run_preflight_and_retry(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 90), "Sampul")
        for index in range(1, 4):
            pdf.new_page().insert_text((60, 90), f"BAB {index}\nLampiran ini menjelaskan bahan penelitian nomor {index}.")
        pdf.save(path)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        student = Document(file_path=str(path), title="student")
        source = Document(file_path=str(path), title="source", document_type="proposal",
                          source_origin="alumni", repository_status="published",
                          extraction_metadata={"chunk_extraction_version": 4, "text_extraction_version": 4})
        db.add_all([source, student])
        db.commit()
        assert worker.pending_ids(db) == [source.id]
        assert worker.refresh_one(db, student.id, apply=True)["status"] == "ineligible"
        assert worker.refresh_one(db, source.id)["chunk_version"] == 4
        assert source.extracted_text is None
        monkeypatch.setattr(EmbeddingService, "is_configured", lambda self: True)
        monkeypatch.setattr(worker, "embedding_storage_available", lambda db: False)
        assert worker.refresh_one(db, source.id, apply=True)["status"] == "embedding_storage_unavailable"
        assert source.extracted_text is None
        assert db.query(DocumentChunk).count() == 0

        monkeypatch.setattr(worker, "embedding_storage_available", lambda db: True)
        stored = []

        def store(self, chunk, vector, db):
            chunk.embedding_model = self.embedding_service.model
            chunk.embedding_generated_at = utc_now()
            stored.append(chunk.id)

        monkeypatch.setattr(EmbeddingService, "embed_texts", lambda self, texts: [[0.2, 0.1] for _ in texts])
        monkeypatch.setattr(worker.DocumentEmbeddingService, "_store_chunk_embedding", store)
        report = worker.refresh_one(db, source.id, apply=True)
        assert report["status"] == "ready"
        assert report["text_version"] == report["chunk_version"] == PDF_EXTRACTION_VERSION
        assert report["chapter_start_pages"] == {"bab_1": 2, "bab_2": 3, "bab_3": 4}
        assert report["sentences"] == {"bab_1": 1, "bab_2": 1, "bab_3": 1}
        assert worker.refresh_one(db, source.id, apply=True)["indexed"] == 3
        assert len(stored) == 3
        assert worker.pending_ids(db) == []
        db.query(DocumentChunk).first().embedding_generated_at = None
        db.commit()
        assert worker.pending_ids(db) == [source.id]
        source.deleted_at = utc_now()
        db.commit()
        assert worker.pending_ids(db) == []
        assert worker.refresh_one(db, source.id, apply=True)["status"] == "ineligible"
    engine.dispose()
