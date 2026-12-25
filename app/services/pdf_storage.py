"""Private PDF objects and compatibility with existing upload paths."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from minio import Minio
from minio.error import InvalidResponseError, MinioException, S3Error
from minio.helpers import check_bucket_name
from urllib3 import PoolManager, Retry, Timeout
from urllib3.exceptions import HTTPError, MaxRetryError, ProtocolError
from urllib3.exceptions import TimeoutError as HTTPTimeoutError


OBJECT_SCHEME = "minio://"
OBJECT_PREFIX = "plagiarism/"
CHUNK_SIZE = 1024 * 1024
TRANSIENT_STORAGE_STATUSES = (502, 503, 504)
MAX_SINGLE_PUT_BYTES = 5_000_000_000
CURL_TRANSFER_TIMEOUT = 45
STORAGE_RETRY_PAUSE_SECONDS = 0.25
# Partial response, timeout, empty response, and socket send/receive failures.
TRANSIENT_CURL_EXIT_CODES = (18, 28, 52, 55, 56)
logger = logging.getLogger(__name__)


class _CurlPutError(OSError):
    def __init__(self, exit_code: int, status_code: int):
        super().__init__("curl PUT failed")
        self.exit_code = exit_code
        self.status_code = status_code


class PDFStorageError(RuntimeError):
    """Storage is unavailable or the object reference is invalid."""

    def __init__(self, message: str, *, operation: str | None = None):
        super().__init__(message)
        self.operation = operation

    @property
    def retryable(self) -> bool:
        if self.diagnostic().get("http_status") in TRANSIENT_STORAGE_STATUSES:
            return True
        cause = self.__context__
        if isinstance(cause, MaxRetryError):
            cause = cause.reason
        if isinstance(cause, _CurlPutError):
            return (
                cause.exit_code in TRANSIENT_CURL_EXIT_CODES
                and (cause.status_code == 0 or 200 <= cause.status_code < 300)
            )
        return isinstance(cause, (ProtocolError, HTTPTimeoutError, ConnectionError, TimeoutError))

    def diagnostic(self) -> dict[str, str | int]:
        """Return operator-safe fields for the CLI, without the SDK message."""
        result: dict[str, str | int] = {}
        if self.operation is not None:
            result["storage_operation"] = self.operation
        cause = self.__context__
        if cause is None:
            return result

        result["storage_error_type"] = type(cause).__name__
        if isinstance(cause, S3Error) and cause.code and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", cause.code):
            result["s3_code"] = cause.code
        status = getattr(getattr(cause, "response", None), "status", None)
        if status is None:
            # The pinned MinIO SDK stores the non-S3 response's status in _code.
            status = cause._code if isinstance(cause, InvalidResponseError) else getattr(cause, "status_code", None)
        if isinstance(status, int) and 100 <= status <= 599:
            result["http_status"] = status
        if isinstance(cause, _CurlPutError):
            result["curl_exit_code"] = cause.exit_code
        reason = cause.reason if isinstance(cause, MaxRetryError) else cause
        if isinstance(reason, ProtocolError) and len(reason.args) > 1:
            reason = reason.args[1]
        if isinstance(reason, BaseException) and reason is not cause:
            result["transport_error_type"] = type(reason).__name__
        return result


class PDFRangeError(PDFStorageError):
    """An object-store byte range was unsatisfiable."""


def _boolean_setting(name: str, default: bool) -> bool:
    value = os.getenv(name, str(default)).strip().lower()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise PDFStorageError(f"{name} harus berupa true atau false.")


def minio_enabled() -> bool:
    return _boolean_setting("MINIO_ENABLED", False)


def is_minio_reference(reference: str | Path | None) -> bool:
    return isinstance(reference, str) and reference.startswith(OBJECT_SCHEME)


def pdf_available(reference: str | None) -> bool:
    # Persisted object references are set after upload. Avoid one remote HEAD
    # request per history row. The authenticated download checks availability.
    return bool(reference and (is_minio_reference(reference) or Path(reference).is_file()))


def managed_local_pdf(reference: str, upload_dir: Path) -> Path | None:
    if is_minio_reference(reference):
        return None
    root = upload_dir.resolve()
    path = Path(reference)
    for candidate in (path, root.parent / path, root / path.name):
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and resolved.is_file():
            return resolved
    return None


def file_identity(path: Path) -> tuple[int, str]:
    with path.open("rb") as stream:
        return os.fstat(stream.fileno()).st_size, hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def _storage_errors(operation: str):
    try:
        yield
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchObject", "NotFound"}:
            raise FileNotFoundError("PDF tidak ditemukan di penyimpanan.") from None
        if exc.code == "InvalidRange":
            raise PDFRangeError("Rentang byte PDF tidak tersedia.") from None
        raise PDFStorageError("Penyimpanan PDF sementara tidak dapat diakses.", operation=operation) from None
    except (MinioException, HTTPError, OSError, ValueError):
        raise PDFStorageError("Penyimpanan PDF sementara tidak dapat diakses.", operation=operation) from None


def store_local_pdf(source: Path, target: Path) -> None:
    """Publish a private PDF atomically on the destination volume."""
    with _storage_errors("store_local_pdf"):
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".pdf-copy-", dir=target.parent) as directory:
            staged = Path(directory) / "document.pdf"
            shutil.copyfile(source, staged)
            staged.chmod(0o600)
            staged.replace(target)


def close_object(response) -> None:
    try:
        response.close()
    finally:
        response.release_conn()


class PDFIntegrityError(PDFStorageError):
    """A full object read did not match the document registered at upload."""


class PDFInterruptedDownload(PDFIntegrityError):
    """A broken transfer was followed by a response with the wrong digest."""


class MinioPDFStorage:
    def __init__(self, client: Minio, bucket: str, *, curl_executable: str | None = None):
        self.client = client
        self.bucket = bucket
        self.curl_executable = curl_executable

    def reference(self, key: str) -> str:
        reference = f"{OBJECT_SCHEME}{self.bucket}/{OBJECT_PREFIX}{key}"
        self.object_key(reference)
        return reference

    def object_key(self, reference: str) -> str:
        prefix = f"{OBJECT_SCHEME}{self.bucket}/{OBJECT_PREFIX}"
        key = reference.removeprefix(prefix)
        if (not reference.startswith(prefix) or not key.endswith(".pdf")
                or "\\" in key or any(part in {"", ".", ".."} for part in key.split("/"))):
            raise PDFStorageError("Referensi penyimpanan PDF tidak valid.")
        return OBJECT_PREFIX + key

    def upload(self, reference: str, path: Path) -> None:
        key = self.object_key(reference)
        with _storage_errors("put_object"):
            if self.curl_executable and path.stat().st_size <= MAX_SINGLE_PUT_BYTES:
                self._upload_with_curl(self.curl_executable, key, path)
            else:
                self.client.fput_object(self.bucket, key, str(path), content_type="application/pdf",
                                        num_parallel_uploads=1)

    def _upload_with_curl(self, executable: str, key: str, path: Path) -> None:
        signed_url = self.client.presigned_put_object(self.bucket, key, expires=timedelta(minutes=5))
        try:
            result = subprocess.run(
                [executable, "--disable", "--silent", "--globoff", "--noproxy", "*",
                 "--proto", "=http,https", "--http1.1", "--connect-timeout", "5",
                 "--max-time", str(CURL_TRANSFER_TIMEOUT), "--header", "Expect:",
                 "--header", "Content-Type: application/pdf", "--output", os.devnull,
                 "--write-out", "%{http_code}", "--upload-file", str(path.resolve()), "--config", "-"],
                # Keep the signed URL out of the process arguments and logs.
                input=f"url = {json.dumps(signed_url)}\n", encoding="utf-8",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
                timeout=CURL_TRANSFER_TIMEOUT + 5,
            )
        except subprocess.TimeoutExpired:
            raise _CurlPutError(28, 0) from None
        status = result.stdout.strip()
        status_code = int(status) if re.fullmatch(r"[0-9]{3}", status) else 0
        if result.returncode != 0 or not 200 <= status_code < 300:
            raise _CurlPutError(result.returncode, status_code)

    def upload_verified(self, reference: str, path: Path, *, size: int, sha256: str) -> None:
        for last_attempt in (False, True):
            put_error = None
            started = monotonic()
            try:
                self.upload(reference, path)
            except PDFStorageError as exc:
                if not exc.retryable:
                    raise
                put_error = exc
                logger.warning(
                    "operation=pdf_put_interrupted attempt=%s elapsed_ms=%d storage_detail=%s",
                    2 if last_attempt else 1, (monotonic() - started) * 1000, exc.diagnostic(),
                )

            # A disconnected client can miss a successful PUT response.
            # Verify the object before deciding whether to resend it.
            try:
                if self.verify(reference, size, sha256):
                    return
            except FileNotFoundError:
                verification_message = "PDF tidak ditemukan setelah diunggah."
            else:
                verification_message = "Salinan PDF tidak sesuai."

            if last_attempt:
                if put_error is not None:
                    raise put_error
                raise PDFStorageError(verification_message, operation="verify_object")
            sleep(STORAGE_RETRY_PAUSE_SECONDS)

    def exists(self, reference: str) -> bool:
        key = self.object_key(reference)
        try:
            with _storage_errors("head_object"):
                self.client.stat_object(self.bucket, key)
            return True
        except FileNotFoundError:
            return False

    def delete(self, reference: str) -> None:
        key = self.object_key(reference)
        with _storage_errors("delete_object"):
            self.client.remove_object(self.bucket, key)

    def open(self, reference: str, byte_range: str | None = None):
        key = self.object_key(reference)
        with _storage_errors("get_object"):
            return self.client.get_object(
                self.bucket, key, request_headers={"Range": byte_range} if byte_range else None,
            )

    @contextmanager
    def _read(self, reference: str):
        response = self.open(reference)
        try:
            with _storage_errors("read_object_body"):
                yield response
        finally:
            close_object(response)

    @contextmanager
    def materialize(self, reference: str, *, expected_sha256: str | None = None):
        with TemporaryDirectory(prefix="minio-pdf-") as directory:
            path = Path(directory) / "input.pdf"
            self._download(reference, path, expected_sha256=expected_sha256)
            yield path

    def verify(self, reference: str, size: int, sha256: str) -> bool:
        return self._download(reference) == (size, sha256)

    def _download(
        self, reference: str, path: Path | None = None, *, expected_sha256: str | None = None,
    ) -> tuple[int, str]:
        """Share one retry across transport and integrity failures, starting at byte zero."""
        interrupted = False
        for last_attempt in (False, True):
            started = monotonic()
            digest = hashlib.sha256()
            downloaded = 0
            headers = {}
            try:
                with self._read(reference) as response, (path.open("wb") if path else nullcontext()) as output:
                    headers = response.headers
                    for chunk in response.stream(CHUNK_SIZE):
                        downloaded += len(chunk)
                        digest.update(chunk)
                        if output is not None:
                            output.write(chunk)
                    content_length = response.headers.get("Content-Length")
                    content_encoding = response.headers.get("Content-Encoding", "identity").lower()
                    if (
                        content_encoding == "identity"
                        and content_length
                        and content_length.isdigit()
                        and downloaded != int(content_length)
                    ):
                        raise ProtocolError("Incomplete PDF response")
                actual_sha256 = digest.hexdigest()
                # A replacement PDF may also have HTTP 200 and a valid length.
                # Neither response can reach the parser without matching the original.
                if expected_sha256 and actual_sha256 != expected_sha256.lower():
                    error_type = PDFInterruptedDownload if interrupted else PDFIntegrityError
                    raise error_type(
                        "Isi PDF yang diunduh tidak sesuai dengan dokumen tersimpan.",
                        operation="verify_download",
                    )
                return downloaded, actual_sha256
            except PDFStorageError as exc:
                retry = not last_attempt and (exc.retryable or isinstance(exc, PDFIntegrityError))
                # Correlate with storage traces without logging a key, URL,
                # response body, user identity or arbitrary header values.
                request_id = headers.get("x-amz-request-id") or ""
                length = headers.get("Content-Length") or ""
                logger.warning(
                    "operation=%s elapsed_ms=%d bytes_read=%d declared_bytes=%s "
                    "s3_request_id=%s has_etag=%s storage_detail=%s",
                    "pdf_read_retry" if retry else "pdf_read_failed",
                    (monotonic() - started) * 1000, downloaded,
                    length if re.fullmatch(r"[0-9]{1,16}", length) else "-",
                    request_id if re.fullmatch(r"[A-Fa-f0-9]{16,32}", request_id) else "-",
                    bool(headers.get("ETag")), exc.diagnostic(),
                )
                if not retry:
                    raise
                interrupted = exc.operation == "read_object_body"
                sleep(STORAGE_RETRY_PAUSE_SECONDS)


@contextmanager
def verified_pdf_source(reference: str, content_sha256: str | None):
    """Check a full MinIO read against the stored file digest before processing it."""
    if not content_sha256 or not is_minio_reference(reference):
        yield reference
        return
    with get_minio_storage().materialize(reference, expected_sha256=content_sha256) as path:
        yield str(path)


@lru_cache(maxsize=1)
def get_minio_storage() -> MinioPDFStorage:
    endpoint = os.getenv("MINIO_ENDPOINT", "").strip()
    access_key = os.getenv("MINIO_ACCESS_KEY", "")
    secret_key = os.getenv("MINIO_SECRET_KEY", "")
    bucket = os.getenv("MINIO_BUCKET", "").strip()
    if not all((endpoint, access_key, secret_key, bucket)):
        raise PDFStorageError("Lengkapi endpoint, bucket, dan kredensial MinIO di konfigurasi backend.")
    secure = _boolean_setting("MINIO_USE_SSL", True)
    try:
        check_bucket_name(bucket)
        client = Minio(
            endpoint, access_key=access_key, secret_key=secret_key, secure=secure,
            http_client=PoolManager(
                timeout=Timeout(connect=5, read=30),
                retries=Retry(
                    total=1, backoff_factor=0.2, status_forcelist=TRANSIENT_STORAGE_STATUSES,
                    allowed_methods=Retry.DEFAULT_ALLOWED_METHODS - {"PUT"},
                ),
            ),
        )
    except ValueError:
        raise PDFStorageError("Endpoint atau nama bucket MinIO tidak valid.") from None
    return MinioPDFStorage(client, bucket, curl_executable=shutil.which("curl"))
