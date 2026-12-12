import argparse
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from openai import APIConnectionError, APITimeoutError, RateLimitError
from pydantic import ValidationError
from sqlalchemy import and_, desc, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from pipeline.config import (
    AMOUNT_TOLERANCE,
    AUTO_ACCEPT_ENABLED,
    DATA_DIR,
    INBOX_DIR,
    JOB_LEASE_SECONDS,
    LLM_MODEL,
    MAX_PROCESSING_ATTEMPTS,
    RETRY_BASE_SECONDS,
    WATCH_POLL_SECONDS,
)
from pipeline.db import (
    Document, Invoice, ProcessingAttempt, ProcessingJob, Supplier,
    engine, get_or_create_supplier, init_db, log, queue_for_review, save_invoice,
)
from pipeline.extract import extract_text
from pipeline.intake import scan_inbox
from pipeline.llm import ExtractionServiceError, extract_invoice_json
from pipeline.schema import Invoice as InvoiceData
from pipeline.validation import validate_invoice


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobClaim:
    job_id: int
    attempt_id: int
    attempt_number: int
    lease_token: str
    document_path: Path
    source_file: str


class LeaseLostError(RuntimeError):
    pass


def _review_source(document: Document) -> str:
    return Path(document.stored_path).relative_to("invoices").as_posix()


def _failure_review(session: Session, job: ProcessingJob, document: Document, detail: str) -> None:
    item = queue_for_review(
        session,
        "{}",
        [detail],
        _review_source(document),
    )
    session.flush()
    job.review_id = item.id
    job.status = "review"
    job.lease_token = None
    job.lease_expires_at = None
    job.last_error = detail
    log(session, item.source_file, "processing_review", detail)


def claim_job() -> JobClaim | None:
    now = datetime.now(timezone.utc)
    with Session(engine) as session, session.begin():
        while True:
            statement = (
                select(ProcessingJob, Document)
                .join(Document, Document.id == ProcessingJob.document_id)
                .where(
                    or_(
                        and_(
                            ProcessingJob.status == "pending",
                            ProcessingJob.available_at <= now,
                        ),
                        and_(
                            ProcessingJob.status == "processing",
                            ProcessingJob.lease_expires_at < now,
                        ),
                    )
                )
                .order_by(ProcessingJob.available_at, ProcessingJob.id)
                .limit(1)
                .with_for_update(skip_locked=True, of=ProcessingJob)
            )
            result = session.execute(statement).first()
            if result is None:
                return None
            job, document = result
            if job.status == "processing":
                previous = session.scalar(
                    select(ProcessingAttempt)
                    .where(ProcessingAttempt.job_id == job.id)
                    .order_by(desc(ProcessingAttempt.attempt_number))
                    .limit(1)
                )
                if previous is not None and previous.status == "running":
                    previous.status = "failed"
                    previous.finished_at = now
                    previous.error_detail = "Worker lease expired before completion."
                if job.attempt_count >= MAX_PROCESSING_ATTEMPTS:
                    _failure_review(
                        session,
                        job,
                        document,
                        "Worker lease expired after the maximum processing attempts.",
                    )
                    continue

            stored_path = (DATA_DIR / document.stored_path).resolve()
            if not stored_path.is_relative_to(DATA_DIR.resolve()):
                _failure_review(session, job, document, "Stored document path is invalid.")
                continue

            token = uuid.uuid4().hex
            attempt_number = job.attempt_count + 1
            job.status = "processing"
            job.attempt_count = attempt_number
            job.lease_token = token
            job.lease_expires_at = now + timedelta(seconds=JOB_LEASE_SECONDS)
            attempt = ProcessingAttempt(
                job_id=job.id,
                attempt_number=attempt_number,
                status="running",
                started_at=now,
                extractor_version="pipeline-1",
                model_name=LLM_MODEL,
            )
            session.add(attempt)
            session.flush()
            return JobClaim(
                job_id=job.id,
                attempt_id=attempt.id,
                attempt_number=attempt_number,
                lease_token=token,
                document_path=stored_path,
                source_file=_review_source(document),
            )


