"""
Apportioning supplier credit notes, and keeping the arithmetic honest.

The problem this solves
-----------------------
Finding 13 of docs/FINANCIAL_INTEGRITY_AUDIT.md: `create_credit_note` applied
no amount test, and `outstanding_on_invoice` never looked at a credit at all.
So a R15 000 credit against a R11 500 invoice was accepted -- leaving that
invoice net −R3 500 -- while the payment path in the same codebase refused the
arithmetically identical case. And because credits did not reduce the balance
receipt matching worked from, an invoice part-credited and then paid in full
read as part-unpaid indefinitely.

Why over-crediting is not simply refused
----------------------------------------
Because a lot of it is legitimate. A supplier issues one credit covering
several invoices and prints the largest invoice's number on it. Another credits
the *account* rather than any named document -- which is why
`invoices.credits_invoice_id` has always been nullable. A rule that refused
every credit larger than the invoice it names would reject ordinary paperwork,
and the business would go back to doing this by hand.

So: a credit note is apportioned across the invoices it actually covers, and
whatever is not apportioned remains a credit on the supplier's account. That
makes over-crediting a *particular* invoice impossible, which is the defect,
without refusing a credit that genuinely spans several.

What this module will not do
----------------------------
Move stock. A credit note is a financial document; `involves_stock_return`
records whether material went back, and nothing here reads it to adjust a
balance. A credit issued for an overcharge concerns material that is still on
the site, and reversing a stock movement because a PDF arrived would take it
off the books while it sits in the yard. Returns are recorded through the
stock path by a person, against the physical event.

It also does not alter the invoice it credits. The original values stay as the
supplier issued them; the adjustment is a separate row, which is what makes
both the pre-credit and post-credit position reportable.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Iterable, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.credit_note_allocation import (
    CREDIT_REASONS,
    STOCK_BEARING_REASONS,
    CreditNoteAllocation,
)
from app.models.invoice import Invoice
from app.models.invoice_item import InvoiceItem

CENTS = Decimal("0.01")


def _dec(value) -> Decimal:
    """Decimal from whatever the ORM hands back, never float arithmetic."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _money(value: Decimal) -> Decimal:
    from decimal import ROUND_HALF_UP

    return value.quantize(CENTS, rounding=ROUND_HALF_UP)


# ---- Reading the position ----------------------------------------------------

def credited_on_invoice(db: Session, invoice_id: uuid.UUID) -> Decimal:
    """
    How much credit has been applied to this invoice.

    Summed in SQL over the allocation rows rather than by walking
    `credits_invoice_id`, because one credit may now be spread over several
    invoices and several credits over one.
    """
    total = db.execute(
        select(func.coalesce(func.sum(CreditNoteAllocation.amount), 0)).where(
            CreditNoteAllocation.invoice_id == invoice_id
        )
    ).scalar_one()
    return _money(_dec(total))


def credited_on_invoice_item(db: Session, invoice_item_id: uuid.UUID) -> Decimal:
    """How much credit has been applied to one invoice line."""
    total = db.execute(
        select(func.coalesce(func.sum(CreditNoteAllocation.amount), 0)).where(
            CreditNoteAllocation.invoice_item_id == invoice_item_id
        )
    ).scalar_one()
    return _money(_dec(total))


def allocated_from_credit(db: Session, credit_note_id: uuid.UUID) -> Decimal:
    """How much of a credit note has been apportioned to invoices."""
    total = db.execute(
        select(func.coalesce(func.sum(CreditNoteAllocation.amount), 0)).where(
            CreditNoteAllocation.credit_note_id == credit_note_id
        )
    ).scalar_one()
    return _money(_dec(total))


def credit_position(db: Session, credit_note_id: uuid.UUID) -> dict:
    """
    What a credit note is worth, what it has been applied to, and what is left.

    The remainder is not an error state. It is a credit on the supplier's
    account: real money owed back, not yet attached to a document. Reporting it
    separately is what lets a credit that genuinely spans several invoices be
    captured once and spread as the invoices are identified.
    """
    credit = db.get(Invoice, credit_note_id)
    if credit is None:
        raise NotFoundError(f"Credit note {credit_note_id} not found.")
    if not credit.is_credit_note:
        raise ValidationError(
            f"Document '{credit.invoice_number}' is a {credit.document_kind}, "
            f"not a credit note, so it has nothing to apportion."
        )

    face_value = abs(_dec(credit.total_amount))
    allocated = allocated_from_credit(db, credit_note_id)
    rows = (
        db.query(CreditNoteAllocation)
        .filter(CreditNoteAllocation.credit_note_id == credit_note_id)
        .order_by(CreditNoteAllocation.created_at)
        .all()
    )
    return {
        "credit_note_id": str(credit_note_id),
        "credit_note_number": credit.invoice_number,
        "supplier_id": str(credit.supplier_id),
        "credit_reason": credit.credit_reason,
        "involves_stock_return": bool(credit.involves_stock_return),
        "face_value": float(_money(face_value)),
        "allocated": float(allocated),
        # Owed back by the supplier but not yet attached to an invoice.
        "unallocated_account_credit": float(_money(face_value - allocated)),
        "allocations": [
            {
                "id": str(row.id),
                "invoice_id": str(row.invoice_id),
                "invoice_item_id": str(row.invoice_item_id) if row.invoice_item_id else None,
                "amount": float(_money(_dec(row.amount))),
                "note": row.note,
            }
            for row in rows
        ],
    }


