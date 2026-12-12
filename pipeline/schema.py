from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field
from pydantic import ConfigDict

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=4)]
Rate = Annotated[Decimal, Field(ge=0, max_digits=8, decimal_places=4)]


class LineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(min_length=1, max_length=300)]
    qty: Quantity
    rate: Rate
    amount: Money
    gst_rate: Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)] = Field(
        description="GST percent for this line, e.g. 18"
    )


class Invoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invoice_no: Annotated[str, Field(min_length=1, max_length=50)]
    invoice_date: date = Field(description="ISO format YYYY-MM-DD")
    supplier_name: Annotated[str, Field(min_length=1, max_length=200)]
    supplier_gstin: Annotated[
        str, Field(pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
    ]
    buyer_gstin: Annotated[
        str | None,
        Field(pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"),
    ] = None
    lines: Annotated[list[LineItem], Field(min_length=1)]
    subtotal: Money
    cgst: Money = Decimal("0")
    sgst: Money = Decimal("0")
    igst: Money = Decimal("0")
    total: Money

    @property
    def tax(self) -> Decimal:
        return self.cgst + self.sgst + self.igst
