"""
Reconciling a supplier statement against what this system already holds.

A statement is a month-end list of the documents a supplier believes are
outstanding. It is the one document in the import pipeline that must never
be posted: almost every line on it restates an invoice already on file, so
posting it would create a second liability for each one -- the largest
double-count a single document in this pipeline could produce.

What a statement is good for is the opposite question: which of the lines
the supplier is claiming has this system never seen? That is the gap that
costs money, because an invoice nobody captured is a cost the project does
not know it has, and it will be discovered when the supplier stops
delivering.

So this module compares and reports. It creates nothing, changes nothing,
and marks nothing as paid. Four findings come out of it:

  RECORDED        the statement line is an invoice we hold, for the same
                  amount
  AMOUNT_DIFFERS  we hold that invoice number for a different figure
  NOT_RECORDED    the supplier is claiming a document we have never seen
  SETTLED_HERE    we hold it and our payment records settle it, so the
                  supplier's statement is behind rather than us

And one more, from the other direction: invoices we hold that the statement
does not mention, which is how a duplicate capture on our side shows up.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationError
from app.models.enums import PaymentStatus
from app.models.invoice import Invoice
from app.models.payment import Payment
from app.models.supplier import Supplier

# How far two figures for the same document number may sit apart before the
# difference is reported. Suppliers round, and a cent is not a discrepancy
# worth a person's time; ten rand is.
AMOUNT_TOLERANCE = Decimal("0.05")

RECORDED = "RECORDED"
AMOUNT_DIFFERS = "AMOUNT_DIFFERS"
NOT_RECORDED = "NOT_RECORDED"
SETTLED_HERE = "SETTLED_HERE"


def _dec(value: Any) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - an unreadable figure is reported, not raised
        return None


def _key(reference: Any) -> str:
    """
    Compare document numbers the way a person does.

    "INV 40156", "inv-40156" and "40156" are one document to everybody
    except a string comparison, and a statement prints whichever form the
    supplier's system uses -- rarely the form on the invoice itself.
    """
    text = str(reference or "").strip().upper()
    for noise in ("INVOICE", "INV", "TAX", "NO.", "NO", "#", "-", "/", " ", ".", ":"):
        text = text.replace(noise, "")
    return text.lstrip("0") or text


def statement_lines_from_payload(payload) -> list[dict]:
    """
    Read the statement's rows out of an extraction payload.

    A statement's rows come through as line items, where `description` holds
    the document reference and `line_total` the amount. Rows with neither are
    dropped: a statement carries headings, subtotals and ageing buckets, and
    treating "120 DAYS" as an outstanding invoice would invent a liability.
    """
    rows: list[dict] = []
    for line in getattr(payload, "line_items", None) or []:
        reference = (getattr(line, "description", None) or "").strip()
        amount = _dec(getattr(line, "line_total", None))
        if not reference or amount is None:
            continue
        # Ageing buckets and totals are not documents.
        lowered = reference.lower()
        if any(word in lowered for word in (
            "total", "balance", "days", "current", "subtotal", "vat", "carried forward",
        )):
            continue
        rows.append({
            "reference": reference,
            "amount": float(amount),
            "statement_date": getattr(line, "page", None) and None,
            "confidence": getattr(line, "confidence", None),
        })
    return rows


def reconcile(
    db: Session,
    supplier_id: uuid.UUID,
    lines: list[dict],
    *,
    project_id: Optional[uuid.UUID] = None,
    statement_total: Optional[float] = None,
    statement_date: Optional[date] = None,
) -> dict:
    """
    Compare a statement's lines with this supplier's invoices and payments.

    `project_id` scopes the comparison when it is given, and it should be:
    a supplier delivers to several projects, and a statement that covers
    more than one of them is reconciled per project so that what is reported
    as missing is missing from somewhere a person can act on. Without it the
    comparison runs across every project the caller is entitled to see,
    which the API layer enforces before calling in.

    Nothing is written. Every figure returned is read from existing rows.
    """
    supplier = db.get(Supplier, supplier_id)
    if supplier is None:
        raise NotFoundError(f"Supplier {supplier_id} not found.")
    if not lines:
        raise ValidationError(
            "No statement lines were supplied, so there is nothing to reconcile. A "
            "statement with no readable lines needs its figures captured by hand."
        )

    query = db.query(Invoice).filter(Invoice.supplier_id == supplier_id)
    if project_id is not None:
        query = query.filter(Invoice.project_id == project_id)
    ours = query.all()

    by_key: dict[str, list[Invoice]] = {}
    for invoice in ours:
        by_key.setdefault(_key(invoice.invoice_number), []).append(invoice)

    paid_by_invoice: dict[uuid.UUID, Decimal] = {}
    if ours:
        rows = (
            db.query(Payment.invoice_id, func.coalesce(func.sum(Payment.amount_paid), 0))
            .filter(
                Payment.invoice_id.in_([i.id for i in ours]),
                # A pending payment is a request, not a settlement. Counting
                # one would report an invoice as settled before the money
                # moved -- the same mistake as trusting a PAID stamp.
                Payment.status.in_([PaymentStatus.APPROVED, PaymentStatus.PAID]),
            )
            .group_by(Payment.invoice_id)
            .all()
        )
        paid_by_invoice = {invoice_id: _dec(total) or Decimal("0") for invoice_id, total in rows}

    findings: list[dict] = []
    seen_ids: set[uuid.UUID] = set()
    claimed_total = Decimal("0")

    for line in lines:
        reference = str(line.get("reference") or "").strip()
        amount = _dec(line.get("amount"))
        if not reference or amount is None:
            continue
        claimed_total += amount
        candidates = by_key.get(_key(reference), [])

        if not candidates:
            findings.append({
                "reference": reference,
                "statement_amount": float(amount),
                "status": NOT_RECORDED,
                "invoice_id": None,
                "our_amount": None,
                "difference": None,
                "message": (
                    f"{supplier.name} is claiming {reference} and this system has no "
                    f"record of it. Capture the invoice if it is genuine — until it is "
                    f"captured the project cost is understated by this amount."
                ),
            })
            continue

        # More than one invoice with the same number for one supplier should
        # not happen and is reported rather than resolved by picking one.
        invoice = candidates[0]
        seen_ids.add(invoice.id)
        ours_amount = _dec(invoice.total_amount) or Decimal("0")
        difference = (amount - ours_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        settled = paid_by_invoice.get(invoice.id, Decimal("0")) >= ours_amount - AMOUNT_TOLERANCE

        if abs(difference) > AMOUNT_TOLERANCE:
            status = AMOUNT_DIFFERS
            message = (
                f"{reference}: the statement says {amount}, this system holds "
                f"{ours_amount} — a difference of {difference}. Check the document "
                f"before either figure is changed."
            )
        elif settled:
            status = SETTLED_HERE
            message = (
                f"{reference} is recorded here and our payment records settle it. The "
                f"statement still shows it outstanding, so the supplier's account is "
                f"behind — this is not evidence that a payment is owed."
            )
        else:
            status = RECORDED
            message = f"{reference} is recorded here for the same amount."

        findings.append({
            "reference": reference,
            "statement_amount": float(amount),
            "status": status,
            "invoice_id": str(invoice.id),
            "our_amount": float(ours_amount),
            "difference": float(difference),
            "duplicates_here": len(candidates) if len(candidates) > 1 else None,
            "message": message,
        })

    # The other direction: what we hold that the statement does not mention.
    # A credit note is excluded — a supplier does not list their own credits
    # as outstanding, so its absence says nothing.
    not_on_statement = [
        {
            "invoice_id": str(i.id),
            "invoice_number": i.invoice_number,
            "our_amount": float(i.total_amount),
            "invoice_date": i.invoice_date.isoformat() if i.invoice_date else None,
            "settled": bool(
                paid_by_invoice.get(i.id, Decimal("0")) >= (_dec(i.total_amount) or Decimal("0")) - AMOUNT_TOLERANCE
            ),
        }
        for i in ours
        if i.id not in seen_ids and i.document_kind != "CREDIT_NOTE"
    ]

    counts = {
        status: sum(1 for f in findings if f["status"] == status)
        for status in (RECORDED, AMOUNT_DIFFERS, NOT_RECORDED, SETTLED_HERE)
    }
    # start= is not optional: sum() over an empty sequence returns the int 0,
    # and 0.quantize() raises. A supplier whose first statement arrives before
    # any of their invoices are captured is exactly that case, and it is the
    # case this feature exists to catch.
    our_outstanding = sum(
        (
            (_dec(i.total_amount) or Decimal("0"))
            - paid_by_invoice.get(i.id, Decimal("0"))
            for i in ours
        ),
        Decimal("0"),
    )
    declared = _dec(statement_total)

    return {
        "supplier_id": str(supplier_id),
        "supplier_name": supplier.name,
        "project_id": str(project_id) if project_id else None,
        "statement_date": statement_date.isoformat() if statement_date else None,
        "lines_examined": len(findings),
        "counts": counts,
        "findings": findings,
        "not_on_statement": not_on_statement,
        "statement_claimed_total": float(claimed_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "statement_declared_total": float(declared) if declared is not None else None,
        "our_outstanding_total": float(our_outstanding.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        "balance_difference": float(
            (claimed_total - our_outstanding).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ),
        "liability_created": False,
        "message": (
            f"{counts[NOT_RECORDED]} document(s) on this statement are not recorded here"
            + (f", and {counts[AMOUNT_DIFFERS]} disagree on the amount"
               if counts[AMOUNT_DIFFERS] else "")
            + ". No liability was created: a statement restates invoices that are "
              "already recorded, and posting it would double every one of them."
        ),
    }


def reconcile_document(
    db: Session, document, payload, *, project_id: Optional[uuid.UUID] = None,
) -> dict:
    """Reconcile an imported statement document without posting it."""
    supplier_id = document.supplier_id
    if supplier_id is None:
        raise ValidationError(
            "The supplier for this statement is not set, so there is no account to "
            "reconcile it against. Link the supplier first."
        )
    declared = payload.value("total_amount") if hasattr(payload, "value") else None
    raw_date = payload.value("issue_date") if hasattr(payload, "value") else None
    parsed_date = None
    if raw_date:
        try:
            parsed_date = date.fromisoformat(str(raw_date)[:10])
        except ValueError:
            parsed_date = None
    return reconcile(
        db, supplier_id, statement_lines_from_payload(payload),
        project_id=project_id or document.project_id,
        statement_total=declared,
        statement_date=parsed_date,
    )
