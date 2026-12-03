"""Keep the cover and the required chapters of a repository PDF."""

import re
import shutil
from pathlib import Path

import pymupdf

from app.services.pdf_service import PDFService


_CLOSING_HEADING = re.compile(
    r"(?:DAFTAR (?:PUSTAKA|REFERENSI|LITERATUR|RUJUKAN|ACUAN|RIWAYAT HIDUP)"
    r"|PUSTAKA ACUAN|REFERENSI|REFERENCES|BIBLIOGRAPHY"
    r"|(?:LAMPIRAN|APPENDIX)(?: (?:\d+|[A-Z]|[IVX]+)(?:[ .:\-].*)?)?"
    r"|APPENDICES)\s*[:.]?",
    re.IGNORECASE,
)
_PAGE_NUMBER = re.compile(r"(?:\d+|[ivxlcdm]+)", re.IGNORECASE)


def _text_lines(page: pymupdf.Page) -> list[tuple[str, pymupdf.Rect]]:
    lines = []
    for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
        for line in block.get("lines", []):
            text = " ".join("".join(span["text"] for span in line["spans"]).split())
            if text:
                lines.append((text, pymupdf.Rect(line["bbox"])))
    return sorted(lines, key=lambda item: (item[1].y0, item[1].x0))


def _has_content_above(page: pymupdf.Page, lines: list[tuple[str, pymupdf.Rect]], top: float) -> bool:
    if any(rect.y0 < top and not _PAGE_NUMBER.fullmatch(text) for text, rect in lines):
        return True
    # A chapter can end with a figure followed by the bibliography heading.
    return any(
        (kind == "fill-image" and rect[1] < top)
        or (kind in {"fill-path", "stroke-path", "fill-shade"} and rect[3] <= top)
        for kind, rect in page.get_bboxlog()
    )


def _end_of_body(
    document: pymupdf.Document,
    pdf: PDFService,
    texts: list[str],
    chapters: list[dict],
    final_chapter: int,
) -> tuple[int, float | None]:
    last_required = next(item for item in chapters if item["chapter"] == final_chapter)
    tail_start = last_required["page"] - 1
    following = {item["page"] - 1: item for item in chapters if item["chapter"] > final_chapter}
    for page_index in range(tail_start, len(document)):
        page_text = texts[page_index]
        if pdf._is_table_of_contents_page(page_text):
            continue
        extra_chapter = following.get(page_index)
        page = document[page_index]
        lines = _text_lines(page)
        on_final_chapter_page = page_index == tail_start
        chapter_started = not on_final_chapter_page
        for line_index, (text, rect) in enumerate(lines):
            if on_final_chapter_page and pdf._is_chapter_heading(text, last_required["roman"], str(final_chapter)):
                chapter_started = True
                continue
            if not chapter_started:
                continue

            ends_chapters = extra_chapter and pdf._is_chapter_heading(
                text, extra_chapter["roman"], str(extra_chapter["chapter"]),
            )
            following_text = lines[line_index + 1][0] if line_index + 1 < len(lines) else ""
            if ends_chapters or _CLOSING_HEADING.fullmatch(text) or (
                text.casefold() == "daftar" and _CLOSING_HEADING.fullmatch(f"{text} {following_text}")
            ):
                if _has_content_above(page, lines, rect.y0):
                    return page_index, rect.y0
                return page_index - 1, None
    return len(document) - 1, None


def _retain_page_text(page: pymupdf.Page, *, start_y: float | None = None, end_y: float | None = None) -> None:
    if start_y is None and end_y is None:
        return

    bounds = page.rect * page.derotation_matrix
    retained = pymupdf.Rect(bounds)
    if start_y is not None:
        retained.y0 = start_y
    if end_y is not None:
        retained.y1 = end_y
    expected_words = page.get_text(clip=retained).split()
    for outside in (
        pymupdf.Rect(bounds.x0, bounds.y0, bounds.x1, retained.y0),
        pymupdf.Rect(bounds.x0, retained.y1, bounds.x1, bounds.y1),
    ):
        if not outside.is_empty:
            page.add_redact_annot(outside, fill=False, cross_out=False)
    page.apply_redactions(graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
    if page.get_text().split() != expected_words:
        raise ValueError("Repository page boundary changed retained text")


def trim_repository_pdf(
    pdf: PDFService, source: Path, output: Path, document_type: str, final_chapter: int,
) -> dict[str, int]:
    with pymupdf.open(source) as original:
        texts = pdf._read_page_texts(original)
        chapters = pdf.detect_chapters_in_doc(original, document_type, page_texts=texts)["detected_chapters"]
        first = next(item["page"] - 1 for item in chapters if item["chapter"] == 1)
        last, end_y = _end_of_body(original, pdf, texts, chapters, final_chapter)

        start_y = None
        if first > 0:
            page = original[first]
            lines = _text_lines(page)
            heading = next((rect for text, rect in lines if pdf._is_chapter_heading(text, "I", "1")), None)
            if heading is not None and _has_content_above(page, lines, heading.y0):
                start_y = heading.y0

        if first <= 1 and last == len(original) - 1 and start_y is None and end_y is None:
            # The input already contains just the cover and chapters.
            shutil.copyfile(source, output)
            stored_pages = len(original)
        else:
            with pymupdf.open() as trimmed:
                if first > 0:
                    trimmed.insert_pdf(original, from_page=0, to_page=0)
                trimmed.insert_pdf(original, from_page=first, to_page=last)
                body_start = int(first > 0)
                if body_start == len(trimmed) - 1:
                    _retain_page_text(trimmed[body_start], start_y=start_y, end_y=end_y)
                else:
                    _retain_page_text(trimmed[body_start], start_y=start_y)
                    _retain_page_text(trimmed[-1], end_y=end_y)
                trimmed.save(output, garbage=4, deflate=True, no_new_id=True)
                stored_pages = len(trimmed)

        return {
            "original_pages": len(original), "stored_pages": stored_pages,
            "original_body_start": first + 1, "original_body_end": last + 1,
        }
