"""Title suggestions are independent of content retrieval and its score."""
import os
import re
import unicodedata

from app.services.similarity_result_service import source_code


def _tokens(title: str | None) -> set[str]:
    normalized = unicodedata.normalize("NFKC", title or "").casefold()
    return set(re.findall(r"[^\W_]+", normalized)) - {
        "dan", "di", "pada", "dari", "untuk", "dengan", "yang", "ke", "sebagai",
    }


def compare_titles(target, sources) -> dict:
    """Compare all eligible, de-duplicated alumni titles before content shortlisting."""
    try:
        threshold = float(os.getenv("TITLE_SIMILARITY_THRESHOLD", "0.70"))
    except ValueError:
        threshold = 0.70
    if not 0 < threshold <= 1:
        threshold = 0.70

    target_words = _tokens(target.cover_title)
    candidates = []
    available = 0
    for source in sources:
        words = _tokens(source.cover_title)
        if not words:
            continue
        available += 1
        if target_words:
            dice = 2 * len(words & target_words) / (len(words) + len(target_words))
            if dice >= threshold:
                candidates.append((dice, source.id))

    if not sources:
        status = "no_comparison_sources"
    elif not target_words:
        status = "target_title_unavailable"
    elif not available:
        status = "source_titles_unavailable"
    else:
        status = "completed" if available == len(sources) else "partial"
    compared = available if target_words else 0
    count = len(candidates) if compared else None
    return {
        "status": status,
        "message": (
            "Perbandingan judul belum tersedia untuk pemeriksaan ini."
            if status in {"target_title_unavailable", "source_titles_unavailable"} else None
        ),
        "method": "word_set_dice",
        "threshold": threshold,
        "compared_count": compared,
        "missing_source_count": len(sources) - available,
        "count": count,
        "label": f"{count} judul alumni mirip" if count is not None else None,
        "source_codes": [source_code(doc_id) for _, doc_id in sorted(candidates, key=lambda x: (-x[0], x[1]))],
    }
