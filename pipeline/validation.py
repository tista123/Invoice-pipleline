from decimal import Decimal, ROUND_HALF_UP

from pipeline.schema import Invoice


CENT = Decimal("0.01")


def validate_invoice(invoice: Invoice, tolerance: Decimal = Decimal("0")) -> list[str]:
    issues: list[str] = []

    def compare(label: str, actual: Decimal, expected: Decimal) -> None:
        if abs(actual - expected) > tolerance:
            issues.append(
                f"{label}: extracted {actual:.2f}, calculated {expected:.2f} "
                f"(allowed difference {tolerance:.2f})."
            )

    calculated_subtotal = Decimal("0")
    calculated_tax = Decimal("0")
    calculated_cgst = Decimal("0")
    calculated_sgst = Decimal("0")
    calculated_igst = Decimal("0")
    intra_state = (
        invoice.buyer_gstin is not None
        and invoice.supplier_gstin[:2] == invoice.buyer_gstin[:2]
    )
    interstate = (
        invoice.buyer_gstin is not None
        and invoice.supplier_gstin[:2] != invoice.buyer_gstin[:2]
    )

    for index, line in enumerate(invoice.lines, start=1):
        compare(
            f"Line {index} amount",
            line.amount,
            (line.qty * line.rate).quantize(CENT, rounding=ROUND_HALF_UP),
        )
        calculated_subtotal += line.amount
        line_tax = (line.amount * line.gst_rate / Decimal("100")).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
        calculated_tax += line_tax
        if intra_state:
            component = (line_tax / Decimal("2")).quantize(CENT, rounding=ROUND_HALF_UP)
            calculated_cgst += component
            calculated_sgst += component
        elif interstate:
            calculated_igst += line_tax

    compare("Subtotal", invoice.subtotal, calculated_subtotal)
    compare("Tax components", invoice.tax, calculated_tax)
    compare("Invoice total", invoice.total, invoice.subtotal + invoice.tax)

    if invoice.buyer_gstin is None:
        issues.append("Buyer GSTIN is missing; place-of-supply tax split cannot be checked.")
    elif intra_state:
        compare("CGST", invoice.cgst, calculated_cgst)
        compare("SGST", invoice.sgst, calculated_sgst)
        if invoice.igst != 0:
            issues.append("IGST must be zero for matching supplier and buyer state codes.")
    else:
        compare("IGST", invoice.igst, calculated_igst)
        if invoice.cgst != 0 or invoice.sgst != 0:
            issues.append("CGST and SGST must be zero when supplier and buyer state codes differ.")

    return issues
