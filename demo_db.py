from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from pipeline.db import (AuditLog, Invoice, InvoiceLine, Supplier, engine,
                         init_db, log)

init_db()
with Session(engine) as s:
    supplier = s.scalar(select(Supplier).where(Supplier.gstin == "27ABCDE1234F1Z5"))
    if supplier is None:
        supplier = Supplier(name="Acme Traders", gstin="27ABCDE1234F1Z5")
        s.add(supplier)
        s.flush()

    if not s.scalar(select(Invoice).where(Invoice.invoice_no == "DEMO-001")):
        s.add(Invoice(
            supplier_id=supplier.id, invoice_no="DEMO-001",
            invoice_date=date(2026, 1, 15), subtotal=1000, tax=180, total=1180,
            source_file="demo.pdf",
            lines=[InvoiceLine(description="Widget", qty=10, rate=100,
                               amount=1000, gst_rate=18)],
        ))
        log(s, "demo.pdf", "demo", "inserted DEMO-001")
    s.commit()

    for inv in s.scalars(select(Invoice)):
        print(inv.invoice_no, inv.total, [l.description for l in inv.lines])
    print("suppliers:", s.query(Supplier).count(),
          "audit rows:", s.query(AuditLog).count())
