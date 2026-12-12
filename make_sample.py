from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

Path("data/invoices").mkdir(parents=True, exist_ok=True)
c = canvas.Canvas("data/invoices/sample.pdf", pagesize=A4)
y = 800
for line in [
    "TAX INVOICE",
    "Acme Traders   GSTIN: 27ABCDE1234F1Z5",
    "Invoice No: INV-102     Date: 05/03/2026",
    "Buyer GSTIN: 27PQRST6789K1Z2",
    "Description   Qty   Rate   Amount",
    "Pen           2     50.00  100.00",
    "Notebook      3     80.00  240.00",
    "Subtotal: 340.00",
    "CGST 9%: 30.60",
    "SGST 9%: 30.60",
    "Total: 401.20",
]:
    c.drawString(60, y, line)
    y -= 22
c.save()
print("created data/invoices/sample.pdf")
