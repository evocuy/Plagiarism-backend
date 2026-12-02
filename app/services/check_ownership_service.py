"""Ownership of student submissions and their associated checks."""

from sqlalchemy import and_, func

from app.models.schemas import Document, PlagiarismCheck


def student_check_filter(user_id: int):
    """Match the target owner and accept a missing check owner on legacy rows."""
    return and_(
        Document.user_id == user_id,
        func.coalesce(PlagiarismCheck.user_id, Document.user_id) == user_id,
    )


def student_owns_check(check: PlagiarismCheck, user_id: int) -> bool:
    document = check.document
    return (
        document is not None
        and document.user_id == user_id
        and check.user_id in (None, user_id)
    )
