import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from pipeline.db import (
    AuditLog, Base, Document, Invoice, ProcessingJob, ReviewEvent, ReviewQueue, Supplier,
)
from pipeline.review import ReviewUnavailable, ReviewValidationError, resolve_review
from pipeline.schema import Invoice as InvoiceData


INVOICE = {
    "invoice_no": "INV-1",
    "invoice_date": "2026-01-15",
    "supplier_name": "Acme",
    "supplier_gstin": "27ABCDE1234F1Z5",
    "buyer_gstin": "27PQRST6789K1Z2",
    "lines": [{"description": "Widget", "qty": 2, "rate": 50, "amount": 100, "gst_rate": 18}],
    "subtotal": 100,
    "cgst": 9,
    "sgst": 9,
    "igst": 0,
    "total": 118,
}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        database_path = Path(self.temp.name) / "review.db"
        self.engine = create_engine(f"sqlite:///{database_path.as_posix()}")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session, session.begin():
            item = ReviewQueue(
                source_file="missing.pdf",
                extracted_json=json.dumps(INVOICE),
                issues=json.dumps(["Check total"]),
            )
            session.add(item)
            session.flush()
            self.review_id = item.id

    def test_approval_saves_edits_and_cannot_repeat(self):
        invoice = InvoiceData.model_validate({**INVOICE, "invoice_no": "INV-EDIT"})
        with Session(self.engine) as session, session.begin():
            resolve_review(session, self.review_id, " Reviewer ", invoice)
        with Session(self.engine) as session:
            item = session.get(ReviewQueue, self.review_id)
            saved = session.scalar(select(Invoice))
            self.assertEqual(item.status, "approved")
            self.assertEqual(json.loads(item.extracted_json)["invoice_no"], "INV-EDIT")
            self.assertEqual(saved.total, 118)
            self.assertEqual(saved.invoice_no, "INV-EDIT")
            self.assertEqual(saved.cgst, 9)
            self.assertEqual(saved.lines[0].description, "Widget")
            self.assertEqual(session.scalar(select(Supplier)).gstin, INVOICE["supplier_gstin"])
            self.assertEqual(
                session.scalar(select(AuditLog).where(AuditLog.step == "approved")).detail,
                "Reviewer: Reviewer",
            )
            event = session.scalar(select(ReviewEvent))
            self.assertEqual(json.loads(event.before_json)["invoice_no"], "INV-1")
            self.assertEqual(json.loads(event.after_json)["invoice_no"], "INV-EDIT")
            with self.assertRaises(ReviewUnavailable):
                resolve_review(session, self.review_id, "Another", invoice)

    def test_rejection_does_not_save_invoice(self):
        with Session(self.engine) as session, session.begin():
            resolve_review(session, self.review_id, "Reviewer")
        with Session(self.engine) as session:
            self.assertEqual(session.get(ReviewQueue, self.review_id).status, "rejected")
            self.assertIsNone(session.scalar(select(Invoice)))
            self.assertEqual(session.scalar(select(AuditLog)).step, "rejected")
            self.assertEqual(session.scalar(select(ReviewEvent)).reviewer, "Reviewer")

    def test_duplicate_invoice_is_rejected_without_changing_review(self):
        invoice = InvoiceData.model_validate(INVOICE)
        with Session(self.engine) as session, session.begin():
            supplier = Supplier(name="Acme", gstin=invoice.supplier_gstin)
            session.add(supplier)
            session.flush()
            session.add(Invoice(
                supplier_id=supplier.id, invoice_no=invoice.invoice_no,
                invoice_date=invoice.invoice_date, subtotal=100, tax=18,
                total=118, source_file="existing.pdf",
            ))
        with self.assertRaisesRegex(ValueError, "already exists"):
            with Session(self.engine) as session, session.begin():
                resolve_review(session, self.review_id, "Reviewer", invoice)
                session.flush()
        with Session(self.engine) as session:
            self.assertEqual(session.get(ReviewQueue, self.review_id).status, "pending")
            self.assertIsNone(session.scalar(select(AuditLog)))
            self.assertIsNone(session.scalar(select(ReviewEvent)))

    def test_review_approval_blocks_unfixed_business_validation_issues(self):
        invoice = InvoiceData.model_validate({**INVOICE, "total": 119})
        with self.assertRaises(ReviewValidationError):
            with Session(self.engine) as session, session.begin():
                resolve_review(session, self.review_id, "Reviewer", invoice)
        with Session(self.engine) as session:
            self.assertEqual(session.get(ReviewQueue, self.review_id).status, "pending")
            self.assertIsNone(session.scalar(select(Invoice)))

    def test_streamlit_review_flow_and_invalid_json(self):
        app_path = Path(__file__).resolve().parent.parent / "app" / "review.py"
        with patch("pipeline.db.engine", self.engine):
            app = AppTest.from_file(str(app_path)).run()
            self.assertFalse(app.exception)
            self.assertIn("Check total", app.error[0].value)
            self.assertTrue(app.button[0].disabled)
            app.sidebar.text_input[0].set_value("Reviewer").run()
            app.text_area[0].set_value("{invalid")
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("Correct the extracted fields" in e.value for e in app.error))
            app.text_area[0].set_value(json.dumps({**INVOICE, "total": 119}))
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("Invoice total" in warning.value for warning in app.warning))
            with Session(self.engine) as session:
                self.assertEqual(session.get(ReviewQueue, self.review_id).status, "pending")
            app.text_area[0].set_value(json.dumps(INVOICE))
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("approved and saved" in s.value for s in app.success))
        with Session(self.engine) as session:
            self.assertEqual(session.get(ReviewQueue, self.review_id).status, "approved")

    def test_streamlit_shows_processing_job_counts(self):
        with Session(self.engine) as session, session.begin():
            for index, status in enumerate(("processing", "accepted")):
                document = Document(
                    sha256=f"{index + 1}" * 64,
                    original_name=f"{index}.pdf",
                    stored_path=f"invoices/{index}.pdf",
                    media_type="application/pdf",
                    size_bytes=1,
                )
                session.add(document)
                session.flush()
                session.add(ProcessingJob(document_id=document.id, status=status))
        app_path = Path(__file__).resolve().parent.parent / "app" / "review.py"
        with patch("pipeline.db.engine", self.engine):
            app = AppTest.from_file(str(app_path)).run()
            self.assertFalse(app.exception)
            self.assertTrue(any(
                "Processing jobs: pending 0, processing 1, review 0, accepted 1"
                in caption.value
                for caption in app.get("caption")
            ))

    def test_streamlit_rejects_without_parsing_invoice_or_previewing_outside_files(self):
        with Session(self.engine) as session, session.begin():
            item = session.get(ReviewQueue, self.review_id)
            item.source_file = "..\\..\\README.md"
            item.extracted_json = "{invalid"
        app_path = Path(__file__).resolve().parent.parent / "app" / "review.py"
        with patch("pipeline.db.engine", self.engine):
            app = AppTest.from_file(str(app_path)).run()
            self.assertFalse(app.exception)
            self.assertTrue(any("outside the invoice directory" in w.value for w in app.warning))
            app.sidebar.text_input[0].set_value("Reviewer").run()
            app.button[1].click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any("rejected" in s.value for s in app.success))
        with Session(self.engine) as session:
            self.assertEqual(session.get(ReviewQueue, self.review_id).status, "rejected")

    def test_streamlit_previews_sample_pdf(self):
        with Session(self.engine) as session, session.begin():
            session.get(ReviewQueue, self.review_id).source_file = "sample.pdf"
        app_path = Path(__file__).resolve().parent.parent / "app" / "review.py"
        with patch("pipeline.db.engine", self.engine):
            app = AppTest.from_file(str(app_path)).run(timeout=20)
            self.assertFalse(app.exception)
            self.assertFalse(app.warning)


if __name__ == "__main__":
    unittest.main()