def _heartbeat(claim: JobClaim, stop: threading.Event) -> None:
    interval = max(1.0, JOB_LEASE_SECONDS / 3)
    while not stop.wait(interval):
        try:
            with Session(engine) as session, session.begin():
                result = session.execute(
                    update(ProcessingJob)
                    .where(
                        ProcessingJob.id == claim.job_id,
                        ProcessingJob.status == "processing",
                        ProcessingJob.lease_token == claim.lease_token,
                    )
                    .values(lease_expires_at=datetime.now(timezone.utc) + timedelta(
                        seconds=JOB_LEASE_SECONDS
                    ))
                )
                if result.rowcount != 1:
                    return
        except SQLAlchemyError:
            logger.error("Could not renew a processing lease (SQLAlchemyError).")


def _start_heartbeat(claim: JobClaim) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()
    thread = threading.Thread(target=_heartbeat, args=(claim, stop), daemon=True)
    thread.start()
    return stop, thread


def _queue_result(
    session: Session,
    job: ProcessingJob,
    document: Document,
    attempt: ProcessingAttempt,
    extracted_text: str,
    raw_output: str,
    invoice: InvoiceData | None,
    issues: list[str],
    force_review: bool = False,
) -> None:
    attempt.status = "succeeded"
    attempt.finished_at = datetime.now(timezone.utc)
    attempt.extracted_text = extracted_text
    attempt.raw_output = raw_output
    tolerance = AMOUNT_TOLERANCE if AMOUNT_TOLERANCE is not None else Decimal("0")
    if invoice is not None:
        issues.extend(validate_invoice(invoice, tolerance))
        existing_supplier = session.scalar(select(Supplier).where(
            Supplier.gstin == invoice.supplier_gstin
        ))
        if existing_supplier is not None:
            existing_invoice = session.scalar(
                select(Invoice.id).where(
                    Invoice.supplier_id == existing_supplier.id,
                    Invoice.invoice_no == invoice.invoice_no,
                )
            )
            if existing_invoice is not None:
                issues.append(
                    "An invoice with this supplier GSTIN and invoice number already exists."
                )

    if not AUTO_ACCEPT_ENABLED:
        issues.append("Automatic acceptance is disabled.")
    elif AMOUNT_TOLERANCE is None:
        issues.append("Automatic acceptance requires AMOUNT_TOLERANCE to be configured.")
    if invoice is not None and invoice.buyer_gstin is None:
        issues.append("Buyer GSTIN is required for automatic GST place-of-supply checks.")

    attempt.validation_issues = json.dumps(issues)
    if invoice is not None and not issues and not force_review:
        supplier = get_or_create_supplier(
            session, invoice.supplier_name, invoice.supplier_gstin
        )
        saved = save_invoice(session, invoice, supplier.id, document.stored_path)
        session.flush()
        job.invoice_id = saved.id
        job.status = "accepted"
        log(session, document.stored_path, "auto_accepted", f"invoice {invoice.invoice_no}")
    else:
        item = queue_for_review(session, raw_output, issues, _review_source(document))
        session.flush()
        job.review_id = item.id
        job.status = "review"
        log(session, item.source_file, "queued", "; ".join(issues))
    job.lease_token = None
    job.lease_expires_at = None
    job.last_error = None


def _finish_result(
    claim: JobClaim,
    extracted_text: str,
    raw_output: str,
    invoice: InvoiceData | None,
    issues: list[str],
    force_review: bool = False,
) -> None:
    with Session(engine) as session, session.begin():
        job = session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.id == claim.job_id)
            .with_for_update()
        )
        if (
            job is None
            or job.status != "processing"
            or job.lease_token != claim.lease_token
        ):
            raise LeaseLostError(f"Processing lease was lost for job {claim.job_id}.")
        document = session.get(Document, job.document_id)
        attempt = session.get(ProcessingAttempt, claim.attempt_id)
        if document is None or attempt is None:
            raise RuntimeError("Processing job has missing document or attempt metadata.")
        _queue_result(
            session, job, document, attempt, extracted_text, raw_output,
            invoice, issues, force_review,
        )


