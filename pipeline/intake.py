import hashlib
import logging
import os
import re
import uuid
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pipeline.config import (
    DUPLICATE_DIR,
    INBOX_DIR,
    INVOICE_DIR,
    MAX_DOCUMENT_BYTES,
    MAX_FILES_PER_SCAN,
    MAX_IMAGE_PIXELS,
    MAX_PDF_PAGES,
    REJECTED_DIR,
)
from pipeline.db import Document, IntakeError, ProcessingJob, engine, log


logger = logging.getLogger(__name__)
_scan_offset = 0
SUPPORTED_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png"}
SIGNATURES = {
    ".pdf": (b"%PDF-", "application/pdf"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
}


class IntakeValidationError(ValueError):
    pass


class FileChangingError(RuntimeError):
    pass


def _safe_name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._")
    return (name[:120] or "invoice").strip(".")


def _copy_and_hash(source: Path, destination: Path) -> tuple[str, int]:
    before = source.stat(follow_symlinks=False)
    if before.st_size > MAX_DOCUMENT_BYTES:
        raise IntakeValidationError(
            f"File exceeds the {MAX_DOCUMENT_BYTES}-byte intake limit."
        )
    digest = hashlib.sha256()
    copied = 0
    temp = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
    try:
        with source.open("rb") as reader, temp.open("xb") as writer:
            while chunk := reader.read(1024 * 1024):
                copied += len(chunk)
                if copied > MAX_DOCUMENT_BYTES:
                    raise IntakeValidationError(
                        f"File exceeds the {MAX_DOCUMENT_BYTES}-byte intake limit."
                    )
                digest.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        after = source.stat(follow_symlinks=False)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise FileChangingError(f"{source.name} changed while being read.")
        if copied != before.st_size:
            raise FileChangingError(f"{source.name} changed while being read.")
        os.replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return digest.hexdigest(), copied


def _validate_content(path: Path, suffix: str | None = None) -> str:
    suffix = (suffix or path.suffix).lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise IntakeValidationError("Unsupported file extension; use PDF, JPEG, or PNG.")
    signature, media_type = SIGNATURES[suffix]
    with path.open("rb") as file:
        if not file.read(len(signature)).startswith(signature):
            raise IntakeValidationError("File contents do not match the file extension.")
    try:
        if suffix == ".pdf":
            with pdfium.PdfDocument(str(path)) as document:
                page_count = len(document)
            if page_count == 0:
                raise IntakeValidationError("PDF contains no pages.")
            if page_count > MAX_PDF_PAGES:
                raise IntakeValidationError(
                    f"PDF exceeds the {MAX_PDF_PAGES}-page intake limit."
                )
        else:
            with Image.open(path) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise IntakeValidationError(
                        f"Image exceeds the {MAX_IMAGE_PIXELS}-pixel intake limit."
                    )
                expected = "JPEG" if suffix in {".jpg", ".jpeg"} else "PNG"
                if image.format != expected:
                    raise IntakeValidationError("Image contents do not match the file extension.")
                image.verify()
    except IntakeValidationError:
        raise
    except (OSError, ValueError, UnidentifiedImageError, pdfium.PdfiumError) as exc:
        raise IntakeValidationError(f"File is damaged or cannot be read ({type(exc).__name__}).") from exc
    return media_type


def _is_direct_regular_file(path: Path, root: Path) -> bool:
    try:
        return (
            not path.is_symlink()
            and path.parent.resolve() == root.resolve()
            and path.is_file()
        )
    except OSError:
        return False


def _unique_destination(directory: Path, prefix: str, name: str) -> Path:
    return directory / f"{prefix}_{name}"


def _quarantine(path: Path, detail: str, sha256: str | None, size: int | None) -> None:
    REJECTED_DIR.mkdir(parents=True, exist_ok=True)
    DUPLICATE_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_name(path.name)
    prefix = sha256[:16] if sha256 else uuid.uuid4().hex
    destination = _unique_destination(REJECTED_DIR, prefix, safe_name)
    relative_path = destination.relative_to(INBOX_DIR.parent).as_posix()
    with Session(engine) as session, session.begin():
        existing = None
        if sha256:
            existing = session.scalar(select(IntakeError).where(IntakeError.sha256 == sha256))
        else:
            existing = session.scalar(
                select(IntakeError).where(
                    IntakeError.original_name == safe_name,
                    IntakeError.size_bytes == size,
                    IntakeError.detail == detail,
                )
            )
        if existing is None:
            session.add(IntakeError(
                original_name=safe_name,
                sha256=sha256,
                size_bytes=size,
                detail=detail,
                stored_path=relative_path,
            ))
            log(session, safe_name, "intake_rejected", detail)
            session.flush()
    if existing is not None:
        existing_path = INBOX_DIR.parent / existing.stored_path if existing.stored_path else destination
        if existing_path.exists():
            os.replace(path, _unique_destination(DUPLICATE_DIR, uuid.uuid4().hex, safe_name))
        else:
            os.replace(path, existing_path)
    else:
        os.replace(path, destination)


def ingest_file(path: Path) -> str:
    if not _is_direct_regular_file(path, INBOX_DIR):
        return "ignored"

    safe_name = _safe_name(path.name)
    if not safe_name or safe_name.startswith(".") or safe_name.lower().endswith(".part"):
        return "ignored"

    try:
        if path.stat(follow_symlinks=False).st_size > MAX_DOCUMENT_BYTES:
            raise IntakeValidationError(
                f"File exceeds the {MAX_DOCUMENT_BYTES}-byte intake limit."
            )
        INVOICE_DIR.mkdir(parents=True, exist_ok=True)
        temp_destination = INVOICE_DIR / f".{uuid.uuid4().hex}.part"
        try:
            sha256, size = _copy_and_hash(path, temp_destination)
            media_type = _validate_content(temp_destination, path.suffix)
            archived_name = f"{sha256}__{safe_name}"
            destination = INVOICE_DIR / sha256[:2] / archived_name
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_destination, destination)
        finally:
            temp_destination.unlink(missing_ok=True)
        original_name = safe_name
        stored_path = f"invoices/{sha256[:2]}/{sha256}__{_safe_name(original_name)}"
        destination = INVOICE_DIR / sha256[:2] / Path(stored_path).name
        relative_source = destination.name
        duplicate = False
        existing_stored_path = None
        try:
            with Session(engine) as session, session.begin():
                existing = session.scalar(select(Document).where(Document.sha256 == sha256))
                if existing is not None:
                    duplicate = True
                    existing_stored_path = existing.stored_path
                else:
                    document = Document(
                        sha256=sha256,
                        original_name=original_name,
                        stored_path=stored_path,
                        media_type=media_type,
                        size_bytes=size,
                    )
                    session.add(document)
                    session.flush()
                    session.add(ProcessingJob(document_id=document.id, status="pending"))
                    log(session, relative_source, "ingested", f"sha256={sha256}")
                    session.flush()
        except IntegrityError:
            with Session(engine) as session:
                existing = session.scalar(select(Document).where(Document.sha256 == sha256))
                duplicate = existing is not None
                if existing is not None:
                    existing_stored_path = existing.stored_path
            if not duplicate:
                raise
        if duplicate:
            DUPLICATE_DIR.mkdir(parents=True, exist_ok=True)
            os.replace(path, _unique_destination(DUPLICATE_DIR, uuid.uuid4().hex, safe_name))
            if existing_stored_path != stored_path and destination.exists():
                destination.unlink()
            return "duplicate"
        path.unlink()
        return "ingested"
    except FileChangingError:
        return "changing"
    except IntakeValidationError as exc:
        size = None
        try:
            size = path.stat(follow_symlinks=False).st_size
        except OSError:
            pass
        sha256 = None
        if size is not None and size <= MAX_DOCUMENT_BYTES:
            digest = hashlib.sha256()
            with path.open("rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    digest.update(chunk)
            sha256 = digest.hexdigest()
        _quarantine(path, str(exc), sha256, size)
        logger.warning("Rejected an intake file: %s", exc)
        return "rejected"


def scan_inbox(limit: int = MAX_FILES_PER_SCAN) -> dict[str, int]:
    global _scan_offset
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    INVOICE_DIR.mkdir(parents=True, exist_ok=True)
    for directory in (REJECTED_DIR, DUPLICATE_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    counts = {"ingested": 0, "duplicate": 0, "rejected": 0, "changing": 0, "ignored": 0}
    candidates = list(INBOX_DIR.iterdir())
    for path in candidates:
        if path.is_symlink():
            _quarantine(path, "Symbolic links are not accepted in the invoice inbox.", None, path.lstat().st_size)
    candidates = [
        candidate for candidate in candidates
        if not candidate.is_symlink()
        and not candidate.name.startswith(".")
        and not candidate.name.lower().endswith(".part")
    ]
    if candidates:
        _scan_offset %= len(candidates)
        candidates = candidates[_scan_offset:] + candidates[:_scan_offset]
        _scan_offset = (_scan_offset + limit) % len(candidates)
    candidates = candidates[:limit]
    for path in candidates:
        try:
            result = ingest_file(path)
        except OSError:
            logger.error("Could not ingest an inbox file (OSError).")
            continue
        counts[result] = counts.get(result, 0) + 1
    return counts
