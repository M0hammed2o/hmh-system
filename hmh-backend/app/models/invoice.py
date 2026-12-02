"""Invoice and InvoiceMatchingResult models."""

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Boolean, Date, DateTime, Enum, ForeignKey, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin
from app.models.enums import InvoiceMatchStatus, RecordStatus


class Invoice(TimestampMixin, Base):
    __tablename__ = "invoices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    invoice_number: Mapped[str] = mapped_column(String(100), nullable=False)
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("suppliers.id"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    site_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sites.id", ondelete="SET NULL"),
        nullable=True,
    )
    purchase_order_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_orders.id", ondelete="SET NULL"),
        nullable=True,
    )
    invoice_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True, index=True)
    subtotal_amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    vat_amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    total_amount: Mapped[float] = mapped_column(Numeric(14, 2), nullable=False)
    status: Mapped[RecordStatus] = mapped_column(
        Enum(RecordStatus, name="record_status_enum", create_type=False),
        nullable=False,
        default=RecordStatus.DRAFT,
        index=True,
    )
    vat_rate_used: Mapped[Optional[float]] = mapped_column(
        Numeric(5, 2), nullable=True, server_default="15.00"
    )
    captured_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Migration 0084. 'TAX_INVOICE' or 'CREDIT_NOTE'; see
    # app/models/invoice_item.py for the values and why a credit note is a
    # negative invoice rather than a table of its own. Defaulted, so every
    # row written before 0084 and every caller that does not set it keeps the
    # meaning it already had.
    document_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="TAX_INVOICE", server_default="TAX_INVOICE",
    )
    # Which invoice a credit note credits. Nullable even on a credit note: a
    # supplier often credits the account rather than a named document, and
    # guessing which invoice they meant would misstate what is owed on it.
    credits_invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    # Migration 0088. Why the supplier issued this credit note; NULL on a tax
    # invoice, and NULL on every credit note captured before 0088 because
    # there is nothing to infer one from. See
    # app/models/credit_note_allocation.py for the permitted values.
    credit_reason: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    # Migration 0088. Whether material physically went back to the supplier.
    #
    # Recorded and acted on by nobody, deliberately. Most credit notes are
    # issued for a price adjustment or an overcharge, where nothing moved; a
    # credit note is a financial document, and letting one reverse a stock
    # movement would take material off a site that still has it. The flag is
    # here so the two cases are distinguishable to a person reconciling stock,
    # not so that code can act on it.
    involves_stock_return: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
    )

    supplier: Mapped["Supplier"] = relationship("Supplier", back_populates="invoices")  # type: ignore[name-defined]
    matching_results: Mapped[list["InvoiceMatchingResult"]] = relationship(
        "InvoiceMatchingResult", back_populates="invoice", cascade="all, delete-orphan"
    )
    # Ordered by line number so the screen matches the paper document. An
    # invoice with no lines is normal and stays normal: every header-only
    # invoice captured before 0084 reads back as an empty list, not an error.
    items: Mapped[list["InvoiceItem"]] = relationship(  # type: ignore[name-defined]
        "InvoiceItem", back_populates="invoice", cascade="all, delete-orphan",
        order_by="InvoiceItem.line_number",
    )

    @property
    def is_credit_note(self) -> bool:
        return self.document_kind == "CREDIT_NOTE"

    def __repr__(self) -> str:
        return f"<Invoice {self.invoice_number}>"


class InvoiceMatchingResult(Base):
    __tablename__ = "invoice_matching_results"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    purchase_order_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_orders.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    delivery_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("deliveries.id", ondelete="SET NULL"),
        nullable=True,
    )
    match_status: Mapped[InvoiceMatchStatus] = mapped_column(
        Enum(InvoiceMatchStatus, name="invoice_match_status_enum", create_type=False),
        nullable=False,
        default=InvoiceMatchStatus.UNLINKED,
    )
    quantity_match: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    amount_match: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    supplier_match: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    checked_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    invoice: Mapped["Invoice"] = relationship("Invoice", back_populates="matching_results")

    def __repr__(self) -> str:
        return f"<InvoiceMatchingResult invoice={self.invoice_id} status={self.match_status}>"