def _record_failure(claim: JobClaim, exc: Exception, transient: bool) -> None:
    detail = type(exc).__name__
    now = datetime.now(timezone.utc)
    with Session(engine) as session, session.begin():
        job = session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.id == claim.job_id)
            .with_for_update()
        )
        if (
            job is None
            or job.status != "processing"
            or job.lease_token != claim.lease_token
        ):
            raise LeaseLostError(f"Processing lease was lost for job {claim.job_id}.")
        document = session.get(Document, job.document_id)
        attempt = session.get(ProcessingAttempt, claim.attempt_id)
        if document is None or attempt is None:
            raise RuntimeError("Processing job has missing document or attempt metadata.")
        attempt.status = "failed"
        attempt.finished_at = now
        attempt.error_detail = detail
        job.last_error = detail
        job.lease_token = None
        job.lease_expires_at = None
        if transient and job.attempt_count < MAX_PROCESSING_ATTEMPTS:
            delay = RETRY_BASE_SECONDS * (2 ** (job.attempt_count - 1))
            job.status = "pending"
            job.available_at = now + timedelta(seconds=delay)
            log(session, document.stored_path, "retry_scheduled", detail)
        else:
            reason = (
                f"Temporary failures exhausted the maximum processing attempts "
                f"({job.attempt_count}): {detail}."
                if transient
                else f"Processing needs manual review after {job.attempt_count} attempt(s): {detail}."
            )
            _failure_review(session, job, document, reason)


def process_next_job() -> bool:
    claim = claim_job()
    if claim is None:
        return False
    stop, thread = _start_heartbeat(claim)
    extracted_text = ""
    raw_output = ""
    try:
        try:
            extracted_text = extract_text(claim.document_path)
            raw_output = extract_invoice_json(extracted_text)
        except (ExtractionServiceError, APIConnectionError, APITimeoutError, RateLimitError, OSError) as exc:
            _record_failure(claim, exc, transient=True)
            return True
        except Exception as exc:
            logger.error("Invoice processing failed (%s).", type(exc).__name__)
            _record_failure(claim, exc, transient=False)
            return True

        try:
            invoice = InvoiceData.model_validate_json(raw_output)
        except ValidationError as exc:
            details = [
                f"{'.'.join(str(part) for part in error['loc']) or 'invoice'}: {error['msg']}"
                for error in exc.errors()
            ]
            issues = ["Extracted data needs correction.", *details]
            _finish_result(claim, extracted_text, raw_output, None, issues)
            return True

        try:
            _finish_result(claim, extracted_text, raw_output, invoice, [])
        except IntegrityError:
            _finish_result(
                claim,
                extracted_text,
                raw_output,
                invoice,
                ["A database uniqueness conflict occurred; verify this invoice before accepting it."],
                force_review=True,
            )
        return True
    finally:
        stop.set()
        thread.join(timeout=2)


def run_once() -> dict[str, int | bool]:
    intake = scan_inbox()
    processed = process_next_job()
    return {**intake, "processed": processed}


def run_worker() -> None:
    init_db()
    for directory in (INBOX_DIR,):
        directory.mkdir(parents=True, exist_ok=True)
    logger.info("Invoice worker started; polling %s", INBOX_DIR)
    while True:
        result = run_once()
        if result["ingested"] or result["processed"] or result["rejected"]:
            logger.info("Worker cycle: %s", result)
        if not result["processed"]:
            time.sleep(WATCH_POLL_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Watch the invoice inbox and process invoices.")
    parser.add_argument("--once", action="store_true", help="ingest files and process at most one job")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    init_db()
    if args.once:
        logger.info("Worker cycle: %s", run_once())
    else:
        run_worker()


if __name__ == "__main__":
    main()
