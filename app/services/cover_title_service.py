"""Extract only the title block of a campus cover, never the author block."""
import re

import pymupdf


_HEADER = re.compile(
    r"(?:(?:laporan|proposal|seminar|ujian|hasil)\s+)*(?:skripsi|seminar|proposal|tugas akhir|sempro)",
    re.I,
)
_BOUNDARY = re.compile(
    r"^(?:o\s*l\s*e\s*h|di\s*susun|dibuat|ditulis|penulis|penyusun|nama|di\s*ajukan|"
    r"guna memenuhi|untuk memenuhi|sebagai (?:salah satu )?syarat)\b",
    re.I,
)
_ID = re.compile(r"\b(?:n\.?i\.?m|npm|nomor induk)\b|\d(?:[. -]?\d){6,}", re.I)
_EXCLUDE = re.compile(
    r"\b(?:nidn|nip|pembimbing|penguji|penyusun|dosen pembimbing|bab [1i])\b|"
    r"^(?:institut|universitas|program studi|fakultas|jurusan|prodi)\b|@",
    re.I,
)


def title_from_lines(rows: list[tuple[float, str, float]]) -> str | None:
    """Rows are (top, text, font size) in reading order on the first page."""
    if not 3 <= len(rows) <= 100:
        return None
    header_y, header, size = rows[0]
    # A short variant of the header is accepted only on the same campus
    # layout: isolated heading, logo gap, separate identity and tutor lines.
    if not _HEADER.fullmatch(header) and not (
        header.isupper() and len(header) <= 24 and header_y < 100
        and rows[1][0] - header_y >= 6 * size
        and any(_ID.search(text) for _, text, _ in rows)
        and any(re.match(r"^(dosen|pembimbing)\b", text, re.I) for _, text, _ in rows)
    ):
        return None
    start = 1
    if _HEADER.fullmatch(rows[1][1]):
        start += 1
    end = None
    for i, (_, text, _) in enumerate(rows[start:], start):
        if _BOUNDARY.search(text):
            end = i
            break
        if _ID.search(text):
            # The name can wrap across lines. Require a visible gap before
            # the author block instead of guessing how many lines to remove.
            end = next((j for j in range(max(start + 1, i - 2), i)
                        if rows[j][0] - rows[j - 1][0] > 1.6 * rows[j - 1][2]), None)
            break
        if _EXCLUDE.search(text):
            return None
    if end is None or not 1 <= end - start <= 9:
        return None
    if end > start + 1 and rows[start + 1][0] - rows[start][0] > 1.8 * rows[start][2]:
        # Some logos include a small, separate line of text.
        start += 1
    title = " ".join(line for _, line, _ in rows[start:end])
    if (len(title) > 500 or len(re.findall(r"[^\W\d_]+", title)) < 3
            or _ID.search(title) or _EXCLUDE.search(title)):
        return None
    return title


def read_cover_title(page) -> str | None:
    try:
        layout = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)
        lines = []
        for block in layout["blocks"]:
            for line in block.get("lines", []):
                text = " ".join("".join(span["text"] for span in line["spans"]).split())
                if text and re.search(r"\w", text):
                    size = max(s["size"] for s in line["spans"])
                    if size >= 4:
                        lines.append((line["bbox"][1], line["bbox"][0], text, size))
        rows = []
        for y, _, text, size in sorted(lines):
            if rows and abs(y - rows[-1][0]) < 2:
                top, previous, font = rows.pop()
                rows.append((top, previous + " " + text, max(font, size)))
            else:
                rows.append((y, text, size))
        return title_from_lines(rows)
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        # An unreadable cover must not invalidate a usable chapter structure.
        return None
