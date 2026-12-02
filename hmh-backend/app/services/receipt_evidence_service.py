"""
Does this receipt actually evidence a payment, and have we already recorded it?

Why this is separate
--------------------
Posting a receipt is the only place in the pipeline where a document creates a
**payment**, and therefore the only place where a mistake marks a supplier as
settled when they have not been paid. The two questions that decide it —
"is this really payment evidence?" and "have we already got this?" — are pure
functions of the extracted payload and the existing records, so they live here
where they can be tested exhaustively without posting anything.

The distinction this module exists to hold
------------------------------------------
A **receipt** is the record of money moving at the counter. A **PAID stamp** is
somebody's claim that money moved. The client's own paperwork contains three
PAID stamps and not a single receipt — and one of those stamps is on *their own
purchase order*, which is self-certification and evidences nothing at all.

So a document is not treated as payment evidence because it is labelled a
receipt, or because somebody stamped it. It has to carry the marks of a
completed transaction: a tender, a change amount, a payment method, a till or
terminal reference. Where it does not, it stays pending review rather than
posting — which is the instruction, and also the only safe default, because the
failure is silent: nobody notices an invoice wrongly marked paid until the
supplier chases it.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy.orm import Session

# Marks of a transaction that actually completed at a counter. Each of these
# only appears on a document once money has changed hands.
_SETTLEMENT_MARKERS = (
    "change due", "cash tendered", "tendered", "amount tendered",
    "cash received", "received with thanks", "paid in full", "settled",
    "card payment", "eft received", "payment received", "till ",
    "terminal id", "merchant id", "auth code", "approval code",
    "cash sale", "cash receipt", "till slip",
)

# Explicitly weak: present on documents that are *requesting* payment, not
# recording one. A pro-forma saying "payment required in advance" contains the
# word "payment" and evidences nothing.
_REQUEST_MARKERS = (
    "payment is required", "required in advance", "proof of payment can be emailed",
    "please pay", "payment due", "due on", "terms:", "pay before",
    "not a vat invoice", "no goods to be supplied", "quotation valid",
    "pro forma", "proforma", "quotation",
)

# A stamp is a claim, never evidence. Listed so the reason given back to the
# reviewer can name what was found rather than just refusing.
_STAMP_MARKERS = ("paid stamp", "stamped paid")

_PAYMENT_METHODS = ("cash", "card", "eft", "debit", "credit card", "speedpoint", "snapscan")


@dataclass
class PaymentEvidence:
    """Whether a document establishes that money moved, and on what basis."""

    establishes_payment: bool
    confidence: float
    basis: list[str] = field(default_factory=list)
    concerns: list[str] = field(default_factory=list)
    method: Optional[str] = None
    paid_amount: Optional[Decimal] = None
    paid_date: Optional[date] = None

    @property
    def reason(self) -> str:
        if self.establishes_payment:
            return "; ".join(self.basis)
        return "; ".join(self.concerns) or "No mark of a completed payment was found."


def _text_of(payload: Any) -> str:
    parts: list[str] = []
    raw = getattr(payload, "raw_text", None)
    if raw:
        parts.append(str(raw))
    for name in ("notes", "payment_method", "document_subtype", "terms"):
        try:
            value = payload.value(name)
        except Exception:                           # noqa: BLE001 - payload shapes vary
            value = None
        if value:
            parts.append(str(value))
    for line in getattr(payload, "line_items", None) or []:
        description = getattr(line, "description", None)
        if description:
            parts.append(str(description))
    return " ".join(parts).lower()


def _dec(value: Any) -> Optional[Decimal]:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:                               # noqa: BLE001
        return None


def assess_payment_evidence(payload: Any, *, document_type: str = "") -> PaymentEvidence:
    """
    Decide whether this document is evidence that money moved.

    Deliberately conservative. The cost of a false negative is a reviewer
    confirming by hand; the cost of a false positive is a supplier marked paid
    who was not, which surfaces only when they chase the debt.
    """
    text = _text_of(payload)
    basis: list[str] = []
    concerns: list[str] = []

    found_settlement = [m for m in _SETTLEMENT_MARKERS if m in text]
    found_request = [m for m in _REQUEST_MARKERS if m in text]
    found_stamp = [m for m in _STAMP_MARKERS if m in text]

    if found_settlement:
        basis.append(
            "the document carries the marks of a completed counter transaction ("
            + ", ".join(sorted(found_settlement)[:3])
            + ")"
        )
    if found_request:
        concerns.append(
            "the document asks for payment rather than recording one ("
            + ", ".join(sorted(found_request)[:3])
            + ")"
        )
    if found_stamp and not found_settlement:
        concerns.append(
            "a PAID stamp is a claim that money moved, not evidence of it — a "
            "bank record, an EFT confirmation or a supplier receipt is needed"
        )

    method = None
    for candidate in _PAYMENT_METHODS:
        if re.search(rf"\b{re.escape(candidate)}\b", text):
            method = candidate.upper().replace(" ", "_")
            break
    if method:
        basis.append(f"a payment method is stated ({method.lower()})")

    paid_amount = None
    for name in ("amount_paid", "paid_amount", "tendered", "total_amount"):
        try:
            paid_amount = _dec(payload.value(name))
        except Exception:                           # noqa: BLE001
            paid_amount = None
        if paid_amount is not None:
            break
    if paid_amount is None or paid_amount <= 0:
        concerns.append("no positive amount could be read, so there is nothing to settle")

    paid_date = None
    for name in ("payment_date", "issue_date"):
        try:
            value = payload.value(name)
        except Exception:                           # noqa: BLE001
            value = None
        if value:
            paid_date = value if isinstance(value, date) else None
            break

    # A document the classifier already called a RECEIPT is a signal, but on its
    # own it is only a guess about the layout — not an observation that money
    # moved. It raises confidence; it does not decide.
    is_receipt_type = (document_type or "").upper() == "RECEIPT"
    if is_receipt_type:
        basis.append("the document was classified as a receipt")

    establishes = bool(found_settlement) and paid_amount is not None and paid_amount > 0
    if found_request and not found_settlement:
        establishes = False

    confidence = 0.0
    if establishes:
        confidence = 0.6
        if len(found_settlement) > 1:
            confidence += 0.2
        if method:
            confidence += 0.1
        if is_receipt_type:
            confidence += 0.1
        confidence = min(confidence, 0.99)

    if not establishes and not concerns:
        concerns.append(
            "nothing on the document shows a completed payment — no tender, no "
            "change, no payment method and no till or terminal reference"
        )

    return PaymentEvidence(
        establishes_payment=establishes,
        confidence=round(confidence, 2),
        basis=basis,
        concerns=concerns,
        method=method,
        paid_amount=paid_amount,
        paid_date=paid_date,
    )


# ── Duplicate detection ───────────────────────────────────────────────────────

AMOUNT_TOLERANCE = Decimal("0.05")
DATE_WINDOW_DAYS = 3


def _normalise_reference(raw: Any) -> str:
    """Strip the decoration suppliers put around a document number."""
    text = str(raw or "").upper()
    for noise in ("RECEIPT", "RCPT", "INVOICE", "INV", "TAX", "NO.", "NO", "#"):
        text = text.replace(noise, " ")
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text.lstrip("0") or text


def find_matching_invoice(
    db: Session,
    *,
    project_id: uuid.UUID,
    supplier_id: uuid.UUID,
    reference: str,
    total: Decimal,
    issue_date: Optional[date] = None,
):
    """
    An invoice already on file that this receipt is settling rather than creating.

    A receipt for a purchase that was also invoiced is common: the counter issues
    a till slip and the account is invoiced at month end. Creating a second
    liability for it is the double-count this check prevents.

    Matching is on the **reference first** and only then on amount-and-date,
    because two genuine documents can carry identical totals — the client's batch
    contains exactly that, two pro-formas eleven days apart agreeing to the cent.
    """
    from app.models.invoice import Invoice

    candidates = (
        db.query(Invoice)
        .filter(
            Invoice.project_id == project_id,
            Invoice.supplier_id == supplier_id,
        )
        .all()
    )
    wanted = _normalise_reference(reference)

    for invoice in candidates:
        if wanted and _normalise_reference(invoice.invoice_number) == wanted:
            return invoice, "the receipt and the invoice carry the same document number"

    if issue_date is not None:
        for invoice in candidates:
            amount = _dec(invoice.total_amount)
            if amount is None or abs(amount - total) > AMOUNT_TOLERANCE:
                continue
            invoice_date = getattr(invoice, "invoice_date", None)
            if invoice_date is None:
                continue
            if abs((invoice_date - issue_date).days) <= DATE_WINDOW_DAYS:
                return invoice, (
                    "an invoice for the same supplier, the same amount and within "
                    f"{DATE_WINDOW_DAYS} days is already on file"
                )
    return None, ""


def find_existing_payment(
    db: Session,
    *,
    supplier_id: uuid.UUID,
    amount: Decimal,
    reference: str,
    invoice_id: Optional[uuid.UUID] = None,
    payment_date: Optional[date] = None,
):
    """
    A payment already recorded that this receipt would duplicate.

    Checked separately from the invoice, because the two can be out of step: an
    invoice may exist with no payment, or a payment may have been captured by
    hand before the receipt was scanned.
    """
    from app.models.payment import Payment

    q = db.query(Payment).filter(Payment.supplier_id == supplier_id)
    if invoice_id is not None:
        q = q.filter(Payment.invoice_id == invoice_id)

    wanted = _normalise_reference(reference)
    for payment in q.all():
        if wanted and _normalise_reference(getattr(payment, "payment_reference", "")) == wanted:
            return payment, "a payment with this reference is already recorded"
        paid = _dec(getattr(payment, "amount_paid", None))
        if paid is None or abs(paid - amount) > AMOUNT_TOLERANCE:
            continue
        when = getattr(payment, "payment_date", None)
        if payment_date is not None and when is not None:
            if abs((when - payment_date).days) <= DATE_WINDOW_DAYS:
                return payment, (
                    "a payment of the same amount to this supplier is already recorded "
                    f"within {DATE_WINDOW_DAYS} days"
                )
    return None, ""


def outstanding_on_invoice(db: Session, invoice) -> Decimal:
    """
    What is still owed on an invoice, after credits and after payments.

    Used so a receipt settling part of an invoice records a **partial** payment
    rather than overpaying it. Only APPROVED and PAID payments reduce the
    balance; a payment still awaiting approval is a request, not money gone.

    Credit notes reduce it too, which they did not until migration 0088. A
    supplier credit is money no longer owed, so an invoice part-credited and
    then paid in full was reading as part-unpaid for ever -- and a receipt
    settling the credited balance looked like an underpayment. Finding 13 of
    docs/FINANCIAL_INTEGRITY_AUDIT.md.
    """
    from app.models.enums import PaymentStatus
    from app.models.payment import Payment
    from app.services.credit_note_service import credited_on_invoice

    total = _dec(invoice.total_amount) or Decimal("0")

    # A credit note's own balance is not reduced by credits -- it *is* one.
    if not getattr(invoice, "is_credit_note", False):
        total -= credited_on_invoice(db, invoice.id)

    settled = Decimal("0")
    # Filtered in SQL against the enum members. A stringified comparison --
    # str(PaymentStatus.APPROVED) is "PaymentStatus.APPROVED" -- matches
    # nothing, so no payment would ever reduce the balance and a receipt
    # against an already-settled invoice would be accepted as a partial
    # payment. That is the double payment this whole module exists to stop.
    rows = (
        db.query(Payment)
        .filter(
            Payment.invoice_id == invoice.id,
            Payment.status.in_([PaymentStatus.APPROVED, PaymentStatus.PAID]),
        )
        .all()
    )
    for payment in rows:
        settled += _dec(getattr(payment, "amount_paid", None)) or Decimal("0")
    return (total - settled).quantize(Decimal("0.01"))
