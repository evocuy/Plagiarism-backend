"""Eligibility shared by repository retrieval and direct comparisons."""

from app.models.schemas import Document, REPOSITORY_STATUS_PUBLISHED


def repository_original_sha256():
    """The source checksum before the repository PDF was trimmed."""
    return Document.extraction_metadata["repository_import"]["original_sha256"].as_string()


def active_alumni_filters() -> tuple:
    return (
        Document.deleted_at.is_(None),
        Document.source_origin == "alumni",
        Document.user_id.is_(None),
    )


def comparison_source_filters() -> tuple:
    return (*active_alumni_filters(), Document.repository_status == REPOSITORY_STATUS_PUBLISHED)


def is_comparison_source(document: Document) -> bool:
    return (
        document.deleted_at is None
        and document.repository_status == REPOSITORY_STATUS_PUBLISHED
        and document.source_origin == "alumni"
        and document.user_id is None
    )
