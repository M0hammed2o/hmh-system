"""
Supplier invoice line items -- migration 0084.

An Invoice used to be a header and a total, which meant the system could say
how much was owed but never what it was owed for. Everything downstream of
that worked around the gap: migration 0083 had to anchor its allocations on
delivery_items, procurement_reconciliation could only compare document
totals, and BOQ expenditure could be attributed to an invoice only through
whatever purchase order happened to be attached.

Three rules shape this table, and each one is a refusal:

  The header stays authoritative. Nothing recomputes
  invoices.total_amount from these rows. A supplier's own arithmetic is
  occasionally wrong, their rounding is their own, and a system that
  silently restates a tax invoice to make its lines add up has falsified a
  financial record. invoice_item_service.reconcile_against_header reports
  the difference and leaves both numbers alone.

  Almost everything is nullable. "Transport R450", "Fuel levy R38.20" and
  "Settlement discount -R112.00" are real lines on real supplier invoices
  with no quantity, no unit and no stock code between them. A schema that
  demanded a quantity would force whoever captured the invoice to invent
  one.

  The supplier's own words are kept. `description` is verbatim;
  `normalised_description` is the cleaned form used for matching. A
  correction writes the second and never the first, so the paper document
  and the record still agree when somebody checks.
"""

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin


# VAT treatment. South African supplier invoices mix these within one
# document: standard-rated material beside a zero-rated export line beside an
# exempt financial charge. A single vat_rate column on the header cannot
# express that, which is why the treatment lives on the line.
VAT_STANDARD = "STANDARD"
VAT_ZERO_RATED = "ZERO_RATED"
VAT_EXEMPT = "EXEMPT"
VAT_NON_VATABLE = "NON_VATABLE"
VAT_TREATMENTS = (VAT_STANDARD, VAT_ZERO_RATED, VAT_EXEMPT, VAT_NON_VATABLE)

# What kind of charge the line is. Only MATERIAL lines can be reconciled
# against a delivery note: nobody delivers a fuel levy, and trying to match
# one against delivered stock is how a transport charge ends up counted as
# material that never arrived.
LINE_MATERIAL = "MATERIAL"
LINE_TRANSPORT = "TRANSPORT"
LINE_FUEL_LEVY = "FUEL_LEVY"
LINE_DISCOUNT = "DISCOUNT"
LINE_ROUNDING = "ROUNDING"
LINE_OTHER = "OTHER"
LINE_TYPES = (
    LINE_MATERIAL, LINE_TRANSPORT, LINE_FUEL_LEVY,
    LINE_DISCOUNT, LINE_ROUNDING, LINE_OTHER,
)
# The line types that represent goods someone can receive.
DELIVERABLE_LINE_TYPES = (LINE_MATERIAL,)

# Where the line came from. An AI-extracted line and a typed line carry the
# same data and very different trust, and a reviewer needs to see which is
# which before approving a payment.
SOURCE_MANUAL = "MANUAL"
SOURCE_AI_EXTRACTED = "AI_EXTRACTED"
SOURCE_IMPORTED = "IMPORTED"
LINE_SOURCES = (SOURCE_MANUAL, SOURCE_AI_EXTRACTED, SOURCE_IMPORTED)

# Invoice document kinds -- invoices.document_kind, added in 0084.
KIND_TAX_INVOICE = "TAX_INVOICE"
KIND_CREDIT_NOTE = "CREDIT_NOTE"
DOCUMENT_KINDS = (KIND_TAX_INVOICE, KIND_CREDIT_NOTE)


class InvoiceItem(TimestampMixin, Base):
    """One line of a supplier invoice, as the supplier printed it."""

    __tablename__ = "invoice_items"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_number", name="uq_invoice_item_line_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # 1-based and in document order, so a reviewer comparing the screen with
    # the paper can find the line they are looking at.
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)

    supplier_product_code: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    normalised_description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    quantity: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)
    unit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    # Four decimals, not two: suppliers quote fractions of a cent per unit on
    # small components, and rounding the rate before multiplying it by a
    # five-figure quantity moves the line total by rands.
    unit_price_excl_vat: Mapped[Optional[float]] = mapped_column(Numeric(14, 4), nullable=True)
    discount_amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    discount_percent: Mapped[Optional[float]] = mapped_column(Numeric(6, 3), nullable=True)

    vat_treatment: Mapped[str] = mapped_column(
        String(20), nullable=False, default=VAT_STANDARD, server_default=VAT_STANDARD,
    )
    vat_rate: Mapped[Optional[float]] = mapped_column(Numeric(5, 2), nullable=True)
    vat_amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    line_total_excl_vat: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    line_total_incl_vat: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    line_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=LINE_MATERIAL, server_default=LINE_MATERIAL,
    )

    # Per-line allocation. NULL means "the invoice's own project/site", which
    # is the ordinary case; a value is a deliberate split of one supplier
    # invoice across more than one project.
    project_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True,
    )
    site_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sites.id", ondelete="SET NULL"), nullable=True,
    )
    boq_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("boq_items.id", ondelete="SET NULL"), nullable=True,
    )

    source_document_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ai_import_documents.id", ondelete="SET NULL"),
        nullable=True,
    )
    extraction_confidence: Mapped[Optional[float]] = mapped_column(Numeric(4, 3), nullable=True)
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default=SOURCE_MANUAL, server_default=SOURCE_MANUAL,
    )

    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )

    invoice: Mapped["Invoice"] = relationship(  # type: ignore[name-defined]
        "Invoice", back_populates="items",
    )

    @property
    def is_deliverable(self) -> bool:
        """Whether this line represents goods that can arrive on a delivery note."""
        return self.line_type in DELIVERABLE_LINE_TYPES

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<InvoiceItem {self.line_number} {self.description[:30]!r}>"


class InvoiceItemDeliveryVariance:
    """
    Not a table.

    Variance between an invoiced line and the delivered lines allocated to it
    is derived on read, in invoice_delivery_link_service, from the
    allocations that exist at that moment. Storing it would create a second
    copy of a number that changes whenever an allocation changes, and the two
    would disagree the first time anyone edited one.

    This class exists only so that the absence is deliberate and searchable
    rather than looking like an oversight.
    """

    __slots__ = ()
