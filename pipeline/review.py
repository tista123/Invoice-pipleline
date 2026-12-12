from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.db import (
    Invoice as InvoiceRow, ProcessingJob, ReviewEvent, ReviewQueue, Supplier,
    get_or_create_supplier, log, save_invoice,
)
from pipeline.config import AMOUNT_TOLERANCE
from pipeline.schema import Invoice
from pipeline.validation import validate_invoice


class ReviewUnavailable(ValueError):
    pass


class ReviewValidationError(ValueError):
    def __init__(self, issues: list[str]):
        self.issues = issues
        super().__init__("Correct validation issues before approving: " + "; ".join(issues))


def resolve_review(
    session: Session,
    review_id: int,
    reviewer: str,
    invoice: Invoice | None = None,
) -> None:
    reviewer = reviewer.strip()
    if not reviewer:
        raise ValueError("Enter your name before reviewing an invoice.")

    item = session.scalar(
        select(ReviewQueue).where(ReviewQueue.id == review_id).with_for_update()
    )
    if item is None or item.status != "pending":
        raise ReviewUnavailable("This invoice is no longer pending. Refresh the queue.")

    if invoice is None:
        session.add(ReviewEvent(
            review_id=item.id, action="rejected", reviewer=reviewer,
            before_json=item.extracted_json, after_json=item.extracted_json, issues=item.issues,
        ))
        item.status = "rejected"
        job = session.scalar(select(ProcessingJob).where(ProcessingJob.review_id == item.id))
        if job is not None:
            job.status = "rejected"
        log(session, item.source_file, "rejected", f"Reviewer: {reviewer}")
        return

    if not invoice.supplier_name.strip() or not invoice.supplier_gstin.strip():
        raise ValueError("Supplier name and GSTIN are required.")
    if not invoice.invoice_no.strip():
        raise ValueError("Invoice number is required.")

    issues = validate_invoice(
        invoice,
        AMOUNT_TOLERANCE if AMOUNT_TOLERANCE is not None else Decimal("0"),
    )
    if issues:
        raise ReviewValidationError(issues)

    supplier = session.scalar(
        select(Supplier).where(Supplier.gstin == invoice.supplier_gstin)
    )
    if supplier is not None and session.scalar(
        select(InvoiceRow.id).where(
            InvoiceRow.supplier_id == supplier.id,
            InvoiceRow.invoice_no == invoice.invoice_no,
        )
    ) is not None:
        raise ValueError("An invoice with this supplier GSTIN and invoice number already exists.")

    supplier = supplier or get_or_create_supplier(
        session, invoice.supplier_name, invoice.supplier_gstin
    )

    saved_invoice = save_invoice(session, invoice, supplier.id, item.source_file)
    session.flush()
    session.add(ReviewEvent(
        review_id=item.id, action="approved", reviewer=reviewer,
        before_json=item.extracted_json, after_json=invoice.model_dump_json(), issues=item.issues,
    ))
    item.extracted_json = invoice.model_dump_json()
    item.status = "approved"
    log(session, item.source_file, "approved", f"Reviewer: {reviewer}")
    job = session.scalar(select(ProcessingJob).where(ProcessingJob.review_id == item.id))
    if job is not None:
        job.status = "accepted"
        job.invoice_id = saved_invoice.id
