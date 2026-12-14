import json
from types import SimpleNamespace

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database.session import Base
from app.models.schemas import Document, PlagiarismCheck, SimilarityMatch, SimilarityResult
from app.services import pdf_storage
from app.workers.audit_alumni_retention import inventory_database, inventory_folders


def test_inventory_counts_only_selected_files_and_never_lists_names(tmp_path):
    folder = tmp_path / "inbox"
    folder.mkdir()
    (folder / "private.PDF").write_bytes(b"abc")
    (folder / "skip.json").write_bytes(b"{}")
    (tmp_path / "outside.pdf").write_bytes(b"123")
    assert inventory_folders([folder, tmp_path / "missing"]) == {
        "pdf": 1, "bytes": 3, "errors": 1, "skipped_links": 0,
    }


def test_inventory_read_only_includes_retired_matches_and_exact_copies(tmp_path, monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    private = tmp_path / "private.pdf"
    private.write_bytes(b"unchanged")
    requests = []

    def exists(ref):
        requests.append(ref)
        if ref.endswith("error"):
            raise pdf_storage.PDFStorageError("private")
        return True

    monkeypatch.setattr(pdf_storage, "get_minio_storage", lambda: SimpleNamespace(exists=exists))
    with Session(engine) as db:
        archive = Document(title="old", file_path="old", source_origin="alumni_archive",
                           content_sha256="a" * 64, extraction_metadata={
                               "repository_import": {"original_sha256": "b" * 64}})
        active = Document(title="active", file_path="active", source_origin="alumni", content_sha256="c" * 64)
        target = Document(title="private", file_path=str(private), content_sha256="a" * 64)
        db.add_all([archive, active, target])
        for name, digest in [("private", "b"), ("ignore", "c"), ("error", "a")]:
            db.add(Document(title=name, file_path="minio://test/" + name, content_sha256=digest * 64))
        db.add(Document(title="gone", file_path=str(tmp_path / "none.pdf"), content_sha256="a" * 64))
        check = PlagiarismCheck(document=target, overall_similarity=.8)
        for source in (archive, active):
            result = SimilarityResult(check=check, source_document=source, similarity_score=.8)
            db.add(SimilarityMatch(result=result, source_text="private", submitted_text="private",
                                   similarity_score=.9))
        db.commit()
        queries = []
        event.listen(engine, "before_cursor_execute", lambda conn, cur, stmt, *args: queries.append(stmt))
        first = inventory_database(db, tmp_path)
        assert not requests and first["student_copies"]["minio_unchecked"] == 2
        assert first["archive"] == {"documents": 1, "documents_with_text": 0, "chunks": 0,
                                    "checks": 1, "scores": 1, "matches": 1, "matches_with_text": 1}
        report = inventory_database(db, tmp_path, verify_minio=True)
        assert report["student_copies"] == {"records": 4, "minio_unchecked": 0, "local_present": 1,
                                            "minio_present": 1, "errors": 1, "missing": 1,
                                            "distinct_present_digests": 2}
        assert set(requests) == {"minio://test/private", "minio://test/error"}
        assert all(query.lstrip().upper().startswith("SELECT") for query in queries)
        assert "private" not in json.dumps(report) and "a" * 64 not in json.dumps(report)
        assert private.read_bytes() == b"unchanged"
    engine.dispose()
