"""Validate a PDF's chapter structure before it is accepted for checking."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List

from starlette.concurrency import run_in_threadpool

from app.services.pdf_limits import PDFLimitExceeded, positive_int_setting
from app.services.pdf_service import PDFService
from app.services.repository_pdf_service import trim_repository_pdf


class DocumentStructureService:
    """Keep the document-type and BAB rules outside FastAPI route handlers."""

    _DOCUMENT_TYPE_ALIASES = {
        "proposal": "proposal",
        "sempro": "proposal",
        "skripsi": "skripsi",
    }
    _REQUIRED_CHAPTERS = {
        "proposal": [1, 2, 3],
        "skripsi": [1, 2, 3, 4, 5],
    }

    def __init__(self, pdf_service: PDFService | None = None):
        self.pdf_service = pdf_service or PDFService()
        self.validation_timeout = positive_int_setting("PDF_VALIDATION_TIMEOUT_SECONDS", 120)
        self._validation_slots = threading.BoundedSemaphore(
            positive_int_setting("PDF_VALIDATION_MAX_CONCURRENT", 2)
        )

    async def validate_pdf_structure_for_upload(
        self, file_path: str | Path, document_type: str, *, repository_output: Path | None = None,
    ) -> Dict[str, Any]:
        """Keep untrusted native PDF parsing outside the API event loop.

        A thread waits for a separate Python process. subprocess.run kills and
        reaps that process on timeout, including a parser stuck in native code.
        """
        canonical_type = self.normalize_document_type(document_type)
        return await run_in_threadpool(
            self._validate_in_subprocess, str(Path(file_path).resolve()), canonical_type,
            str(repository_output.resolve()) if repository_output is not None else None,
        )

    def _validate_in_subprocess(
        self, file_path: str, document_type: str, repository_output: str | None = None,
    ) -> Dict[str, Any]:
        if not self._validation_slots.acquire(blocking=False):
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_BUSY",
                "message": "Pemrosesan PDF sedang penuh. Silakan coba beberapa saat lagi.",
            }
        try:
            command = [sys.executable, "-m", "app.workers.pdf_validation_worker", file_path, document_type]
            if repository_output is not None:
                command.append(repository_output)
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                timeout=self.validation_timeout,
                check=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                cwd=str(Path(__file__).resolve().parents[2]),
            )
            validation = json.loads(result.stdout)
            if not isinstance(validation, dict) or type(validation.get("is_valid")) is not bool:
                raise ValueError("Invalid PDF validation response")
            return validation
        except subprocess.TimeoutExpired:
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_TIMEOUT",
                "message": "PDF melewati batas waktu pemrosesan. Coba sederhanakan dokumen.",
            }
        except subprocess.CalledProcessError as exc:
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_FAILED",
                "message": (
                    "Proses validasi PDF terhenti "
                    f"(kode keluar {exc.returncode}). Coba ulangi atau periksa kapasitas server."
                ),
            }
        except OSError:
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_UNAVAILABLE",
                "message": "Proses validasi PDF tidak dapat dijalankan. Coba lagi beberapa saat lagi.",
            }
        except (subprocess.SubprocessError, ValueError):
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_INVALID_RESPONSE",
                "message": "Respons proses validasi PDF tidak valid. Coba ulangi atau hubungi admin.",
            }
        finally:
            self._validation_slots.release()

    def prepare_repository_pdf(self, source: Path, document_type: str, output: Path) -> Dict[str, Any]:
        original = self.validate_pdf_structure(source, document_type)
        if not original["is_valid"]:
            return original

        expected = original["expected_chapters"]
        try:
            trim_info = trim_repository_pdf(
                self.pdf_service, source, output, original["document_type"], expected[-1],
            )
        except OSError:
            return {
                "is_valid": False,
                "error_code": "PDF_VALIDATION_UNAVAILABLE",
                "message": "PDF repositori sementara tidak dapat disiapkan.",
            }
        except Exception:
            return {
                "is_valid": False,
                "error_code": "PDF_TRIM_FAILED",
                "message": "Batas isi BAB tidak dapat dipotong dengan aman.",
            }

        trimmed = self.validate_pdf_structure(output, document_type)
        if trimmed["is_valid"] and trimmed["detected_chapters"] != expected:
            return {
                **trimmed,
                "is_valid": False,
                "error_code": "PDF_TRIM_FAILED",
                "message": "PDF hasil potong masih memuat BAB di luar jenis dokumen.",
            }
        return {**trimmed, "repository_trim": trim_info}

    def normalize_document_type(self, document_type: str) -> str:
        normalized = (document_type or "").strip().lower()
        canonical_type = self._DOCUMENT_TYPE_ALIASES.get(normalized)
        if not canonical_type:
            raise ValueError("Tipe dokumen harus berupa Skripsi atau Proposal.")
        return canonical_type

    def validate_pdf_structure(
        self,
        file_path: str | Path,
        document_type: str,
    ) -> Dict[str, Any]:
        """Inspect a text-based PDF and return a user-safe validation result."""
        canonical_type = self.normalize_document_type(document_type)

        try:
            extracted = self.pdf_service.extract_text_from_pdf(
                str(file_path),
                filter_bab=False,
                document_type=canonical_type,
            )
        except PDFLimitExceeded as exc:
            return {
                "is_valid": False,
                "error_code": "PDF_PROCESSING_LIMIT",
                "message": str(exc),
                "document_type": canonical_type,
                "expected_chapters": self._REQUIRED_CHAPTERS[canonical_type],
                "detected_chapters": [],
            }
        except Exception:
            return {
                "is_valid": False,
                "error_code": "PDF_UNREADABLE",
                "message": "PDF tidak dapat dibaca. Unggah file PDF yang valid.",
                "document_type": canonical_type,
                "expected_chapters": self._REQUIRED_CHAPTERS[canonical_type],
                "detected_chapters": [],
            }

        if not (extracted.get("full_text") or "").strip():
            return {
                "is_valid": False,
                "error_code": "PDF_TEXT_NOT_EXTRACTABLE",
                "message": (
                    "PDF kosong atau teksnya tidak dapat diekstrak untuk memverifikasi "
                    "struktur BAB. Unggah PDF berbasis teks yang memuat naskah."
                ),
                "document_type": canonical_type,
                "expected_chapters": self._REQUIRED_CHAPTERS[canonical_type],
                "detected_chapters": [],
            }

        result = self.validate_chapter_metadata(
            extracted.get("chapter_validation") or {},
            canonical_type,
        )
        if result["is_valid"]:
            result["cover_title"] = extracted.get("cover_title")
        return result

    def validate_chapter_metadata(
        self,
        chapter_validation: Dict[str, Any],
        document_type: str,
    ) -> Dict[str, Any]:
        """Validate the detected chapter set and order without reading a PDF.

        The detector can find the same number of chapters while still missing one
        of the required BABs (for example BAB 1, 2, and 4).  Therefore this
        validates the actual chapter numbers and their page order, not only the
        aggregate count.
        """
        canonical_type = self.normalize_document_type(document_type)
        expected = self._REQUIRED_CHAPTERS[canonical_type]
        detected_entries = self._normalise_detected_chapters(
            chapter_validation.get("detected_chapters") or []
        )
        detected = sorted({entry["chapter"] for entry in detected_entries})
        ordered_detected = [entry["chapter"] for entry in detected_entries]
        required_in_document_order = [
            chapter for chapter in ordered_detected if chapter in expected
        ]
        missing = [chapter for chapter in expected if chapter not in detected]
        unexpected = [chapter for chapter in detected if chapter not in expected]
        in_expected_order = required_in_document_order == expected

        if canonical_type == "proposal":
            is_valid = not missing and not unexpected and in_expected_order
        else:
            # A skripsi can include BAB tambahan after BAB 5, but its mandatory
            # BAB 1--5 must all exist and appear in order.
            is_valid = not missing and in_expected_order

        result = {
            "is_valid": is_valid,
            "error_code": None if is_valid else "INVALID_CHAPTER_STRUCTURE",
            "document_type": canonical_type,
            "expected_chapters": expected,
            "detected_chapters": detected,
            "missing_chapters": missing,
            "unexpected_chapters": unexpected,
            "chapters_in_document_order": ordered_detected,
            "message": self._build_message(
                document_type=canonical_type,
                expected=expected,
                detected=detected,
                missing=missing,
                unexpected=unexpected,
                in_expected_order=in_expected_order,
                document_order=ordered_detected,
            ),
        }
        return result

    @staticmethod
    def _normalise_detected_chapters(raw_chapters: Iterable[Any]) -> List[Dict[str, int]]:
        unique_chapters: Dict[int, Dict[str, int]] = {}
        for item in raw_chapters:
            if not isinstance(item, dict):
                continue
            try:
                chapter = int(item.get("chapter"))
            except (TypeError, ValueError):
                continue
            if chapter < 1 or chapter in unique_chapters:
                continue

            try:
                page = int(item.get("page"))
            except (TypeError, ValueError):
                page = 0
            unique_chapters[chapter] = {"chapter": chapter, "page": page}

        # Metadata from PDFService has page numbers.  Sorting by the chapter as
        # a tie-breaker keeps manually supplied metadata deterministic as well.
        return sorted(
            unique_chapters.values(),
            key=lambda item: (item["page"] if item["page"] > 0 else 10**9, item["chapter"]),
        )

    @staticmethod
    def _format_chapters(chapters: List[int]) -> str:
        if not chapters:
            return "tidak ada"
        return ", ".join(f"BAB {chapter}" for chapter in chapters)

    def _build_message(
        self,
        *,
        document_type: str,
        expected: List[int],
        detected: List[int],
        missing: List[int],
        unexpected: List[int],
        in_expected_order: bool,
        document_order: List[int],
    ) -> str:
        detected_text = self._format_chapters(detected)

        if document_type == "proposal":
            if not missing and not unexpected and in_expected_order:
                return "Struktur Proposal valid: BAB 1, BAB 2, dan BAB 3 terdeteksi."

            details = []
            if missing:
                details.append(f"belum ditemukan {self._format_chapters(missing)}")
            if unexpected:
                details.append(
                    f"tidak boleh memuat {self._format_chapters(unexpected)}"
                )
            if not in_expected_order and not missing:
                details.append(
                    f"urutan BAB tidak sesuai (terbaca: {self._format_chapters(document_order)})"
                )
            detail_text = "; ".join(details)
            return (
                "Struktur Proposal tidak sesuai. Dokumen harus memuat tepat BAB 1, "
                f"BAB 2, dan BAB 3. Terdeteksi: {detected_text}. {detail_text}."
            )

        if not missing and in_expected_order:
            return "Struktur Skripsi valid: BAB 1 sampai BAB 5 terdeteksi."

        details = []
        if missing:
            details.append(f"belum ditemukan {self._format_chapters(missing)}")
        if not in_expected_order and not missing:
            details.append(
                "urutan BAB 1 sampai BAB 5 tidak sesuai "
                f"(terbaca: {self._format_chapters(document_order)})"
            )
        detail_text = "; ".join(details)
        status_message = "Struktur Skripsi belum lengkap." if missing else "Urutan BAB Skripsi tidak sesuai."
        return (
            f"{status_message} Dokumen harus memuat minimal BAB 1 sampai "
            f"BAB 5. Terdeteksi: {detected_text}. {detail_text}."
        )
