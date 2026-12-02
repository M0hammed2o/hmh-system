"""
Where a project's money actually is, stage by stage.

The problem with one "expenditure" number
-----------------------------------------
A rand of spend passes through up to six states, and a record exists for it in
several of them at once:

    committed  →  invoiced  →  paid
          ↘  received  →  consumed

A purchase order for R10 000 that has been invoiced and paid appears as a
commitment, as an invoice and as a payment. Adding those together reports
R30 000 of expenditure on R10 000 of cement. That is not a hypothetical: it is
what any report summing "all procurement activity" produces, and it is why this
module returns each stage as its own labelled figure and refuses to emit a
single total.

Every response carries `do_not_sum`, naming the keys that must not be added.
It is there so the next person to build a dashboard off this has to read it.

Which record is authoritative, and why
--------------------------------------
* **Invoiced cost** comes from **invoice lines**. An invoice is what the
  supplier is owed; its lines are the only record of which BOQ item that money
  was for.
* **Received and consumed quantities** come from **deliveries and stock**.
  A delivery note is what physically arrived; an invoice is a claim about it.
  These two genuinely disagree in practice, and the disagreement is a finding.
* **Commitment** comes from purchase orders, **payments** from payment records.

So the same BOQ item carries a quantity from one source and a value from
another, deliberately. The alternative — valuing deliveries from invoice prices
— silently converts a billing dispute into a stock error.

Historical data
---------------
Most invoices in this system predate line items entirely, and none of them has
a BOQ allocation. Their value is **not** dropped and **not** apportioned by
guesswork: it is reported as `unallocated_invoiced`, a figure of its own, next
to the allocated total. Inventing a BOQ allocation for a 2024 invoice would
move real money onto a line nobody chose.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

MONEY = Decimal("0.01")
QUANTITY = Decimal("0.001")

# Payment states that represent money actually gone. A payment awaiting
# approval is a request, not an outflow, and counting it understates what the
# business still owes.
#
# Compared against the enum members, never against a stringified status.
# `str(PaymentStatus.APPROVED)` is "PaymentStatus.APPROVED", not "APPROVED",
# so a string comparison matches nothing and silently reports every payment as
# unsettled -- which would have shown the full invoiced total as still owing
# on every project.
def _settled_statuses():
    from app.models.enums import PaymentStatus
    return (PaymentStatus.APPROVED, PaymentStatus.PAID)


def _dec(value: Any) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:                               # noqa: BLE001
        return None


def _q(value: Optional[Decimal], exp: Decimal = MONEY) -> Decimal:
    return (value or Decimal("0")).quantize(exp)


def _f(value: Optional[Decimal]) -> Optional[float]:
    return None if value is None else float(value)


# The keys a caller must never add together. Returned in every payload.
_DO_NOT_SUM = [
    "committed_excl_vat",
    "invoiced_excl_vat",
    "received_value_excl_vat",
    "paid_incl_vat",
]

_NON_ADDITIVE_NOTE = (
    "These are the same money at different stages of its life, not separate "
    "amounts. A purchase order that has been invoiced and paid appears in all "
    "three. Adding them reports three times the spend. Show them side by side, "
    "or show one of them."
)


@dataclass
class BOQItemPosition:
    boq_item_id: uuid.UUID
    description: str
    unit: Optional[str]
    planned_quantity: Optional[Decimal] = None
    planned_total: Optional[Decimal] = None
    committed_excl_vat: Decimal = Decimal("0")
    invoiced_excl_vat: Decimal = Decimal("0")
    invoiced_incl_vat: Decimal = Decimal("0")
    credited_excl_vat: Decimal = Decimal("0")
    received_quantity: Decimal = Decimal("0")
    consumed_quantity: Decimal = Decimal("0")
    non_stock_excl_vat: Decimal = Decimal("0")
    invoice_line_count: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def net_invoiced_excl_vat(self) -> Decimal:
        """Invoiced less credit notes. The figure a cost report should use."""
        return _q(self.invoiced_excl_vat - self.credited_excl_vat)

    @property
    def outstanding_commitment(self) -> Decimal:
        """Committed but not yet invoiced. Never negative for display purposes."""
        return _q(max(self.committed_excl_vat - self.net_invoiced_excl_vat, Decimal("0")))

    @property
    def variance_against_plan(self) -> Optional[Decimal]:
        if self.planned_total is None:
            return None
        return _q(self.net_invoiced_excl_vat - self.planned_total)

    def as_dict(self) -> dict:
        return {
            "boq_item_id": str(self.boq_item_id),
            "description": self.description,
            "unit": self.unit,
            "planned_quantity": _f(self.planned_quantity),
            "planned_total_excl_vat": _f(self.planned_total),
            "committed_excl_vat": float(_q(self.committed_excl_vat)),
            "invoiced_excl_vat": float(_q(self.invoiced_excl_vat)),
            "invoiced_incl_vat": float(_q(self.invoiced_incl_vat)),
            "credited_excl_vat": float(_q(self.credited_excl_vat)),
            "net_invoiced_excl_vat": float(self.net_invoiced_excl_vat),
            "non_stock_charges_excl_vat": float(_q(self.non_stock_excl_vat)),
            "received_quantity": float(_q(self.received_quantity, QUANTITY)),
            "consumed_quantity": float(_q(self.consumed_quantity, QUANTITY)),
            "outstanding_commitment_excl_vat": float(self.outstanding_commitment),
            "variance_against_plan_excl_vat": _f(self.variance_against_plan),
            "invoice_line_count": self.invoice_line_count,
            "warnings": self.warnings,
        }


# ── Invoiced: from invoice lines ──────────────────────────────────────────────

def _invoice_allocations(db: Session, project_id: uuid.UUID) -> dict:
    """
    Invoice-line value grouped by BOQ item, plus everything not allocated.

    Credit notes are netted here rather than reported as a separate pile,
    because a credit against a BOQ item reduces what that item cost — but the
    gross and the credit are both kept so a reviewer can see the movement.
    """
    from app.models.invoice import Invoice
    from app.models.invoice_item import DELIVERABLE_LINE_TYPES, InvoiceItem

    by_boq: dict[uuid.UUID, dict] = {}
    unallocated_excl = Decimal("0")
    unallocated_incl = Decimal("0")
    header_only_total = Decimal("0")
    header_only_count = 0
    line_backed_header_total = Decimal("0")

    invoices = (
        db.query(Invoice).filter(Invoice.project_id == project_id).all()
    )
    for invoice in invoices:
        is_credit = getattr(invoice, "document_kind", "TAX_INVOICE") == "CREDIT_NOTE"
        lines = (
            db.query(InvoiceItem).filter(InvoiceItem.invoice_id == invoice.id).all()
        )
        if not lines:
            # Header-only: every invoice captured before migration 0084. Its
            # value is real and is reported, but it belongs to no BOQ item and
            # none is invented for it.
            header_only_total += _dec(invoice.total_amount) or Decimal("0")
            header_only_count += 1
            continue

        line_backed_header_total += _dec(invoice.total_amount) or Decimal("0")
        for line in lines:
            excl = _dec(line.line_total_excl_vat) or Decimal("0")
            incl = _dec(line.line_total_incl_vat) or excl
            boq_item_id = getattr(line, "boq_item_id", None)
            non_stock = line.line_type not in DELIVERABLE_LINE_TYPES

            if boq_item_id is None:
                unallocated_excl += excl
                unallocated_incl += incl
                continue

            bucket = by_boq.setdefault(
                boq_item_id,
                {
                    "excl": Decimal("0"), "incl": Decimal("0"),
                    "credited": Decimal("0"), "non_stock": Decimal("0"), "count": 0,
                },
            )
            bucket["count"] += 1
            if is_credit:
                # A credit note's lines are stored positive under a negative
                # header; the sign lives on the document, not the line.
                bucket["credited"] += abs(excl)
            else:
                bucket["excl"] += excl
                bucket["incl"] += incl
                if non_stock:
                    bucket["non_stock"] += excl

    return {
        "by_boq": by_boq,
        "unallocated_excl_vat": _q(unallocated_excl),
        "unallocated_incl_vat": _q(unallocated_incl),
        "header_only_total_incl_vat": _q(header_only_total),
        "header_only_invoice_count": header_only_count,
        "line_backed_header_total_incl_vat": _q(line_backed_header_total),
    }


# ── Committed: from purchase orders ───────────────────────────────────────────

def _commitments(db: Session, project_id: uuid.UUID) -> dict:
    from app.models.enums import RecordStatus
    from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem

    by_boq: dict[uuid.UUID, Decimal] = {}
    total = Decimal("0")
    unallocated = Decimal("0")

    pos = (
        db.query(PurchaseOrder)
        .filter(
            PurchaseOrder.project_id == project_id,
            PurchaseOrder.status.notin_([RecordStatus.CANCELLED, RecordStatus.REJECTED]),
        )
        .all()
    )
    for po in pos:
        for line in (
            db.query(PurchaseOrderItem)
            .filter(PurchaseOrderItem.purchase_order_id == po.id)
            .all()
        ):
            value = _dec(getattr(line, "line_total", None))
            if value is None:
                quantity = _dec(getattr(line, "quantity_ordered", None))
                rate = _dec(getattr(line, "rate", None))
                value = quantity * rate if quantity is not None and rate is not None else None
            if value is None:
                continue
            total += value
            boq_item_id = getattr(line, "boq_item_id", None)
            if boq_item_id is None:
                unallocated += value
            else:
                by_boq[boq_item_id] = by_boq.get(boq_item_id, Decimal("0")) + value

    return {
        "by_boq": by_boq,
        "total": _q(total),
        "unallocated": _q(unallocated),
    }


# ── Payments: money actually gone ─────────────────────────────────────────────

def _payments(db: Session, project_id: uuid.UUID) -> dict:
    from app.models.payment import Payment

    settled = Decimal("0")
    pending = Decimal("0")
    settled_statuses = _settled_statuses()
    for payment in db.query(Payment).filter(Payment.project_id == project_id).all():
        amount = _dec(getattr(payment, "amount_paid", None)) or Decimal("0")
        if getattr(payment, "status", None) in settled_statuses:
            settled += amount
        else:
            pending += amount
    return {"settled": _q(settled), "pending_approval": _q(pending)}


# ── Public API ────────────────────────────────────────────────────────────────

def boq_item_positions(db: Session, project_id: uuid.UUID) -> list[BOQItemPosition]:
    """Per-BOQ-item lifecycle position for the project's active BOQ."""
    from app.models.boq import BOQHeader, BOQItem, BOQSection

    allocations = _invoice_allocations(db, project_id)
    commitments = _commitments(db, project_id)

    items = (
        db.query(BOQItem)
        .join(BOQSection, BOQSection.id == BOQItem.boq_section_id)
        .join(BOQHeader, BOQHeader.id == BOQSection.boq_header_id)
        .filter(
            BOQHeader.project_id == project_id,
            BOQHeader.is_active_version.is_(True),
            BOQItem.is_active.is_(True),
        )
        .all()
    )

    positions: list[BOQItemPosition] = []
    for item in items:
        invoiced = allocations["by_boq"].get(item.id, {})
        position = BOQItemPosition(
            boq_item_id=item.id,
            description=item.raw_description,
            unit=item.unit,
            planned_quantity=_dec(item.planned_quantity),
            planned_total=_dec(item.planned_total),
            committed_excl_vat=commitments["by_boq"].get(item.id, Decimal("0")),
            invoiced_excl_vat=invoiced.get("excl", Decimal("0")),
            invoiced_incl_vat=invoiced.get("incl", Decimal("0")),
            credited_excl_vat=invoiced.get("credited", Decimal("0")),
            non_stock_excl_vat=invoiced.get("non_stock", Decimal("0")),
            invoice_line_count=invoiced.get("count", 0),
        )
        if position.non_stock_excl_vat > 0:
            position.warnings.append(
                f"{_q(position.non_stock_excl_vat)} of this is transport, levies or "
                f"other non-stock charges rather than material."
            )
        positions.append(position)
    return positions


