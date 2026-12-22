import re
from typing import Any, Dict, Iterable, Optional

from sqlalchemy.orm import Session

from app.models.schemas import SimilarityMatch, SimilarityResult


def source_code(document_id: int) -> str:
    """A stable pseudonym shared by matches, title suggestions and top-three results."""
    return f"AL-{document_id}"


def source_label(match: Dict[str, Any]) -> Optional[str]:
    """Only accept structured locations. Never copy filenames or free text into a PDF label."""
    document_id = match.get("source_document_id")
    if type(document_id) is not int or document_id <= 0:
        return None
    parts = [source_code(document_id)]
    chapter = re.fullmatch(r"bab_([1-5])", match.get("source_chapter") or "")
    if chapter:
        parts.append(f"BAB {chapter[1]}")
    page = match.get("source_page")
    if type(page) is int and page > 0:
        parts.append(f"hlm. {page}")
    return " | ".join(parts)


class SimilarityResultService:
    @staticmethod
    def _count_words(text: Any) -> int:
        """Count display words without applying NLP preprocessing."""
        return len(re.findall(r"\b[\w'-]+\b", str(text or ""), flags=re.UNICODE))

    @staticmethod
    def _normalize_visual_text(text: Any) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip()).casefold()

    @staticmethod
    def _page_number(match: Dict[str, Any]) -> Optional[int]:
        try:
            page_number = int(match.get("page"))
        except (TypeError, ValueError):
            return None
        return page_number if page_number > 0 else None

    def summarize_highlight_matches(
        self, matches: Iterable[Dict[str, Any]], rendered: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Build API-ready counts for the text that was detected and highlighted.

        A target segment can match more than one repository document.  The
        detected counts retain every source match. Prefer actual, successfully
        rendered PDF words. Older reports can only estimate their visual count
        from stored offsets, without reading the PDF on a GET request.
        """
        match_list = list(matches or [])
        detected_word_count = 0
        visual_matches = {}
        word_positions = set()
        unpositioned_words = 0
        sources = {}

        for match in match_list:
            submitted_text = match.get("sentence") or match.get("submitted_sentence") or ""
            submitted_word_count = self._count_words(submitted_text)
            detected_word_count += submitted_word_count

            page_number = self._page_number(match)
            visual_key = (
                page_number,
                self._normalize_visual_text(submitted_text),
                match.get("start_position"),
                match.get("end_position"),
                match.get("page_start_position"),
                match.get("page_end_position"),
            )
            if visual_key not in visual_matches:
                visual_matches[visual_key] = {"page_number": page_number}
                if not rendered:
                    start = match.get("page_start_position")
                    if page_number and type(start) is int and start >= 0:
                        word_positions.update(
                            (page_number, start + token.start(), start + token.end())
                            for token in re.finditer(r"\b[\w'-]+\b", submitted_text)
                        )
                    else:
                        unpositioned_words += submitted_word_count

            source_document_id = match.get("source_document_id")
            source_title = str(match.get("matched_source") or "Dokumen sumber tidak diketahui")
            source_key = (source_document_id, source_title.casefold())
            source = sources.setdefault(
                source_key,
                {
                    "document_id": source_document_id,
                    "title": source_title,
                    "match_count": 0,
                    "matched_word_count": 0,
                    "page_numbers": set(),
                },
            )
            source["match_count"] += 1
            source["matched_word_count"] += submitted_word_count
            if page_number is not None:
                source["page_numbers"].add(page_number)

        highlighted_page_numbers = sorted(
            {
                visual_match["page_number"]
                for visual_match in visual_matches.values()
                if visual_match["page_number"] is not None
            }
        )
        source_documents = []
        for source in sources.values():
            page_numbers = sorted(source["page_numbers"])
            source_documents.append(
                {
                    "document_id": source["document_id"],
                    "title": source["title"],
                    "match_count": source["match_count"],
                    "matched_word_count": source["matched_word_count"],
                    "page_numbers": page_numbers,
                    "page_count": len(page_numbers),
                }
            )
        source_documents.sort(
            key=lambda source: (-source["matched_word_count"], -source["match_count"],
                                source["title"].casefold(), str(source["document_id"] or ""))
        )

        return {
            "detected_match_count": len(match_list),
            "detected_word_count": detected_word_count,
            "highlighted_match_count": len(visual_matches),
            "highlighted_word_count": len(word_positions) + unpositioned_words,
            "highlighted_word_count_basis": "estimated_from_matches",
            "highlighted_page_numbers": highlighted_page_numbers,
            "highlighted_page_count": len(highlighted_page_numbers),
            "source_documents": source_documents,
            **(rendered or {}),
        }

    def create_result(
        self,
        db: Session,
        check_id: int,
        source_document_id: int,
        similarity_score: float,
        chapter: Optional[str] = None,
    ) -> SimilarityResult:
        result = SimilarityResult(
            check_id=check_id,
            source_document_id=source_document_id,
            chapter=chapter,
            similarity_score=similarity_score,
        )
        db.add(result)
        db.commit()
        db.refresh(result)
        return result

    def create_matches(
        self,
        db: Session,
        result_id: int,
        matches: Iterable[Dict[str, Any]],
    ) -> int:
        match_records = []
        stored_document_id = None
        for match in matches:
            similarity_percent = float(match.get("similarity") or 0.0)
            document_id = match.get("source_document_id")
            if document_id is None:
                if stored_document_id is None:
                    stored_document_id = db.get(SimilarityResult, result_id).source_document_id
                document_id = stored_document_id
            match_records.append(
                SimilarityMatch(
                    result_id=result_id,
                    source_text=match.get("reference_sentence") or "",
                    submitted_text=match.get("sentence") or "",
                    similarity_score=similarity_percent / 100,
                    page_number=match.get("page"),
                    source_code=source_code(document_id),
                    source_chapter=match.get("source_chapter"),
                    source_page_number=match.get("source_page"),
                    start_position=match.get("start_position"),
                    end_position=match.get("end_position"),
                    page_start_position=match.get("page_start_position"),
                    page_end_position=match.get("page_end_position"),
                )
            )

        if not match_records:
            return 0

        db.add_all(match_records)
        db.commit()
        return len(match_records)
