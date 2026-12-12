import json
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.db import (
    Base, Document, IntakeError, Invoice, InvoiceLine, ProcessingAttempt,
    ProcessingJob, ReviewEvent, ReviewQueue, Supplier,
)
from pipeline.intake import scan_inbox
from pipeline.llm import ExtractionServiceError
from pipeline.review import resolve_review
from pipeline.schema import Invoice as InvoiceData
from pipeline.worker import process_next_job


INVOICE = {
    "invoice_no": "INV-TEST-1",
    "invoice_date": "2026-01-15",
    "supplier_name": "Acme Traders",
    "supplier_gstin": "27ABCDE1234F1Z5",
    "buyer_gstin": "27PQRST6789K1Z2",
    "lines": [
        {"description": "Widget", "qty": 2, "rate": 50, "amount": 100, "gst_rate": 18}
    ],
    "subtotal": 100,
    "cgst": 9,
    "sgst": 9,
    "igst": 0,
    "total": 118,
}


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.inbox = self.data / "inbox"
        self.archive = self.data / "invoices"
        self.rejected = self.data / "rejected"
        self.duplicates = self.data / "duplicates"
        for directory in (self.inbox, self.archive, self.rejected, self.duplicates):
            directory.mkdir(parents=True)
        self.db_path = self.root / "worker.db"
        from sqlalchemy import create_engine

        self.engine = create_engine(f"sqlite:///{self.db_path.as_posix()}")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with ExitStack() as stack:
            stack.enter_context(patch("pipeline.db.engine", self.engine))
            stack.enter_context(patch("pipeline.intake.engine", self.engine))
            stack.enter_context(patch("pipeline.worker.engine", self.engine))
            stack.enter_context(patch("pipeline.intake.INBOX_DIR", self.inbox))
            stack.enter_context(patch("pipeline.intake.INVOICE_DIR", self.archive))
            stack.enter_context(patch("pipeline.intake.REJECTED_DIR", self.rejected))
            stack.enter_context(patch("pipeline.intake.DUPLICATE_DIR", self.duplicates))
            stack.enter_context(patch("pipeline.worker.DATA_DIR", self.data))
            stack.enter_context(patch("pipeline.worker.MAX_PROCESSING_ATTEMPTS", 2))
            self.patches = stack.pop_all()
        self.addCleanup(self.patches.close)

    def write_pdf(self, path: Path, text: str = "TAX INVOICE") -> None:
        pdf = canvas.Canvas(str(path), pagesize=(300, 400))
        pdf.drawString(40, 350, text)
        pdf.save()

    def ingest(self, name: str = "invoice.pdf") -> Path:
        self.write_pdf(self.inbox / name)
        result = scan_inbox()
        self.assertEqual(result["ingested"], 1)
        self.assertFalse((self.inbox / name).exists())
        with Session(self.engine) as session:
            document = session.scalar(select(Document))
            return self.data / document.stored_path

    def test_scans_and_archives_once_then_routes_valid_invoice_to_review(self):
        self.ingest()
        self.assertEqual(scan_inbox()["ingested"], 0)
        raw = InvoiceData.model_validate(INVOICE).model_dump_json()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", return_value=raw),
            patch("pipeline.worker.AUTO_ACCEPT_ENABLED", False),
        ):
            self.assertTrue(process_next_job())
            self.assertFalse(process_next_job())
        with Session(self.engine) as session:
            job = session.scalar(select(ProcessingJob))
            attempt = session.scalar(select(ProcessingAttempt))
            review = session.scalar(select(ReviewQueue))
            self.assertEqual(job.status, "review")
            self.assertEqual(job.review_id, review.id)
            self.assertEqual(attempt.status, "succeeded")
            self.assertEqual(attempt.extracted_text, "invoice text")
            self.assertEqual(json.loads(attempt.validation_issues), ["Automatic acceptance is disabled."])
            self.assertEqual(json.loads(review.extracted_json)["invoice_no"], "INV-TEST-1")
            self.assertTrue((self.archive / review.source_file).is_file())
            review_id = review.id
        with Session(self.engine) as session, session.begin():
            resolve_review(session, review_id, "Reviewer", InvoiceData.model_validate(INVOICE))
        with Session(self.engine) as session:
            job = session.scalar(select(ProcessingJob))
            self.assertEqual(job.status, "accepted")
            self.assertIsNotNone(job.invoice_id)
            self.assertEqual(session.scalar(select(ReviewEvent)).reviewer, "Reviewer")

    def test_autoaccepts_only_invoice_passing_decimal_and_gst_checks(self):
        self.ingest()
        raw = InvoiceData.model_validate(INVOICE).model_dump_json()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", return_value=raw),
            patch("pipeline.worker.AUTO_ACCEPT_ENABLED", True),
            patch("pipeline.worker.AMOUNT_TOLERANCE", Decimal("0.00")),
        ):
            self.assertTrue(process_next_job())
        with Session(self.engine) as session:
            job = session.scalar(select(ProcessingJob))
            invoice = session.scalar(select(Invoice))
            self.assertEqual(job.status, "accepted")
            self.assertEqual(job.invoice_id, invoice.id)
            self.assertEqual(invoice.tax, Decimal("18.00"))
            self.assertEqual(invoice.cgst, Decimal("9.00"))
            self.assertIsNone(session.scalar(select(ReviewQueue)))

    def test_arithmetic_errors_are_reviewed_not_autoaccepted(self):
        self.ingest()
        invalid_math = {**INVOICE, "total": 119}
        raw = InvoiceData.model_validate(invalid_math).model_dump_json()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", return_value=raw),
            patch("pipeline.worker.AUTO_ACCEPT_ENABLED", True),
            patch("pipeline.worker.AMOUNT_TOLERANCE", Decimal("0.00")),
        ):
            self.assertTrue(process_next_job())
        with Session(self.engine) as session:
            self.assertEqual(session.scalar(select(ProcessingJob)).status, "review")
            issues = json.loads(session.scalar(select(ReviewQueue)).issues)
            self.assertTrue(any("Invoice total" in issue for issue in issues))
            self.assertIsNone(session.scalar(select(Invoice)))

    def test_existing_supplier_invoice_number_is_sent_to_review(self):
        self.ingest()
        with Session(self.engine) as session, session.begin():
            supplier = Supplier(name="Acme Traders", gstin=INVOICE["supplier_gstin"])
            session.add(supplier)
            session.flush()
            session.add(Invoice(
                supplier_id=supplier.id,
                invoice_no=INVOICE["invoice_no"],
                invoice_date=InvoiceData.model_validate(INVOICE).invoice_date,
                subtotal=100,
                tax=18,
                total=118,
                source_file="existing.pdf",
                lines=[InvoiceLine(
                    description="Widget", qty=2, rate=50, amount=100, gst_rate=18
                )],
            ))
        raw = InvoiceData.model_validate(INVOICE).model_dump_json()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", return_value=raw),
            patch("pipeline.worker.AUTO_ACCEPT_ENABLED", True),
            patch("pipeline.worker.AMOUNT_TOLERANCE", Decimal("0.00")),
        ):
            self.assertTrue(process_next_job())
        with Session(self.engine) as session:
            job = session.scalar(select(ProcessingJob))
            self.assertEqual(job.status, "review")
            self.assertIn("already exists", session.scalar(
                select(ReviewQueue).where(ReviewQueue.id == job.review_id)
            ).issues)
            self.assertEqual(len(session.scalars(select(Invoice)).all()), 1)

    def test_invalid_json_and_exhausted_transient_errors_go_to_review(self):
        self.ingest()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", return_value="{invalid"),
        ):
            self.assertTrue(process_next_job())
        with Session(self.engine) as session:
            job = session.scalar(select(ProcessingJob))
            self.assertEqual(job.status, "review")
            self.assertIn("invalid", session.scalar(select(ReviewQueue)).extracted_json)

        self.write_pdf(self.inbox / "retry.pdf")
        scan_inbox()
        with (
            patch("pipeline.worker.extract_text", return_value="invoice text"),
            patch("pipeline.worker.extract_invoice_json", side_effect=ExtractionServiceError("offline")),
            patch("pipeline.worker.RETRY_BASE_SECONDS", 0),
        ):
            self.assertTrue(process_next_job())
            self.assertTrue(process_next_job())
        with Session(self.engine) as session:
            retried = session.scalar(
                select(ProcessingJob).where(ProcessingJob.status == "review")
                .order_by(ProcessingJob.id.desc())
            )
            attempts = session.scalars(
                select(ProcessingAttempt).where(ProcessingAttempt.job_id == retried.id)
            ).all()
            self.assertEqual(retried.attempt_count, 2)
            self.assertEqual([attempt.status for attempt in attempts], ["failed", "failed"])
            self.assertIn("maximum processing attempts", session.scalar(
                select(ReviewQueue).where(ReviewQueue.id == retried.review_id)
            ).issues)

    def test_duplicate_file_content_is_preserved_but_not_queued_twice(self):
        original = self.ingest()
        stored_bytes = original.read_bytes()
        shutil.copyfile(original, self.inbox / "same-content.pdf")
        result = scan_inbox()
        self.assertEqual(result["duplicate"], 1)
        self.assertFalse((self.inbox / "same-content.pdf").exists())
        self.assertEqual(len(list(self.duplicates.iterdir())), 1)
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(ProcessingJob)).all()), 1)
        self.assertEqual(original.read_bytes(), stored_bytes)

    def test_same_name_duplicate_does_not_delete_archived_original(self):
        original = self.ingest("invoice.pdf")
        shutil.copyfile(original, self.inbox / "invoice.pdf")
        scan_inbox()
        self.assertTrue(original.exists())
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(ProcessingJob)).all()), 1)

    def test_bad_content_is_quarantined_and_recorded(self):
        (self.inbox / "not-a-pdf.pdf").write_text("not a PDF", encoding="utf-8")
        result = scan_inbox()
        self.assertEqual(result["rejected"], 1)
        self.assertEqual(len(list(self.rejected.iterdir())), 1)
        with Session(self.engine) as session:
            error = session.scalar(select(IntakeError))
            self.assertIn("do not match", error.detail)
            self.assertEqual(len(session.scalars(select(ProcessingJob)).all()), 0)

    def test_expired_lease_is_reclaimed_and_old_attempt_marked_failed(self):
        self.ingest()
        with Session(self.engine) as session, session.begin():
            job = session.scalar(select(ProcessingJob))
            job.status = "processing"
            job.attempt_count = 1
            job.lease_token = "expired"
            job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.add(ProcessingAttempt(
                job_id=job.id, attempt_number=1, status="running",
                started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
            ))
        with patch("pipeline.worker.engine", self.engine):
            from pipeline.worker import claim_job
            claim = claim_job()
        self.assertIsNotNone(claim)
        with Session(self.engine) as session:
            attempts = session.scalars(
                select(ProcessingAttempt).order_by(ProcessingAttempt.attempt_number)
            ).all()
            self.assertEqual(attempts[0].status, "failed")
            self.assertEqual(attempts[1].status, "running")
            self.assertEqual(attempts[1].attempt_number, 2)


if __name__ == "__main__":
    unittest.main()
