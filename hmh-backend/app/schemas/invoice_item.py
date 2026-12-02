"""Pydantic v2 schemas for supplier invoice line items -- migration 0084."""

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VatTreatment = Literal["STANDARD", "ZERO_RATED", "EXEMPT", "NON_VATABLE"]
LineType = Literal["MATERIAL", "TRANSPORT", "FUEL_LEVY", "DISCOUNT", "ROUNDING", "OTHER"]
LineSource = Literal["MANUAL", "AI_EXTRACTED", "IMPORTED"]


class InvoiceItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    invoice_id: uuid.UUID
    line_number: int
    supplier_product_code: Optional[str] = None
    description: str
    normalised_description: Optional[str] = None
    item_id: Optional[uuid.UUID] = None
    quantity: Optional[float] = None
    unit: Optional[str] = None
    unit_price_excl_vat: Optional[float] = None
    discount_amount: Optional[float] = None
    discount_percent: Optional[float] = None
    vat_treatment: str
    vat_rate: Optional[float] = None
    vat_amount: Optional[float] = None
    line_total_excl_vat: Optional[float] = None
    line_total_incl_vat: Optional[float] = None
    line_type: str
    project_id: Optional[uuid.UUID] = None
    site_id: Optional[uuid.UUID] = None
    boq_item_id: Optional[uuid.UUID] = None
    source_document_id: Optional[uuid.UUID] = None
    extraction_confidence: Optional[float] = None
    source: str
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    # Decorated on read, not stored: how much of this line a confirmed
    # delivery note accounts for. Derived in invoice_delivery_link_service.
    delivered_quantity: Optional[float] = None
    outstanding_quantity: Optional[float] = None


class InvoiceItemWrite(BaseModel):
    """
    One line as captured.

    Almost everything is optional because real supplier lines are: a
    transport charge has an amount and nothing else. What is not optional is
    the description, because that is the only field that lets somebody check
    the record against the paper document.
    """

    description: str = Field(min_length=1)
    supplier_product_code: Optional[str] = None
    normalised_description: Optional[str] = None
    item_id: Optional[uuid.UUID] = None
    quantity: Optional[float] = Field(default=None, gt=0)
    unit: Optional[str] = None
    unit_price_excl_vat: Optional[float] = Field(default=None, ge=0)
    discount_amount: Optional[float] = Field(default=None, ge=0)
    discount_percent: Optional[float] = Field(default=None, ge=0, le=100)
    vat_treatment: VatTreatment = "STANDARD"
    vat_rate: Optional[float] = Field(default=None, ge=0, le=100)
    vat_amount: Optional[float] = None
    line_total_excl_vat: Optional[float] = None
    line_total_incl_vat: Optional[float] = None
    line_type: LineType = "MATERIAL"
    project_id: Optional[uuid.UUID] = None
    site_id: Optional[uuid.UUID] = None
    boq_item_id: Optional[uuid.UUID] = None
    source_document_id: Optional[uuid.UUID] = None
    extraction_confidence: Optional[float] = Field(default=None, ge=0, le=1)
    source: LineSource = "MANUAL"
    notes: Optional[str] = None

    @field_validator("description")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("description cannot be blank")
        return v.strip()

    @model_validator(mode="after")
    def line_must_say_something(self) -> "InvoiceItemWrite":
        """
        A line with a description and no figures at all is accepted on
        purpose -- suppliers print heading and note lines -- but a MATERIAL
        line with no quantity and no amount is not a material line, it is an
        incomplete capture, and letting it through puts a zero into BOQ
        expenditure.
        """
        if self.line_type != "MATERIAL":
            return self
        has_amount = (
            self.line_total_excl_vat is not None
            or self.line_total_incl_vat is not None
            or (self.quantity is not None and self.unit_price_excl_vat is not None)
        )
        if not has_amount and self.quantity is None:
            raise ValueError(
                "A material line needs either a quantity or an amount. Use line_type "
                "OTHER for a heading or note line that carries neither."
            )
        return self


class InvoiceItemSet(BaseModel):
    """
    The complete set of lines for an invoice.

    A full replace, like the allocation endpoint in 0083: the lines of an
    invoice are one object read off one document, and omitting a line is the
    only way to remove one captured in error.
    """

    items: list[InvoiceItemWrite] = Field(default_factory=list)


class InvoiceItemPatch(BaseModel):
    """
    A partial change to one line.

    Every field is optional and `model_fields_set` decides what was sent, so
    clearing a field (null) is distinguishable from leaving it alone.
    """

    description: Optional[str] = None
    supplier_product_code: Optional[str] = None
    normalised_description: Optional[str] = None
    item_id: Optional[uuid.UUID] = None
    quantity: Optional[float] = Field(default=None, gt=0)
    unit: Optional[str] = None
    unit_price_excl_vat: Optional[float] = Field(default=None, ge=0)
    discount_amount: Optional[float] = Field(default=None, ge=0)
    discount_percent: Optional[float] = Field(default=None, ge=0, le=100)
    vat_treatment: Optional[VatTreatment] = None
    vat_rate: Optional[float] = Field(default=None, ge=0, le=100)
    vat_amount: Optional[float] = None
    line_total_excl_vat: Optional[float] = None
    line_total_incl_vat: Optional[float] = None
    line_type: Optional[LineType] = None
    project_id: Optional[uuid.UUID] = None
    site_id: Optional[uuid.UUID] = None
    boq_item_id: Optional[uuid.UUID] = None
    notes: Optional[str] = None


