"""
Many purchase orders to one invoice, and many invoices to one purchase order.

`invoices.purchase_order_id` held exactly one, which cannot express either of
the two shapes suppliers actually use: a consolidated month-end invoice covering
every order placed that month, and a large order invoiced in instalments as
material is released.

The column is kept and keeps working — see migration 0087. These tables are
authoritative; the column is a compatibility view holding the first confirmed
link, so every existing reader keeps returning what it always did.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin

# A link is a claim until a person agrees with it. The matcher proposes;
# only a human confirms. Stored as VARCHAR + CHECK, as elsewhere in this schema.
LINK_PROPOSED = "PROPOSED"
LINK_CONFIRMED = "CONFIRMED"
LINK_REJECTED = "REJECTED"
LINK_STATUSES = (LINK_PROPOSED, LINK_CONFIRMED, LINK_REJECTED)


class InvoicePurchaseOrderLink(TimestampMixin, Base):
    """One invoice relates to one purchase order. Several rows make it many."""

    __tablename__ = "invoice_purchase_order_links"
    __table_args__ = (
        UniqueConstraint("invoice_id", "purchase_order_id", name="uq_invoice_po_link"),
        Index("ix_ipo_link_invoice", "invoice_id"),
        Index("ix_ipo_link_po", "purchase_order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    purchase_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("purchase_orders.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=LINK_PROPOSED, server_default=LINK_PROPOSED,
    )
    confidence: Mapped[Optional[float]] = mapped_column(Numeric(4, 3), nullable=True)
    basis: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    confirmed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    allocations: Mapped[list["InvoicePOAllocation"]] = relationship(
        "InvoicePOAllocation",
        back_populates="link",
        cascade="all, delete-orphan",
    )

    @property
    def is_confirmed(self) -> bool:
        return self.status == LINK_CONFIRMED

    def __repr__(self) -> str:
        return f"<InvoicePurchaseOrderLink inv={self.invoice_id} po={self.purchase_order_id}>"


class InvoicePOAllocation(Base):
    """
    How much of one purchase-order line this invoice line covers.

    Nullable `invoice_item_id` is what lets a header-only invoice — every invoice
    captured before migration 0084 — still allocate against a PO line. The unique
    index is NULLS NOT DISTINCT so two such header-level rows collide rather than
    both claiming the same committed quantity.
    """

    __tablename__ = "invoice_po_allocations"
    __table_args__ = (
        Index("ix_ipo_alloc_po_item", "po_item_id"),
        Index("ix_ipo_alloc_invoice_item", "invoice_item_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    link_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_purchase_order_links.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    po_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("purchase_order_items.id", ondelete="CASCADE"),
        nullable=False,
    )
    invoice_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_items.id", ondelete="CASCADE"),
        nullable=True,
    )
    quantity: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)
    amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    link: Mapped["InvoicePurchaseOrderLink"] = relationship(
        "InvoicePurchaseOrderLink", back_populates="allocations"
    )

    def __repr__(self) -> str:
        return f"<InvoicePOAllocation po_item={self.po_item_id} qty={self.quantity}>"
