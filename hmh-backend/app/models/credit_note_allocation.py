"""
How much of a credit note applies to which invoice, and to which of its lines.

Migration 0088. Before it, a credit note carried a single nullable
`invoices.credits_invoice_id` and no amount test, so a R15 000 credit could be
recorded against a R11 500 invoice and leave it net −R3 500 -- while the
payment path forty lines away in the same codebase refused the arithmetically
identical case. The credit also never reduced the balance receipt matching
worked from, so a part-credited invoice paid in full read as part-unpaid.

The reason over-crediting could not simply be banned is in the migration's
docstring: suppliers really do issue one credit covering several invoices, and
really do credit the account rather than a named document. So a credit is
apportioned across the invoices it covers, and whatever is not apportioned
stays a credit on the supplier's account -- which makes over-crediting a
*particular* invoice impossible without refusing paperwork that is perfectly
ordinary.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Numeric, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

# Why the supplier issued the credit. VARCHAR + CHECK in the database rather
# than a PostgreSQL enum, following ck_fuel_adjustment_type, so adding a
# reason later is an ordinary migration.
CREDIT_REASON_RETURN = "RETURN"
CREDIT_REASON_PRICE_ADJUSTMENT = "PRICE_ADJUSTMENT"
CREDIT_REASON_DAMAGED = "DAMAGED"
CREDIT_REASON_SHORT_DELIVERY = "SHORT_DELIVERY"
CREDIT_REASON_OVERCHARGE = "OVERCHARGE"
CREDIT_REASON_OTHER = "OTHER"

CREDIT_REASONS = (
    CREDIT_REASON_RETURN,
    CREDIT_REASON_PRICE_ADJUSTMENT,
    CREDIT_REASON_DAMAGED,
    CREDIT_REASON_SHORT_DELIVERY,
    CREDIT_REASON_OVERCHARGE,
    CREDIT_REASON_OTHER,
)

# The reasons under which material plausibly went back to the supplier. Used
# only to warn when the stock-return flag and the reason disagree -- nothing
# here moves stock. See `involves_stock_return` on the Invoice model.
STOCK_BEARING_REASONS = (CREDIT_REASON_RETURN, CREDIT_REASON_DAMAGED)


class CreditNoteAllocation(Base):
    """One apportionment of a credit note to an invoice, or to an invoice line."""

    __tablename__ = "credit_note_allocations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # The credit note being spread. An invoice row of kind CREDIT_NOTE.
    credit_note_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # The invoice it is being applied to.
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Optional line-level target. Set, the credit is traceable to the material
    # it concerns rather than to a document total -- which is what makes a
    # per-item BOQ figure correct after a credit. Left NULL, the allocation is
    # against the invoice as a whole, which is all a header-only invoice (every
    # invoice captured before migration 0084) can support.
    invoice_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_items.id", ondelete="CASCADE"),
        nullable=True,
    )

    # Always positive. The credit note's own total carries the sign; an
    # allocation is a magnitude applied to an invoice. Allowing both signs
    # would let two allocations net to zero while both appearing to credit
    # something. Enforced by ck_cna_amount_positive as well, because this
    # model is not the only thing that can write the row.
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)

    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    credit_note: Mapped["Invoice"] = relationship(  # type: ignore[name-defined]
        "Invoice", foreign_keys=[credit_note_id]
    )
    invoice: Mapped["Invoice"] = relationship(  # type: ignore[name-defined]
        "Invoice", foreign_keys=[invoice_id]
    )

    def __repr__(self) -> str:  # pragma: no cover - diagnostics
        return (
            f"<CreditNoteAllocation {self.amount} "
            f"credit={self.credit_note_id} invoice={self.invoice_id}>"
        )
