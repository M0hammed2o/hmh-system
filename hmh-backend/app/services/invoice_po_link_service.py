"""
Reconcile supplier invoices against the purchase orders that committed the spend.

What this answers
-----------------
"We committed R51 250 across seven purchase orders. What has actually been
invoiced against them, what is still outstanding, and has anything been
invoiced twice?"

Until now the system could not answer it for any invoice covering more than one
order, because `invoices.purchase_order_id` held exactly one.

The rules that matter
---------------------
**Nothing is allocated twice.** A purchase-order line commits a quantity and a
value. Allocating more of either than the line committed is refused, counting
every other confirmed allocation against that line — not just the ones in the
request. This is the same discipline as the delivery side, for the same reason:
without it, a line committing 50 bags could be satisfied by three invoices of 50.

**Over-commitment is a warning, not a refusal, on value alone.** Suppliers do
legitimately invoice slightly above a purchase order — a price escalation, a
part-load surcharge. Quantity over-allocation is refused because it is almost
always a double-claim; value over-allocation above tolerance is surfaced for a
person to accept. These two are deliberately not symmetric.

**The header stays authoritative.** Nothing here recomputes an invoice total or
a purchase-order total. Allocations describe how a total is apportioned; they
never change it.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.invoice import Invoice
from app.models.invoice_item import DELIVERABLE_LINE_TYPES, InvoiceItem
from app.models.invoice_purchase_order_link import (
    LINK_CONFIRMED,
    LINK_PROPOSED,
    LINK_REJECTED,
    LINK_STATUSES,
    InvoicePOAllocation,
    InvoicePurchaseOrderLink,
)
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.services import audit_service

logger = logging.getLogger(__name__)

MONEY = Decimal("0.01")
QUANTITY = Decimal("0.001")

# How far an invoice may exceed a purchase order's value before it is called
# out. Five rand absorbs the rounding differences that are endemic in this
# paperwork -- one supplier's invoice and the matching PO in the client's own
# batch differ by exactly five cents purely from rounding direction -- while
# still catching a genuine price escalation.
VALUE_TOLERANCE = Decimal("5.00")


def _dec(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    return Decimal(str(value))


def _q(value: Optional[Decimal], exp: Decimal = MONEY) -> Optional[Decimal]:
    return None if value is None else value.quantize(exp)


@dataclass
class POLinePosition:
    """What one purchase-order line committed, and what has been invoiced on it."""

    po_item_id: uuid.UUID
    description: str
    unit: Optional[str]
    committed_quantity: Optional[Decimal]
    committed_value: Optional[Decimal]
    invoiced_quantity: Decimal
    invoiced_value: Decimal

    @property
    def outstanding_quantity(self) -> Optional[Decimal]:
        if self.committed_quantity is None:
            return None
        return _q(self.committed_quantity - self.invoiced_quantity, QUANTITY)

    @property
    def outstanding_value(self) -> Optional[Decimal]:
        if self.committed_value is None:
            return None
        return _q(self.committed_value - self.invoiced_value)

    @property
    def state(self) -> str:
        if self.invoiced_quantity == 0 and self.invoiced_value == 0:
            return "NOT_INVOICED"
        outstanding = self.outstanding_quantity
        if outstanding is None:
            value_left = self.outstanding_value
            if value_left is None:
                return "PARTIALLY_INVOICED"
            if value_left < -VALUE_TOLERANCE:
                return "OVER_INVOICED"
            return "FULLY_INVOICED" if abs(value_left) <= VALUE_TOLERANCE else "PARTIALLY_INVOICED"
        if outstanding < 0:
            return "OVER_INVOICED"
        if outstanding == 0:
            return "FULLY_INVOICED"
        return "PARTIALLY_INVOICED"


# ── Reading ───────────────────────────────────────────────────────────────────

def links_for_invoice(db: Session, invoice_id: uuid.UUID) -> list[InvoicePurchaseOrderLink]:
    return (
        db.query(InvoicePurchaseOrderLink)
        .filter(InvoicePurchaseOrderLink.invoice_id == invoice_id)
        .order_by(InvoicePurchaseOrderLink.created_at)
        .all()
    )


def links_for_purchase_order(db: Session, po_id: uuid.UUID) -> list[InvoicePurchaseOrderLink]:
    return (
        db.query(InvoicePurchaseOrderLink)
        .filter(InvoicePurchaseOrderLink.purchase_order_id == po_id)
        .order_by(InvoicePurchaseOrderLink.created_at)
        .all()
    )


def _confirmed_allocations_for_po_item(
    db: Session,
    po_item_id: uuid.UUID,
    *,
    excluding_link: Optional[uuid.UUID] = None,
) -> tuple[Decimal, Decimal]:
    """
    Quantity and value already claimed against one PO line by confirmed links.

    Only CONFIRMED links count. A proposal is a suggestion the matcher made, and
    counting it as committed would let a bad guess block the real invoice.
    """
    q = (
        db.query(InvoicePOAllocation)
        .join(
            InvoicePurchaseOrderLink,
            InvoicePurchaseOrderLink.id == InvoicePOAllocation.link_id,
        )
        .filter(
            InvoicePOAllocation.po_item_id == po_item_id,
            InvoicePurchaseOrderLink.status == LINK_CONFIRMED,
        )
    )
    if excluding_link is not None:
        q = q.filter(InvoicePOAllocation.link_id != excluding_link)

    quantity = Decimal("0")
    value = Decimal("0")
    for row in q.all():
        quantity += _dec(row.quantity) or Decimal("0")
        value += _dec(row.amount) or Decimal("0")
    return quantity, value


def po_line_positions(db: Session, po_id: uuid.UUID) -> list[POLinePosition]:
    """Per-line commitment and invoicing position for one purchase order."""
    positions: list[POLinePosition] = []
    po_items = (
        db.query(PurchaseOrderItem)
        .filter(PurchaseOrderItem.purchase_order_id == po_id)
        .all()
    )
    for po_item in po_items:
        invoiced_q, invoiced_v = _confirmed_allocations_for_po_item(db, po_item.id)
        quantity = _dec(getattr(po_item, "quantity_ordered", None))
        rate = _dec(getattr(po_item, "rate", None))
        committed_value = (
            _q(quantity * rate) if quantity is not None and rate is not None else None
        )
        positions.append(
            POLinePosition(
                po_item_id=po_item.id,
                description=getattr(po_item, "description", "") or "",
                unit=getattr(po_item, "unit", None),
                committed_quantity=_q(quantity, QUANTITY),
                committed_value=committed_value,
                invoiced_quantity=_q(invoiced_q, QUANTITY) or Decimal("0"),
                invoiced_value=_q(invoiced_v) or Decimal("0"),
            )
        )
    return positions


def purchase_order_position(db: Session, po_id: uuid.UUID) -> dict:
    """
    The commitment picture for one purchase order.

    `outstanding_commitment` is the figure a cash-flow forecast needs: money
    committed to a supplier that no invoice has yet claimed. It is deliberately
    reported separately from invoiced and from paid, because adding those three
    together counts the same rand up to three times — the double-counting the
    brief is explicit about.
    """
    po = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
    if not po:
        raise NotFoundError("Purchase order not found.")

    positions = po_line_positions(db, po_id)
    links = links_for_purchase_order(db, po_id)
    confirmed = [link for link in links if link.status == LINK_CONFIRMED]

    committed_total = _dec(getattr(po, "total_amount", None))
    invoiced_from_lines = sum((p.invoiced_value for p in positions), Decimal("0"))

    # Header-level allocations: a link confirmed with no line detail still means
    # the invoice covers this order. Fall back to the invoice totals for those,
    # otherwise a header-only invoice reads as nothing invoiced at all.
    allocated_link_ids = {
        row.link_id
        for row in db.query(InvoicePOAllocation.link_id)
        .filter(
            InvoicePOAllocation.link_id.in_([link.id for link in confirmed] or [uuid.uuid4()])
        )
        .all()
    }
    header_only_total = Decimal("0")
    header_only_invoices = 0
    for link in confirmed:
        if link.id in allocated_link_ids:
            continue
        invoice = db.query(Invoice).filter(Invoice.id == link.invoice_id).first()
        if invoice is not None:
            header_only_total += _dec(invoice.total_amount) or Decimal("0")
            header_only_invoices += 1

    invoiced_total = invoiced_from_lines + header_only_total
    outstanding = (
        _q(committed_total - invoiced_total) if committed_total is not None else None
    )

    return {
        "purchase_order_id": str(po_id),
        "committed_total": float(committed_total) if committed_total is not None else None,
        "invoiced_total": float(_q(invoiced_total) or Decimal("0")),
        "invoiced_from_lines": float(_q(invoiced_from_lines) or Decimal("0")),
        "invoiced_from_header_only_invoices": float(_q(header_only_total) or Decimal("0")),
        "header_only_invoice_count": header_only_invoices,
        "outstanding_commitment": float(outstanding) if outstanding is not None else None,
        "invoice_count": len(confirmed),
        "proposed_link_count": sum(1 for link in links if link.status == LINK_PROPOSED),
        "lines": [
            {
                "po_item_id": str(p.po_item_id),
                "description": p.description,
                "unit": p.unit,
                "committed_quantity": float(p.committed_quantity) if p.committed_quantity is not None else None,
                "committed_value": float(p.committed_value) if p.committed_value is not None else None,
                "invoiced_quantity": float(p.invoiced_quantity),
                "invoiced_value": float(p.invoiced_value),
                "outstanding_quantity": float(p.outstanding_quantity) if p.outstanding_quantity is not None else None,
                "outstanding_value": float(p.outstanding_value) if p.outstanding_value is not None else None,
                "state": p.state,
            }
            for p in positions
        ],
    }


def invoice_po_reconciliation(db: Session, invoice_id: uuid.UUID) -> dict:
    """
    Which purchase orders this invoice covers, and whether the money agrees.

    A consolidated invoice against four orders reports all four and the sum of
    their commitments, so "this R26 600 invoice covers PO-11, PO-14 and PO-19"
    is a thing the screen can actually say.
    """
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise NotFoundError("Invoice not found.")

    links = links_for_invoice(db, invoice_id)
    confirmed = [link for link in links if link.status == LINK_CONFIRMED]

    allocated = Decimal("0")
    for link in confirmed:
        for row in (
            db.query(InvoicePOAllocation)
            .filter(InvoicePOAllocation.link_id == link.id)
            .all()
        ):
            allocated += _dec(row.amount) or Decimal("0")

    header_total = _dec(invoice.total_amount) or Decimal("0")
    committed = Decimal("0")
    orders = []
    for link in confirmed:
        po = db.query(PurchaseOrder).filter(PurchaseOrder.id == link.purchase_order_id).first()
        po_total = _dec(getattr(po, "total_amount", None)) if po else None
        if po_total is not None:
            committed += po_total
        orders.append(
            {
                "link_id": str(link.id),
                "purchase_order_id": str(link.purchase_order_id),
                "po_number": getattr(po, "po_number", None) if po else None,
                "committed_total": float(po_total) if po_total is not None else None,
                "status": link.status,
                "confidence": float(link.confidence) if link.confidence is not None else None,
                "basis": link.basis,
            }
        )

    unallocated = _q(header_total - allocated) or Decimal("0")
    variance = _q(header_total - committed) if committed else None

    if not confirmed:
        state = "NO_PURCHASE_ORDER"
    elif allocated == 0:
        state = "LINKED_WITHOUT_LINE_DETAIL"
    elif abs(unallocated) <= MONEY:
        state = "FULLY_ALLOCATED"
    else:
        state = "PARTIALLY_ALLOCATED"

    return {
        "invoice_id": str(invoice_id),
        "state": state,
        "header_total": float(header_total),
        "allocated_to_po_lines": float(_q(allocated) or Decimal("0")),
        "unallocated": float(unallocated),
        "committed_total_across_orders": float(_q(committed) or Decimal("0")) if committed else None,
        "variance_against_commitment": float(variance) if variance is not None else None,
        "over_commitment": bool(variance is not None and variance > VALUE_TOLERANCE),
        "purchase_orders": orders,
        "proposed": [
            {
                "link_id": str(link.id),
                "purchase_order_id": str(link.purchase_order_id),
                "confidence": float(link.confidence) if link.confidence is not None else None,
                "basis": link.basis,
            }
            for link in links
            if link.status == LINK_PROPOSED
        ],
    }


# ── Writing ───────────────────────────────────────────────────────────────────

def _get_link(db: Session, link_id: uuid.UUID) -> InvoicePurchaseOrderLink:
    link = (
        db.query(InvoicePurchaseOrderLink)
        .filter(InvoicePurchaseOrderLink.id == link_id)
        .first()
    )
    if not link:
        raise NotFoundError("Invoice-to-purchase-order link not found.")
    return link


def _sync_legacy_column(db: Session, invoice_id: uuid.UUID) -> None:
    """
    Keep `invoices.purchase_order_id` pointing at the first confirmed order.

    Every existing reader — the proof pack, `po_service`, the analytics queries —
    reads that column. Clearing it when a second order is linked would be the
    tidier model and would break all of them for exactly the consolidated
    invoices this feature exists to support. An incomplete column is a smaller
    problem than a newly null one.
    """
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if invoice is None:
        return
    first = (
        db.query(InvoicePurchaseOrderLink)
        .filter(
            InvoicePurchaseOrderLink.invoice_id == invoice_id,
            InvoicePurchaseOrderLink.status == LINK_CONFIRMED,
        )
        .order_by(InvoicePurchaseOrderLink.created_at)
        .first()
    )
    if first is not None:
        invoice.purchase_order_id = first.purchase_order_id
    # When nothing is confirmed the column is left exactly as it was. Clearing a
    # value somebody set by hand because the matcher has not caught up would
    # lose information the system never captured anywhere else.


def link_invoice_to_purchase_order(
    db: Session,
    *,
    invoice_id: uuid.UUID,
    purchase_order_id: uuid.UUID,
    actor_id: Optional[uuid.UUID] = None,
    status: str = LINK_PROPOSED,
    confidence: Optional[float] = None,
    basis: Optional[str] = None,
    notes: Optional[str] = None,
) -> InvoicePurchaseOrderLink:
    """Relate an invoice to a purchase order. Idempotent on the pair."""
    if status not in LINK_STATUSES:
        raise ValidationError(f"'{status}' is not a link status.")

    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise NotFoundError("Invoice not found.")
    po = (
        db.query(PurchaseOrder).filter(PurchaseOrder.id == purchase_order_id).first()
    )
    if not po:
        raise NotFoundError("Purchase order not found.")

    if invoice.project_id and po.project_id and invoice.project_id != po.project_id:
        raise ValidationError(
            "That purchase order belongs to a different project from this invoice. "
            "Linking across projects would move committed spend between budgets."
        )
    invoice_supplier = getattr(invoice, "supplier_id", None)
    po_supplier = getattr(po, "supplier_id", None)
    if invoice_supplier and po_supplier and invoice_supplier != po_supplier:
        raise ValidationError(
            "That purchase order was placed with a different supplier. An invoice "
            "cannot settle another supplier's commitment."
        )

    existing = (
        db.query(InvoicePurchaseOrderLink)
        .filter(
            InvoicePurchaseOrderLink.invoice_id == invoice_id,
            InvoicePurchaseOrderLink.purchase_order_id == purchase_order_id,
        )
        .first()
    )
    if existing is not None:
        # Re-proposing something a person already confirmed or rejected must not
        # silently undo their decision; re-running the matcher is routine.
        if existing.status == LINK_PROPOSED and status != LINK_PROPOSED:
            existing.status = status
            if status == LINK_CONFIRMED:
                existing.confirmed_by = actor_id
                existing.confirmed_at = _now()
                _sync_legacy_column(db, invoice_id)
        return existing

    link = InvoicePurchaseOrderLink(
        invoice_id=invoice_id,
        purchase_order_id=purchase_order_id,
        status=status,
        confidence=confidence,
        basis=basis,
        notes=notes,
        created_by=actor_id,
    )
    if status == LINK_CONFIRMED:
        link.confirmed_by = actor_id
        link.confirmed_at = _now()
    db.add(link)
    db.flush()
    if status == LINK_CONFIRMED:
        _sync_legacy_column(db, invoice_id)

    audit_service.write_event(
        db,
        action="INVOICE_PO_LINK_CREATED",
        entity_type="invoice",
        actor_id=actor_id,
        entity_id=invoice_id,
        after_value={
            "link_id": str(link.id),
            "purchase_order_id": str(purchase_order_id),
            "status": status,
            "confidence": float(confidence) if confidence is not None else None,
        },
        notes=basis,
    )
    return link


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def set_link_status(
    db: Session,
    link_id: uuid.UUID,
    status: str,
    *,
    actor_id: Optional[uuid.UUID] = None,
) -> InvoicePurchaseOrderLink:
    if status not in LINK_STATUSES:
        raise ValidationError(f"'{status}' is not a link status.")
    link = _get_link(db, link_id)
    before = link.status
    link.status = status
    if status == LINK_CONFIRMED:
        link.confirmed_by = actor_id
        link.confirmed_at = _now()
        _sync_legacy_column(db, link.invoice_id)
    elif status == LINK_REJECTED:
        # Rejecting a link must not leave its allocations claiming commitment.
        # They are deleted rather than orphaned: an allocation under a rejected
        # link is invisible on every screen while still blocking the quantity.
        db.query(InvoicePOAllocation).filter(
            InvoicePOAllocation.link_id == link.id
        ).delete(synchronize_session=False)

    audit_service.write_event(
        db,
        action="INVOICE_PO_LINK_STATUS",
        entity_type="invoice",
        actor_id=actor_id,
        entity_id=link.invoice_id,
        before_value={"status": before},
        after_value={"status": status, "link_id": str(link.id)},
    )
    db.flush()
    return link


def set_po_allocations(
    db: Session,
    link_id: uuid.UUID,
    rows: list[dict],
    *,
    actor_id: Optional[uuid.UUID] = None,
) -> dict:
    """
    Replace the line allocations on one invoice-to-PO link.

    Each row: ``{po_item_id, invoice_item_id?, quantity?, amount?, notes?}``.

    Refuses, in this order, and each for a reason that costs money if missed:

    * a PO line that is not on the linked purchase order — otherwise one order's
      commitment could be discharged by an invoice linked to another;
    * an invoice line that is not on the linked invoice;
    * a non-material invoice line — a transport charge does not consume a
      committed quantity of cement;
    * more quantity than the PO line committed, counting every other confirmed
      link, and counting this request's own rows together so two rows of 30
      against a commitment of 50 cannot both pass a per-row check.
    """
    link = _get_link(db, link_id)
    _lock_po_scope(db, link, [r.get("po_item_id") for r in rows])

    po_items = {
        item.id: item
        for item in db.query(PurchaseOrderItem)
        .filter(PurchaseOrderItem.purchase_order_id == link.purchase_order_id)
        .all()
    }
    invoice_items = {
        item.id: item
        for item in db.query(InvoiceItem)
        .filter(InvoiceItem.invoice_id == link.invoice_id)
        .all()
    }

    prepared: list[dict] = []
    per_item_requested: dict[uuid.UUID, Decimal] = {}
    warnings: list[str] = []

    for index, row in enumerate(rows, start=1):
        po_item_id = row.get("po_item_id")
        if isinstance(po_item_id, str):
            po_item_id = uuid.UUID(po_item_id)
        if po_item_id not in po_items:
            raise ValidationError(
                f"Row {index}: that purchase-order line is not on this purchase order."
            )

        invoice_item_id = row.get("invoice_item_id")
        if isinstance(invoice_item_id, str):
            invoice_item_id = uuid.UUID(invoice_item_id)
        if invoice_item_id is not None:
            if invoice_item_id not in invoice_items:
                raise ValidationError(
                    f"Row {index}: that invoice line is not on this invoice."
                )
            line_type = invoice_items[invoice_item_id].line_type
            if line_type not in DELIVERABLE_LINE_TYPES:
                raise ValidationError(
                    f"Row {index}: '{line_type}' lines are not material, so they cannot "
                    f"discharge a committed quantity. Allocate an amount against the "
                    f"order instead, or leave the invoice line unset."
                )

        quantity = _dec(row.get("quantity"))
        amount = _dec(row.get("amount"))
        if quantity is None and amount is None:
            raise ValidationError(
                f"Row {index}: an allocation needs a quantity, an amount, or both."
            )
        if quantity is not None and quantity <= 0:
            raise ValidationError(f"Row {index}: a quantity allocation must be positive.")
        if amount is not None and amount < 0:
            raise ValidationError(f"Row {index}: an amount allocation cannot be negative.")

        if quantity is not None:
            per_item_requested[po_item_id] = (
                per_item_requested.get(po_item_id, Decimal("0")) + quantity
            )

        prepared.append(
            {
                "po_item_id": po_item_id,
                "invoice_item_id": invoice_item_id,
                "quantity": _q(quantity, QUANTITY),
                "amount": _q(amount),
                "notes": row.get("notes"),
            }
        )

    # Over-allocation, checked per PO line against this request as a whole.
    for po_item_id, requested in per_item_requested.items():
        po_item = po_items[po_item_id]
        committed = _dec(getattr(po_item, "quantity_ordered", None))
        if committed is None:
            continue
        already, _ = _confirmed_allocations_for_po_item(
            db, po_item_id, excluding_link=link.id
        )
        room = committed - already
        if requested > room:
            raise ValidationError(
                f"'{getattr(po_item, 'description', 'that line')}' committed "
                f"{_q(committed, QUANTITY)} and {_q(already, QUANTITY)} has already been "
                f"invoiced against it, leaving {_q(room, QUANTITY)}. This request "
                f"allocates {_q(requested, QUANTITY)} across its rows, which is more "
                f"than was ever ordered."
            )

    # Value over-commitment is reported, not refused -- see the module docstring.
    for row in prepared:
        po_item = po_items[row["po_item_id"]]
        quantity = _dec(getattr(po_item, "quantity_ordered", None))
        rate = _dec(getattr(po_item, "rate", None))
        if row["amount"] is None or quantity is None or rate is None:
            continue
        committed_value = quantity * rate
        _, already_value = _confirmed_allocations_for_po_item(
            db, row["po_item_id"], excluding_link=link.id
        )
        over = (already_value + row["amount"]) - committed_value
        if over > VALUE_TOLERANCE:
            warnings.append(
                f"'{getattr(po_item, 'description', 'that line')}' is invoiced "
                f"{_q(over)} above the {_q(committed_value)} committed. A price "
                f"escalation or a surcharge is a normal reason; confirm it is one."
            )

    db.query(InvoicePOAllocation).filter(
        InvoicePOAllocation.link_id == link.id
    ).delete(synchronize_session=False)
    db.flush()

    for row in prepared:
        db.add(
            InvoicePOAllocation(
                link_id=link.id,
                po_item_id=row["po_item_id"],
                invoice_item_id=row["invoice_item_id"],
                quantity=row["quantity"],
                amount=row["amount"],
                notes=row["notes"],
                created_by=actor_id,
            )
        )
    db.flush()

    audit_service.write_event(
        db,
        action="INVOICE_PO_ALLOCATIONS_SET",
        entity_type="invoice",
        actor_id=actor_id,
        entity_id=link.invoice_id,
        after_value={
            "link_id": str(link.id),
            "rows": len(prepared),
            "warnings": warnings,
        },
    )
    return {"link_id": str(link.id), "allocations": len(prepared), "warnings": warnings}


def _lock_po_scope(db: Session, link: InvoicePurchaseOrderLink, po_item_ids: list) -> None:
    """
    Serialise concurrent allocation against the same purchase-order lines.

    Without it two requests both read the same "already invoiced" figure, both
    find room, and both commit -- the per-row check passes twice and the order
    ends up invoiced twice. The unique index cannot catch that, because the two
    allocations sit under different links.

    Locks the link first and then the PO lines in id order, so two concurrent
    requests cannot each hold half of what the other needs.
    """
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return
    try:
        db.query(InvoicePurchaseOrderLink).filter(
            InvoicePurchaseOrderLink.id == link.id
        ).with_for_update().all()
        ids = sorted(
            {uuid.UUID(str(i)) for i in po_item_ids if i is not None}, key=str
        )
        if ids:
            db.query(PurchaseOrderItem).filter(
                PurchaseOrderItem.id.in_(ids)
            ).order_by(PurchaseOrderItem.id).with_for_update().all()
    except Exception as exc:                       # noqa: BLE001 - advisory only
        logger.warning("po allocation lock unavailable: %s", exc)


# ── Matching ──────────────────────────────────────────────────────────────────

def propose_for_invoice(
    db: Session,
    invoice_id: uuid.UUID,
    *,
    actor_id: Optional[uuid.UUID] = None,
    auto_confirm_explicit: bool = False,
) -> list[InvoicePurchaseOrderLink]:
    """
    Find the purchase orders this invoice probably covers.

    Matches on the supplier and the project, then scores by how closely the PO
    number appears in the invoice's own reference fields. A PO number quoted on
    the invoice is treated as decisive -- that is the supplier telling us which
    order it is -- and is auto-confirmed only when `auto_confirm_explicit` is set
    by a caller that has a person watching.
    """
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise NotFoundError("Invoice not found.")

    candidates = db.query(PurchaseOrder).filter(
        PurchaseOrder.project_id == invoice.project_id
    )
    supplier_id = getattr(invoice, "supplier_id", None)
    if supplier_id:
        candidates = candidates.filter(PurchaseOrder.supplier_id == supplier_id)

    haystack = " ".join(
        str(getattr(invoice, field, "") or "")
        for field in ("invoice_number", "reference", "notes", "po_number")
    ).upper()

    created: list[InvoicePurchaseOrderLink] = []
    for po in candidates.all():
        po_number = (getattr(po, "po_number", "") or "").strip().upper()
        if not po_number:
            continue
        quoted = po_number in haystack
        if not quoted:
            continue
        link = link_invoice_to_purchase_order(
            db,
            invoice_id=invoice_id,
            purchase_order_id=po.id,
            actor_id=actor_id,
            status=LINK_CONFIRMED if auto_confirm_explicit else LINK_PROPOSED,
            confidence=0.95,
            basis=f"The invoice quotes purchase order {po_number}.",
        )
        created.append(link)
    return created
