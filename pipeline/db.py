import json
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint, DDL, DateTime, ForeignKey, Index, Numeric, String, Text,
    UniqueConstraint, create_engine, event, inspect, select, text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

from pipeline.config import DATABASE_URL

engine = create_engine(DATABASE_URL)


class Base(DeclarativeBase):
    pass


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    gstin: Mapped[str] = mapped_column(String(15), unique=True)


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (UniqueConstraint("supplier_id", "invoice_no"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    invoice_no: Mapped[str] = mapped_column(String(50))
    invoice_date: Mapped[date]
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    tax: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    buyer_gstin: Mapped[str | None] = mapped_column(String(15))
    cgst: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    sgst: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    igst: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    source_file: Mapped[str] = mapped_column(String(300))
    lines: Mapped[list["InvoiceLine"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id"))
    description: Mapped[str] = mapped_column(String(300))
    qty: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    rate: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    gst_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    invoice: Mapped["Invoice"] = relationship(back_populates="lines")


class ReviewQueue(Base):
    __tablename__ = "review_queue"
    __table_args__ = (Index("ix_review_queue_status_id", "status", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    source_file: Mapped[str] = mapped_column(String(300))
    extracted_json: Mapped[str] = mapped_column(Text)
    issues: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="pending")


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))
    source_file: Mapped[str] = mapped_column(String(300))
    step: Mapped[str] = mapped_column(String(50))
    detail: Mapped[str] = mapped_column(Text, default="")


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    original_name: Mapped[str] = mapped_column(String(300))
    stored_path: Mapped[str] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    __table_args__ = (CheckConstraint("size_bytes >= 0", name="ck_documents_size"),)


class IntakeError(Base):
    __tablename__ = "intake_errors"
    id: Mapped[int] = mapped_column(primary_key=True)
    original_name: Mapped[str] = mapped_column(String(300))
    sha256: Mapped[str | None] = mapped_column(String(64), unique=True)
    size_bytes: Mapped[int | None]
    stored_path: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), unique=True)
    review_id: Mapped[int | None] = mapped_column(ForeignKey("review_queue.id"), unique=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempt_count: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'review', 'accepted', 'rejected', 'failed')",
            name="ck_processing_jobs_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_processing_jobs_attempt_count"),
        Index("ix_processing_jobs_status_available", "status", "available_at"),
        Index("ix_processing_jobs_status_lease", "status", "lease_expires_at"),
    )


class ProcessingAttempt(Base):
    __tablename__ = "processing_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("processing_jobs.id"))
    attempt_number: Mapped[int]
    status: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    extractor_version: Mapped[str | None] = mapped_column(String(100))
    model_name: Mapped[str | None] = mapped_column(String(200))
    extracted_text: Mapped[str | None] = mapped_column(Text)
    raw_output: Mapped[str | None] = mapped_column(Text)
    validation_issues: Mapped[str | None] = mapped_column(Text)
    error_detail: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number", name="uq_processing_attempts_number"),
        CheckConstraint("attempt_number > 0", name="ck_processing_attempts_number"),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name="ck_processing_attempts_status",
        ),
        Index("ix_processing_attempts_job_attempt", "job_id", "attempt_number"),
    )


class ReviewEvent(Base):
    __tablename__ = "review_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    review_id: Mapped[int] = mapped_column(ForeignKey("review_queue.id"))
    action: Mapped[str] = mapped_column(String(20))
    reviewer: Mapped[str] = mapped_column(Text)
    before_json: Mapped[str] = mapped_column(Text)
    after_json: Mapped[str] = mapped_column(Text)
    issues: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    __table_args__ = (
        CheckConstraint("action IN ('approved', 'rejected')", name="ck_review_events_action"),
        Index("ix_review_events_review_id", "review_id", "id"),
    )


