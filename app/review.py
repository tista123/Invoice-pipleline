import json
import logging
from pathlib import Path

import pypdfium2 as pdfium
import streamlit as st
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from pipeline.db import (
    IntakeError, ProcessingJob, ReviewQueue, SchemaMismatchError, engine, init_db,
)
from pipeline.review import ReviewUnavailable, ReviewValidationError, resolve_review
from pipeline.schema import Invoice


logger = logging.getLogger(__name__)
INVOICE_DIR = (Path(__file__).resolve().parent.parent / "data" / "invoices").resolve()


def preview_path(source_file: str) -> Path:
    path = Path(source_file)
    if not path.is_absolute():
        root_relative = (INVOICE_DIR.parent.parent / path).resolve()
        path = root_relative if root_relative.is_relative_to(INVOICE_DIR) else (
            INVOICE_DIR / path
        ).resolve()
    else:
        path = path.resolve()
    if not path.is_relative_to(INVOICE_DIR):
        raise ValueError("The source file is outside the invoice directory.")
    return path


st.set_page_config(page_title="Invoice review", layout="wide")
st.title("Invoice review")
reviewer = st.sidebar.text_input("Your name").strip()

try:
    init_db()
    with Session(engine) as session:
        pending_count = session.scalar(
            select(func.count()).select_from(ReviewQueue).where(
                ReviewQueue.status == "pending"
            )
        ) or 0
        job_counts = dict(session.execute(
            select(ProcessingJob.status, func.count(ProcessingJob.id))
            .group_by(ProcessingJob.status)
        ).all())
        page_size = 50
        page_count = max(1, (pending_count + page_size - 1) // page_size)
        page = st.sidebar.number_input(
            "Queue page",
            min_value=1,
            max_value=page_count,
            value=1,
            step=1,
        )
        pending = session.scalars(
            select(ReviewQueue)
            .where(ReviewQueue.status == "pending")
            .order_by(ReviewQueue.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        intake_failures = session.scalars(
            select(IntakeError).order_by(IntakeError.id.desc()).limit(20)
        ).all()
except SchemaMismatchError as exc:
    st.error(str(exc))
    st.stop()
except SQLAlchemyError:
    logger.exception("Could not load the review queue")
    st.error("Could not load the review queue. Check the database connection and application logs.")
    st.stop()

st.sidebar.write(f"{pending_count} invoices waiting")
job_statuses = ("pending", "processing", "review", "accepted", "rejected", "failed")
st.sidebar.caption(
    "Processing jobs: "
    + ", ".join(f"{status} {job_counts.get(status, 0)}" for status in job_statuses)
)
if intake_failures:
    with st.sidebar.expander(f"Rejected intake files ({len(intake_failures)} recent)"):
        for failure in intake_failures:
            st.caption(f"{failure.original_name}: {failure.detail}")
if pending_count > page_size:
    st.sidebar.caption(f"Showing page {page} of {page_count}.")
if "review_message" in st.session_state:
    st.success(st.session_state.pop("review_message"))
if not pending:
    st.success("Nothing to review.")
    st.stop()

item = st.sidebar.selectbox(
    "Invoice", pending, format_func=lambda row: f"{row.source_file} (#{row.id})"
)
left, right = st.columns(2)

with left:
    st.subheader("Source document")
    try:
        path = preview_path(item.source_file)
        if not path.is_file():
            st.warning("Source file not found in data/invoices.")
        elif path.suffix.lower() == ".pdf":
            with pdfium.PdfDocument(str(path)) as document:
                if len(document) == 0:
                    st.warning("The PDF has no pages.")
                else:
                    st.image(document[0].render(scale=2).to_pil(), width="stretch")
                    if len(document) > 1:
                        st.caption("Showing the first page.")
        else:
            st.image(str(path), width="stretch")
    except (ValueError, OSError, pdfium.PdfiumError) as exc:
        st.warning(f"Could not preview source document: {exc}")

with right:
    st.subheader("Review extracted fields")
    try:
        issues = json.loads(item.issues)
        if not isinstance(issues, list) or not all(isinstance(issue, str) for issue in issues):
            raise ValueError("Issues must be a list of strings.")
        for issue in issues:
            st.error(issue)
    except (ValueError, TypeError) as exc:
        st.error(f"Could not read review issues: {exc}")
        st.code(item.issues)

    try:
        extracted = json.dumps(json.loads(item.extracted_json), indent=2)
    except (ValueError, TypeError):
        st.warning("Extracted data is not valid JSON. Correct it before approving.")
        extracted = item.extracted_json
    edited = st.text_area(
        "Extracted fields (edit before approving)",
        extracted,
        height=480,
        key=f"extracted_{item.id}",
    )
    approve_col, reject_col = st.columns(2)
    approve = approve_col.button("Approve", type="primary", disabled=not reviewer)
    reject = reject_col.button("Reject", disabled=not reviewer)
    if not reviewer:
        st.caption("Enter your name to approve or reject.")

    if approve or reject:
        try:
            invoice = Invoice.model_validate_json(edited) if approve else None
            with Session(engine) as session, session.begin():
                resolve_review(session, item.id, reviewer, invoice)
                session.flush()
        except ValidationError as exc:
            st.error(f"Correct the extracted fields before approving:\n\n{exc}")
        except ReviewValidationError as exc:
            st.error("Correct the extracted fields before approving.")
            for issue in exc.issues:
                st.warning(issue)
        except (ReviewUnavailable, ValueError) as exc:
            st.error(str(exc))
        except IntegrityError:
            logger.error("Review action failed (IntegrityError).")
            st.error(
                "The invoice could not be saved because of a database constraint. "
                "Check for an existing invoice with the same supplier and invoice number."
            )
        except SQLAlchemyError:
            logger.error("Review action failed (SQLAlchemyError).")
            st.error("The review could not be saved. Check the database connection and application logs.")
        else:
            st.session_state["review_message"] = (
                "Invoice approved and saved." if approve else "Invoice rejected."
            )
            st.rerun()
