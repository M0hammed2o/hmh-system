"""
Which delivery notes a supplier invoice covers — migration 0083.

The system could previously connect an invoice to a purchase order and a
delivery to a purchase order, and nothing else. Material bought outside the
system has no purchase order, so its invoice and its delivery note could
both be captured and never be related to one another.

Many-to-many in both directions, because supplier paperwork is:

  one invoice, many delivery notes   a consolidated monthly invoice
  one delivery note, many invoices   a bulk drop split across projects

A link carries its own evidence. `confidence`, `method` and `rationale` are
what the matcher found, in the words the reviewer reads before deciding; a
proposal nobody can check is not reviewable. A link made by hand has no
confidence at all rather than 1.0, because there is no model behind a human
decision and a fabricated certainty would rank it above real evidence.

A REJECTED link is kept. Deleting it would let the matcher raise the same
wrong pair on its next run, and the reviewer would reject it forever.

`status` is a plain string against a CHECK rather than a PostgreSQL enum, so
the values live in one place that a migration can extend without ALTER TYPE.
"""

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime, ForeignKey, Numeric, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.base import TimestampMixin


# The three states a link can be in. Not an enum type in the database — see
# the module docstring — so this tuple and the CHECK in migration 0083 are
# the definition, and LINK_STATUSES is what the service validates against.
LINK_PROPOSED = "PROPOSED"
LINK_CONFIRMED = "CONFIRMED"
LINK_REJECTED = "REJECTED"
LINK_STATUSES = (LINK_PROPOSED, LINK_CONFIRMED, LINK_REJECTED)


class InvoiceDeliveryLink(TimestampMixin, Base):
    """One supplier invoice related to one delivery note."""

    __tablename__ = "invoice_delivery_links"
    __table_args__ = (
        # The matcher is re-runnable, so without this a second run would
        # stack another PROPOSED row beside a CONFIRMED one and every
        # coverage sum would double-count.
        UniqueConstraint("invoice_id", "delivery_id", name="uq_invoice_delivery_link_pair"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # Denormalised from the invoice so a listing can be scoped to a project
    # without joining both documents, and so project isolation is a filter on
    # this table rather than an inference from one of its parents.
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    delivery_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("deliveries.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=LINK_PROPOSED)

    # 0..1, or NULL for a link a person made by hand.
    confidence: Mapped[Optional[float]] = mapped_column(Numeric(4, 3), nullable=True)
    # How the pair was found: "explicit_reference", "manual", and so on. Kept
    # free-form rather than enumerated, because a new signal should not need
    # a migration to be recorded.
    method: Mapped[str] = mapped_column(String(40), nullable=False)
    # The individual signals and their weights, as shown to the reviewer.
    rationale: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    allocations: Mapped[list["InvoiceDeliveryAllocation"]] = relationship(
        "InvoiceDeliveryAllocation", back_populates="link", cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<InvoiceDeliveryLink {self.invoice_id}->{self.delivery_id} {self.status}>"


class InvoiceDeliveryAllocation(Base):
    """
    How much of one delivered line this invoice covers.

    Allocations hang off the delivery side because deliveries have lines and
    supplier invoices do not — `Invoice` is a header with a total. That
    asymmetry is real and is not disguised here: `allocated_amount` is what
    the reconciler says this invoice covers of that delivered line, which is
    a recorded judgement, not an extracted invoice line.

    Both figures are nullable because a reconciler often knows the quantity
    without a clean money split, or the money without the quantity. The
    database refuses a row that carries neither, since an allocation saying
    nothing would still be counted as a line that had been dealt with.
    """

    __tablename__ = "invoice_delivery_allocations"
    __table_args__ = (
        # Migration 0084 widened 0083's (link_id, delivery_item_id) key to
        # include the invoice line, because line-to-line matching needs
        # several allocations against one delivered line -- one per invoice
        # line that covers part of it. The index is NULLS NOT DISTINCT in
        # the database, which is what keeps 0083's guarantee for the
        # header-level rows where invoice_item_id is NULL.
        UniqueConstraint(
            "link_id", "delivery_item_id", "invoice_item_id",
            name="uq_invoice_delivery_allocation_pair",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    link_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice_delivery_links.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    delivery_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("delivery_items.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Added in 0084. NULL means this allocation is against the invoice as a
    # whole -- the only thing 0083 could express, and still the right record
    # for a historical invoice that has no lines. Set, it names the invoice
    # line, which is what makes the quantity on both sides comparable.
    invoice_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice_items.id", ondelete="CASCADE"),
        nullable=True, index=True,
    )

    allocated_quantity: Mapped[Optional[float]] = mapped_column(Numeric(14, 3), nullable=True)
    allocated_amount: Mapped[Optional[float]] = mapped_column(Numeric(14, 2), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    link: Mapped["InvoiceDeliveryLink"] = relationship(
        "InvoiceDeliveryLink", back_populates="allocations",
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<InvoiceDeliveryAllocation line={self.delivery_item_id} qty={self.allocated_quantity}>"