class ExternalInvoiceCreate(BaseModel):
    """
    A supplier invoice bought outside the system, captured in one request.

    No purchase order, no material request, no quotation and no requisition
    is required or referenced. That is the whole point: the client buys
    externally and the paperwork arrives afterwards, so the capture path
    cannot depend on a prior internal record existing.

    `supplier_id` or `supplier_name`: an id when the supplier is already on
    file, a name when they are not. A name creates nothing on its own -- the
    service resolves it against existing suppliers and refuses rather than
    minting a duplicate supplier from a typed string.
    """

    supplier_id: Optional[uuid.UUID] = None
    supplier_name: Optional[str] = None
    invoice_number: str = Field(min_length=1)
    invoice_date: Optional[str] = None
    due_date: Optional[str] = None
    site_id: Optional[uuid.UUID] = None
    # Accepted so an externally procured invoice can still be tied to a PO
    # when one happens to exist. Never required.
    purchase_order_id: Optional[uuid.UUID] = None
    subtotal_amount: Optional[float] = None
    vat_amount: Optional[float] = None
    total_amount: float
    vat_rate_used: Optional[float] = None
    payment_terms: Optional[str] = None
    notes: Optional[str] = None
    items: list[InvoiceItemWrite] = Field(default_factory=list)
    # Look for the delivery notes this invoice covers as soon as it is
    # captured, rather than making the user open a second screen.
    auto_match: bool = True

    @model_validator(mode="after")
    def needs_a_supplier(self) -> "ExternalInvoiceCreate":
        if self.supplier_id is None and not (self.supplier_name or "").strip():
            raise ValueError("Either supplier_id or supplier_name is required.")
        return self


class CreditNoteCreate(BaseModel):
    """
    A supplier credit note: material returned, or an invoice overcharged.

    `total_amount` is given as a positive figure here and stored negative, so
    a caller cannot accidentally record a credit that increases what is owed.
    Migration 0084's ck_invoice_kind_sign enforces the sign in the database
    as well, because this schema is not the only way a row could be written.
    """

    supplier_id: uuid.UUID
    credit_note_number: str = Field(min_length=1)
    credits_invoice_id: Optional[uuid.UUID] = None
    credit_note_date: Optional[str] = None
    site_id: Optional[uuid.UUID] = None
    subtotal_amount: Optional[float] = Field(default=None, ge=0)
    vat_amount: Optional[float] = Field(default=None, ge=0)
    total_amount: float = Field(gt=0)
    vat_rate_used: Optional[float] = None
    reason: Optional[str] = None

    # Migration 0088. Why the supplier issued it, from the fixed set in
    # app/models/credit_note_allocation.py. `reason` above is free text the
    # operator types; this is the classification a report can group by.
    credit_reason: Optional[
        Literal[
            "RETURN", "PRICE_ADJUSTMENT", "DAMAGED",
            "SHORT_DELIVERY", "OVERCHARGE", "OTHER",
        ]
    ] = None

    # Whether material physically went back to the supplier. Recorded and
    # acted on by nobody: a credit note is a financial document, and letting
    # one reverse a stock movement would take material off a site that still
    # has it. A return is captured against the physical movement, by a person.
    involves_stock_return: bool = False

    items: list[InvoiceItemWrite] = Field(default_factory=list)


class CreditAllocationWrite(BaseModel):
    """One apportionment of a credit note to an invoice, or to one of its lines."""

    invoice_id: uuid.UUID
    # Left unset, the credit applies to the invoice as a whole -- which is all
    # a header-only invoice can support. Set, it is traceable to the material
    # it concerns.
    invoice_item_id: Optional[uuid.UUID] = None
    amount: float = Field(gt=0)
    note: Optional[str] = None


class CreditAllocationRequest(BaseModel):
    """Apportion a credit note across the invoices it covers."""

    allocations: list[CreditAllocationWrite] = Field(min_length=1)
    # Clears this credit note's existing allocations first, so an operator can
    # correct an apportionment without deleting rows by hand. The over-credit
    # check then runs against the new set, so a correction cannot slip past it
    # by being applied on top of the old one.
    replace: bool = False


class HeaderReconciliation(BaseModel):
    """What the lines add up to, beside what the header says."""

    state: Literal["NO_LINES", "BALANCED", "PARTIAL_LINES", "DISCREPANCY"]
    header_total: Optional[float] = None
    line_total: Optional[float] = None
    difference: Optional[float] = None
    tolerance: Optional[float] = None
    message: str
    line_count: int = 0
    subtotal_excl_vat: Optional[float] = None
    vat_amount: Optional[float] = None
    total_incl_vat: Optional[float] = None
    by_vat_treatment: dict = Field(default_factory=dict)
    by_line_type: dict = Field(default_factory=dict)
    lines_without_amount: int = 0
    warnings: list[str] = Field(default_factory=list)
    allocations_discarded: int = 0