event.listen(
    ReviewEvent.__table__, "after_create",
    DDL("""
        CREATE FUNCTION prevent_review_event_mutation() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'Review events cannot be updated or deleted';
        END;
        $$ LANGUAGE plpgsql
    """).execute_if(dialect="postgresql"),
)
event.listen(
    ReviewEvent.__table__, "after_create",
    DDL("""
        CREATE TRIGGER review_events_immutable
        BEFORE UPDATE OR DELETE ON review_events
        FOR EACH ROW EXECUTE FUNCTION prevent_review_event_mutation()
    """).execute_if(dialect="postgresql"),
)
for operation in ("UPDATE", "DELETE"):
    event.listen(
        ReviewEvent.__table__, "after_create",
        DDL(f"""
            CREATE TRIGGER review_events_no_{operation.lower()}
            BEFORE {operation} ON review_events
            BEGIN
                SELECT RAISE(ABORT, 'Review events cannot be updated or deleted');
            END
        """).execute_if(dialect="sqlite"),
    )


class SchemaMismatchError(RuntimeError):
    pass


def check_review_event_triggers(connection):
    if connection.dialect.name == "postgresql":
        required = {"review_events_immutable"}
        statement = text("""
            SELECT tgname FROM pg_trigger
            WHERE tgrelid = to_regclass('review_events') AND NOT tgisinternal
        """)
    elif connection.dialect.name == "sqlite":
        required = {"review_events_no_update", "review_events_no_delete"}
        statement = text("""
            SELECT name FROM sqlite_master
            WHERE type = 'trigger' AND tbl_name = 'review_events'
        """)
    else:
        raise SchemaMismatchError("Only PostgreSQL and SQLite are supported.")
    if not required.issubset(set(connection.scalars(statement))):
        raise SchemaMismatchError(
            "Review history protections are missing. Configure a fresh database; "
            "the existing database was not changed."
        )


def init_db():
    with engine.begin() as connection:
        if connection.dialect.name not in {"postgresql", "sqlite"}:
            raise SchemaMismatchError("Only PostgreSQL and SQLite are supported.")
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(527641583209)"))
        inspector = inspect(connection)
        present = set(inspector.get_table_names())
        for table in Base.metadata.sorted_tables:
            if table.name in present:
                existing = {column["name"] for column in inspector.get_columns(table.name)}
                missing = set(table.columns.keys()) - existing
                if missing:
                    names = ", ".join(sorted(missing))
                    raise SchemaMismatchError(
                        f"Database table {table.name} is missing columns: {names}. "
                        "Configure a fresh database; the existing database was not changed."
                    )
        if "review_events" in present:
            check_review_event_triggers(connection)
        Base.metadata.create_all(connection)
        check_review_event_triggers(connection)


def log(session: Session, source_file: str, step: str, detail: str = ""):
    session.add(AuditLog(source_file=source_file, step=step, detail=detail))


def get_or_create_supplier(session: Session, name: str, gstin: str) -> Supplier:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        statement = pg_insert(Supplier).values(name=name, gstin=gstin)
    elif dialect == "sqlite":
        statement = sqlite_insert(Supplier).values(name=name, gstin=gstin)
    else:
        raise SchemaMismatchError("Only PostgreSQL and SQLite are supported.")
    session.execute(statement.on_conflict_do_nothing(index_elements=[Supplier.gstin]))
    supplier = session.scalar(select(Supplier).where(Supplier.gstin == gstin))
    if supplier is None:
        raise RuntimeError("Supplier could not be created or loaded.")
    return supplier


def save_invoice(session: Session, inv, supplier_id: int, source_file: str) -> Invoice:
    row = Invoice(
        supplier_id=supplier_id,
        invoice_no=inv.invoice_no,
        invoice_date=inv.invoice_date,
        subtotal=inv.subtotal,
        tax=inv.tax,
        total=inv.total,
        buyer_gstin=inv.buyer_gstin,
        cgst=inv.cgst,
        sgst=inv.sgst,
        igst=inv.igst,
        source_file=source_file,
        lines=[InvoiceLine(**line.model_dump()) for line in inv.lines],
    )
    session.add(row)
    log(session, source_file, "saved", f"invoice {inv.invoice_no}")
    return row


def queue_for_review(
    session: Session, inv, issues: list[str], source_file: str
) -> ReviewQueue:
    extracted_json = inv.model_dump_json() if hasattr(inv, "model_dump_json") else str(inv)
    item = ReviewQueue(
        source_file=source_file,
        extracted_json=extracted_json,
        issues=json.dumps(issues),
    )
    session.add(item)
    log(session, source_file, "queued", "; ".join(issues))
    return item