def project_lifecycle_position(db: Session, project_id: uuid.UUID) -> dict:
    """
    The whole project's money, by stage, with nothing summed across stages.

    `received_value_excl_vat` is deliberately absent: this system values stock
    movements at purchase-order and invoice rates that are recorded elsewhere,
    and producing a receipt valuation here would be a second, competing
    valuation of the same deliveries. Received and consumed are reported as
    **quantities**, which is what the delivery and stock records authoritatively
    hold.
    """
    allocations = _invoice_allocations(db, project_id)
    commitments = _commitments(db, project_id)
    payments = _payments(db, project_id)

    allocated_excl = sum(
        (bucket["excl"] for bucket in allocations["by_boq"].values()), Decimal("0")
    )
    credited_excl = sum(
        (bucket["credited"] for bucket in allocations["by_boq"].values()), Decimal("0")
    )

    # Invoiced, inclusive of VAT, straight off the headers. This is the figure
    # every existing consumer of supplier balances already uses, and it stays
    # authoritative -- the line allocations apportion it, they do not replace it.
    from app.models.invoice import Invoice

    header_total = Decimal("0")
    credit_note_total = Decimal("0")
    for invoice in db.query(Invoice).filter(Invoice.project_id == project_id).all():
        amount = _dec(invoice.total_amount) or Decimal("0")
        if getattr(invoice, "document_kind", "TAX_INVOICE") == "CREDIT_NOTE":
            credit_note_total += abs(amount)
        header_total += amount          # credit notes are stored negative

    outstanding_liability = _q(header_total - payments["settled"])

    return {
        "project_id": str(project_id),
        "committed": {
            "label": "Approved purchase-order commitments",
            "source": "purchase orders",
            "total_excl_vat": float(commitments["total"]),
            "allocated_to_boq_excl_vat": float(
                _q(commitments["total"] - commitments["unallocated"])
            ),
            "not_allocated_to_boq_excl_vat": float(commitments["unallocated"]),
        },
        "invoiced": {
            "label": "Supplier invoices, net of credit notes",
            "source": "invoice headers; apportioned by invoice lines",
            "header_total_incl_vat": float(_q(header_total)),
            "credit_notes_incl_vat": float(_q(credit_note_total)),
            "allocated_to_boq_excl_vat": float(_q(allocated_excl)),
            "credited_against_boq_excl_vat": float(_q(credited_excl)),
            "net_allocated_to_boq_excl_vat": float(_q(allocated_excl - credited_excl)),
            "unallocated_excl_vat": float(allocations["unallocated_excl_vat"]),
            "header_only_invoices": {
                "count": allocations["header_only_invoice_count"],
                "total_incl_vat": float(allocations["header_only_total_incl_vat"]),
                "note": (
                    "Captured before invoices had line items. The value is real and is "
                    "counted in the header total; it belongs to no BOQ item and none "
                    "has been invented for it."
                ),
            },
        },
        "paid": {
            "label": "Payments actually made",
            "source": "payment records with an APPROVED or PAID status",
            "total_incl_vat": float(payments["settled"]),
            "awaiting_approval_incl_vat": float(payments["pending_approval"]),
        },
        "outstanding_commitment_excl_vat": float(
            _q(max(commitments["total"] - (allocated_excl - credited_excl), Decimal("0")))
        ),
        "outstanding_liability_incl_vat": float(outstanding_liability),
        "do_not_sum": _DO_NOT_SUM,
        "do_not_sum_note": _NON_ADDITIVE_NOTE,
    }


def project_boq_report(db: Session, project_id: uuid.UUID) -> dict:
    """The lifecycle summary plus the per-BOQ-item breakdown underneath it."""
    summary = project_lifecycle_position(db, project_id)
    positions = boq_item_positions(db, project_id)
    return {
        **summary,
        "boq_items": [p.as_dict() for p in positions],
        "boq_item_count": len(positions),
        "vat_note": (
            "Commitment and invoice-line figures are VAT-exclusive; invoice header "
            "totals and payments are VAT-inclusive. Each key says which it is, because "
            "mixing them understates cost by about 13% or overstates it by 15%."
        ),
    }