def net_outstanding(db: Session, invoice: Invoice) -> Decimal:
    """
    What is owed on an invoice after credits, before payments.

    Separate from receipt_evidence_service.outstanding_on_invoice, which
    subtracts payments as well. Both now subtract credits; this one exists so
    a report can show the credited position without conflating it with what
    has been paid.
    """
    if invoice.is_credit_note:
        return Decimal("0")
    total = _dec(invoice.total_amount)
    return _money(total - credited_on_invoice(db, invoice.id))


# ---- Writing an allocation ---------------------------------------------------

def _lock_invoices(db: Session, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Invoice]:
    """
    Lock the rows this allocation depends on, in a fixed order.

    Ordered by id so two concurrent allocations touching the same pair of
    documents acquire them the same way round and queue instead of
    deadlocking. Without the lock, two credits each leaving an invoice exactly
    fully credited can both read the same "nothing credited yet" and both
    commit -- the same read-modify-write race the purchase order allocation
    path closes in invoice_po_link_service.
    """
    unique = sorted(set(ids), key=str)
    if not unique:
        return {}
    query = db.query(Invoice).filter(Invoice.id.in_(unique))
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        query = query.with_for_update()
    return {row.id: row for row in query.order_by(Invoice.id).all()}


def allocate_credit(
    db: Session,
    *,
    credit_note_id: uuid.UUID,
    allocations: Iterable[dict],
    actor_id: Optional[uuid.UUID] = None,
    replace: bool = False,
) -> dict:
    """
    Apportion a credit note across invoices, and optionally their lines.

    `allocations` is a sequence of ``{"invoice_id", "amount",
    "invoice_item_id"?, "note"?}``. Refuses, and changes nothing, when:

    * the credit note is not a credit note, or does not exist;
    * an invoice is on a different project or from a different supplier --
      crediting across either is how a credit silently moves cost between
      jobs;
    * the apportioned total exceeds the credit note's own face value;
    * an invoice would end up credited for more than it is worth.

    That last check is the defect being fixed, and it is per-invoice. A credit
    larger than any one invoice is still capturable: apportion what belongs to
    each and leave the rest as an account credit.

    `replace=True` clears this credit note's existing allocations first, so an
    operator can correct an apportionment without deleting rows by hand. The
    recalculation then runs against the new set, so a correction cannot slip
    past the over-credit check by being applied on top of the old one.
    """
    credit = db.get(Invoice, credit_note_id)
    if credit is None:
        raise NotFoundError(f"Credit note {credit_note_id} not found.")
    if not credit.is_credit_note:
        raise ValidationError(
            f"Document '{credit.invoice_number}' is a {credit.document_kind}. "
            f"Only a credit note can be apportioned."
        )

    requests: list[dict] = []
    for raw in allocations:
        invoice_id = raw.get("invoice_id")
        if invoice_id is None:
            raise ValidationError("Every allocation needs an invoice_id.")
        amount = _dec(raw.get("amount"))
        if amount <= 0:
            raise ValidationError(
                "An allocation amount must be greater than zero. To remove an "
                "allocation, send the remaining set with replace=true."
            )
        requests.append({
            "invoice_id": uuid.UUID(str(invoice_id)),
            "invoice_item_id": (
                uuid.UUID(str(raw["invoice_item_id"]))
                if raw.get("invoice_item_id") else None
            ),
            "amount": _money(amount),
            "note": (raw.get("note") or None),
        })
    if not requests:
        raise ValidationError("No allocations were supplied.")

    # Lock the credit note and every invoice involved before reading any
    # total, so the checks below are made against state no concurrent
    # allocation can change underneath them.
    locked = _lock_invoices(
        db, [credit_note_id] + [r["invoice_id"] for r in requests]
    )

    face_value = abs(_dec(credit.total_amount))
    if face_value <= 0:
        raise ValidationError(
            f"Credit note '{credit.invoice_number}' has no value, so there is "
            f"nothing to apportion."
        )

    if replace:
        db.query(CreditNoteAllocation).filter(
            CreditNoteAllocation.credit_note_id == credit_note_id
        ).delete(synchronize_session=False)
        db.flush()

    already_from_credit = allocated_from_credit(db, credit_note_id)
    requested_total = sum((r["amount"] for r in requests), Decimal("0"))
    if already_from_credit + requested_total > face_value + CENTS:
        raise ValidationError(
            f"Credit note '{credit.invoice_number}' is worth "
            f"{_money(face_value)} and {already_from_credit} of it is already "
            f"apportioned; this request adds {_money(requested_total)}, which "
            f"would apportion more of the credit than the supplier issued."
        )

    seen: set[tuple[uuid.UUID, Optional[uuid.UUID]]] = set()
    created: list[CreditNoteAllocation] = []

    for request in requests:
        invoice = locked.get(request["invoice_id"])
        if invoice is None:
            raise NotFoundError(f"Invoice {request['invoice_id']} not found.")
        if invoice.id == credit.id:
            raise ValidationError("A credit note cannot be applied to itself.")
        if invoice.is_credit_note:
            raise ValidationError(
                f"Document '{invoice.invoice_number}' is itself a credit note. "
                f"A credit is applied to a tax invoice."
            )
        if invoice.supplier_id != credit.supplier_id:
            raise ValidationError(
                f"Credit note '{credit.invoice_number}' is from a different "
                f"supplier than invoice '{invoice.invoice_number}'. Applying it "
                f"would move cost between suppliers."
            )
        if invoice.project_id != credit.project_id:
            raise ValidationError(
                f"Credit note '{credit.invoice_number}' is on a different "
                f"project than invoice '{invoice.invoice_number}'. Applying it "
                f"would move cost between jobs."
            )

        key = (request["invoice_id"], request["invoice_item_id"])
        if key in seen:
            raise ValidationError(
                "The same invoice (and line) appears twice in one request. "
                "Send one allocation per target."
            )
        seen.add(key)

        if request["invoice_item_id"] is not None:
            item = db.get(InvoiceItem, request["invoice_item_id"])
            if item is None:
                raise NotFoundError(
                    f"Invoice line {request['invoice_item_id']} not found."
                )
            if item.invoice_id != invoice.id:
                raise ValidationError(
                    f"Invoice line {item.line_number} does not belong to "
                    f"invoice '{invoice.invoice_number}'."
                )
            line_value = _dec(
                item.line_total_incl_vat
                if item.line_total_incl_vat is not None
                else item.line_total_excl_vat
            )
            if line_value > 0:
                already_on_line = credited_on_invoice_item(db, item.id)
                if already_on_line + request["amount"] > line_value + CENTS:
                    raise ValidationError(
                        f"Line {item.line_number} of invoice "
                        f"'{invoice.invoice_number}' is worth {_money(line_value)} "
                        f"and {already_on_line} is already credited; crediting a "
                        f"further {request['amount']} would credit more than the "
                        f"line is worth."
                    )

        invoice_total = _dec(invoice.total_amount)
        already_on_invoice = credited_on_invoice(db, invoice.id)
        if already_on_invoice + request["amount"] > invoice_total + CENTS:
            raise ValidationError(
                f"Invoice '{invoice.invoice_number}' is worth "
                f"{_money(invoice_total)} and {already_on_invoice} of it is "
                f"already credited. Crediting a further {request['amount']} "
                f"would leave it net negative. If this credit covers more than "
                f"this invoice, apportion the rest to the other invoices it "
                f"covers and leave the remainder as an account credit."
            )

        row = CreditNoteAllocation(
            credit_note_id=credit_note_id,
            invoice_id=invoice.id,
            invoice_item_id=request["invoice_item_id"],
            amount=request["amount"],
            note=request["note"],
            created_by_user_id=actor_id,
        )
        db.add(row)
        created.append(row)
        # Flushed inside the loop so the next iteration's
        # credited_on_invoice() sees this one. Two allocations in a single
        # request that together over-credit one invoice must be refused, and
        # they are only visible to each other once flushed.
        db.flush()

    # Keep the legacy single-invoice column pointing at the first invoice this
    # credit was applied to, exactly as migration 0087 left
    # invoices.purchase_order_id holding the first confirmed purchase order.
    # Every existing reader of credits_invoice_id keeps working.
    if credit.credits_invoice_id is None and created:
        credit.credits_invoice_id = created[0].invoice_id

    return credit_position(db, credit_note_id)


def validate_credit_reason(reason: Optional[str], involves_stock_return: bool) -> list[str]:
    """
    Check a reason against the stock flag. Returns advisory warnings.

    Deliberately advisory rather than refusing: a supplier can issue a credit
    for a damaged load that was never returned, and one for a price adjustment
    on material that was. The combinations that look odd are worth saying out
    loud to whoever is capturing it, and not worth blocking a real document
    over.
    """
    warnings: list[str] = []
    if reason is not None and reason not in CREDIT_REASONS:
        raise ValidationError(
            f"'{reason}' is not a credit reason. Use one of: "
            f"{', '.join(CREDIT_REASONS)}."
        )
    if involves_stock_return and reason not in STOCK_BEARING_REASONS:
        warnings.append(
            f"This credit is marked as involving a stock return, but its reason "
            f"is {reason or 'unrecorded'} rather than a return or damage. Check "
            f"that material really went back."
        )
    if reason == "RETURN" and not involves_stock_return:
        warnings.append(
            "This credit is for a return but is not marked as involving one. "
            "Stock is not adjusted either way by recording a credit note -- a "
            "return is recorded against the physical movement -- so if material "
            "went back, that still needs capturing on the stock side."
        )
    return warnings
