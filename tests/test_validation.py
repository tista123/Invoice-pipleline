import unittest
from decimal import Decimal

from pydantic import ValidationError

from pipeline.schema import Invoice
from pipeline.validation import validate_invoice


BASE = {
    "invoice_no": "INV-1",
    "invoice_date": "2026-01-15",
    "supplier_name": "Acme",
    "supplier_gstin": "27ABCDE1234F1Z5",
    "buyer_gstin": "27PQRST6789K1Z2",
    "lines": [
        {"description": "Widget", "qty": "2", "rate": "50", "amount": "100", "gst_rate": "18"}
    ],
    "subtotal": "100",
    "cgst": "9",
    "sgst": "9",
    "igst": "0",
    "total": "118",
}


class ValidationTests(unittest.TestCase):
    def test_in_state_and_interstate_gst_arithmetic(self):
        self.assertEqual(validate_invoice(Invoice.model_validate(BASE)), [])
        interstate = {
            **BASE,
            "buyer_gstin": "29PQRST6789K1Z2",
            "cgst": "0",
            "sgst": "0",
            "igst": "18",
        }
        self.assertEqual(validate_invoice(Invoice.model_validate(interstate)), [])

    def test_mismatched_line_total_tax_and_invoice_total_are_reported(self):
        invoice = Invoice.model_validate({
            **BASE,
            "total": 119,
            "lines": [
                {"description": "Widget", "qty": 2, "rate": 50, "amount": 99, "gst_rate": 18}
            ],
        })
        issues = validate_invoice(invoice)
        self.assertTrue(any("Line 1 amount" in issue for issue in issues))
        self.assertTrue(any("Tax components" in issue for issue in issues))
        self.assertTrue(any("Invoice total" in issue for issue in issues))

    def test_tolerance_is_explicit_and_buyer_gstin_required_for_place_of_supply(self):
        invoice = Invoice.model_validate({**BASE, "total": "118.01"})
        self.assertTrue(any("Invoice total" in issue for issue in validate_invoice(invoice)))
        self.assertFalse(any(
            "Invoice total" in issue
            for issue in validate_invoice(invoice, Decimal("0.01"))
        ))
        missing_buyer = Invoice.model_validate({**BASE, "buyer_gstin": None})
        self.assertTrue(any("Buyer GSTIN is missing" in issue
                            for issue in validate_invoice(missing_buyer)))

    def test_schema_rejects_negative_amounts_unknown_fields_and_bad_gstin(self):
        with self.assertRaises(ValidationError):
            Invoice.model_validate({**BASE, "total": "-1"})
        with self.assertRaises(ValidationError):
            Invoice.model_validate({**BASE, "unexpected": "field"})
        with self.assertRaises(ValidationError):
            Invoice.model_validate({**BASE, "supplier_gstin": "not-a-gstin"})


if __name__ == "__main__":
    unittest.main()
