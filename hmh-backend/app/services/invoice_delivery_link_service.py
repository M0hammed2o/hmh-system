"""
Reconcile supplier invoices against delivery notes, in either direction.

Why this exists
---------------
Every match the system could previously make was anchored on a purchase
order: `procurement_matching_service` matches invoice->PO and delivery->PO,
and `ai_import_matching_service.match_existing_invoice` looks for a record
with the same reference only so it can refuse a duplicate. Material bought
outside the system has no purchase order, so neither document had anything
to hang off and the two could never be related to each other.

The documents also arrive in no particular order. A delivery note may be
photographed on site in the morning and the invoice emailed a fortnight
later, or the other way round. So proposing works from whichever document
the user has: `propose_for_invoice` and `propose_for_delivery` are the same
scorer read from opposite ends, and neither one is the "real" direction.

What is deliberately NOT inferred
---------------------------------
Supplier and project are hard filters, not scored signals. One supplier's
invoice cannot cover another supplier's delivery, and crossing projects
would quietly breach the project isolation every other query in this
codebase enforces. A delivery that belongs on another project is a data
error to be corrected on the delivery, not a link to be proposed.

Money is scored only when it can actually be computed. `DeliveryItem` has a
quantity and no rate, so the value of a delivery is unknown unless its lines
came from a priced purchase-order line. Where that pricing is missing the
amount signal is left out of the score and the rationale says so, rather
than inventing a comparison and reporting a confidence built on it.

Nothing here is auto-confirmed on a fuzzy score. A link is confirmed
automatically only when the documents reference each other explicitly, which
is a fact read off the paper rather than a similarity, and only when the
caller asks for it. That follows the stance the import pipeline already
takes: "Deterministic policy verdict. AI confidence alone never sets this."

Payment is untouched. An invoice being matched to its delivery says the
goods arrived; it says nothing about whether anyone has been paid, which is
derived from Payment rows by `payment_service`.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import AuditAction
from app.models.invoice import Invoice
from app.models.invoice_delivery_link import (
    LINK_CONFIRMED, LINK_PROPOSED, LINK_REJECTED,
    InvoiceDeliveryAllocation, InvoiceDeliveryLink,
)
from app.services import audit_service
# Reused rather than reimplemented: these are the same reference and name
# comparisons the import pipeline already uses, and two slightly different
# notions of "the same document number" would be worse than one shared one.
from app.services.ai_import_matching_service import _normalise, _ref_key, _similarity

ENTITY = "INVOICE_DELIVERY_LINK"

# Above this a pair is worth showing.
#
# Set against what the realistic case actually scores. With no purchase
# order and no cross-reference — which is the whole situation this exists
# for — the available evidence is: same supplier, same project, same site,
# invoiced a day after delivery. That is 0.28, and the first threshold tried
# here was 0.35, which discarded it and left the feature useful only for
# documents that already quoted each other.
#
# 0.15 admits a pair whose timing is plausible and rejects one whose only
# relationship is that both documents exist for the same supplier on the
# same project: supplier and project are filters, not evidence, and a pair
# resting on nothing else scores 0.00.
PROPOSE_THRESHOLD = 0.15
# Two candidates closer together than this cannot be told apart, so neither
# is offered as the answer. Brief: flag for review rather than silently merge.
AMBIGUITY_MARGIN = 0.05


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    return value.date() if isinstance(value, datetime) else value


def _f(value) -> Optional[float]:
    return None if value is None else float(value)


# ── Scoring ───────────────────────────────────────────────────────────────────

@dataclass
class Signal:
    """One piece of evidence, with the words a reviewer reads."""
    name: str
    weight: float
    detail: str


@dataclass
class Score:
    total: float = 0.0
    signals: list[Signal] = field(default_factory=list)
    # True only for evidence read off the documents themselves, never for a
    # similarity. Gates automatic confirmation.
    explicit: bool = False
    # Evidence *against* the pair, held separately and applied in finalise().
    # Subtracting it as it is found would silently do nothing whenever it is
    # found before the positive signals: max(0, 0.0 - 0.30) is 0.0, and the
    # weights added afterwards then land on an unpenalised total. That is
    # exactly the bug this field exists to make impossible.
    penalty: float = 0.0

    def add(self, name: str, weight: float, detail: str) -> None:
        if weight <= 0:
            return
        self.total += weight
        self.signals.append(Signal(name, round(weight, 3), detail))

    def against(self, name: str, weight: float, detail: str) -> None:
        """Record evidence that argues against the pair."""
        self.penalty += weight
        self.signals.append(Signal(name, 0.0, detail))

    def finalise(self) -> "Score":
        self.total = round(max(0.0, min(self.total - self.penalty, 1.0)), 3)
        return self

    def as_rationale(self) -> dict:
        return {
            "signals": [{"name": s.name, "weight": s.weight, "detail": s.detail}
                        for s in self.signals],
            "explicit_reference": self.explicit,
        }


def _texts(*values: Optional[str]) -> str:
    """One searchable blob from a document's free-text fields."""
    return " ".join(_normalise(v) for v in values if v)


def _mentions(haystack_fields: Iterable[Optional[str]], reference: Optional[str]) -> bool:
    """
    Does any of these fields quote this document reference?

    Compared on the punctuation-stripped key, because "DN 89533", "89533" and
    "dn-89533" are the same number written three ways, and a supplier will
    use all three across one month of paperwork.
    """
    key = _ref_key(reference)
    if not key or len(key) < 4:
        # Two- and three-character references match far too much to be
        # treated as a quotation of anything.
        return False
    for value in haystack_fields:
        if value and key in _ref_key(value):
            return True
    return False


def _date_signal(score: Score, invoice: Invoice, delivery: Delivery) -> None:
    """
    How plausible the pair is on timing alone.

    Goods are normally delivered on or before the invoice that bills them, so
    a delivery that precedes the invoice is treated generously and one that
    follows it is treated with suspicion — not refused, because suppliers do
    invoice in advance, but not rewarded either.
    """
    inv_date = _as_date(invoice.invoice_date)
    del_date = _as_date(delivery.delivery_date)
    if not inv_date or not del_date:
        return
    gap = (inv_date - del_date).days
    if gap < 0:
        # Invoice predates the delivery.
        if gap >= -7:
            score.add("timing", 0.05,
                      f"invoiced {abs(gap)} day(s) before delivery, which happens when a "
                      f"supplier bills in advance")
        return
    if gap <= 2:
        score.add("timing", 0.20, f"delivered and invoiced within {gap} day(s)")
    elif gap <= 14:
        score.add("timing", 0.12, f"invoiced {gap} days after delivery")
    elif gap <= 45:
        # A month-end consolidated invoice lands here. Weighted close to the
        # fortnight case rather than as an afterthought, because billing a
        # month in arrears is a supplier's normal cycle, not a red flag.
        score.add("timing", 0.10, f"invoiced {gap} days after delivery, consistent with "
                                  f"a month-end statement")


def _amount_signal(score: Score, db: Session, invoice: Invoice, delivery: Delivery) -> None:
    """
    Compare the invoice total against the value of what was delivered.

    Only possible for delivery lines that came from a priced purchase-order
    line: DeliveryItem records a quantity and no rate. When no line can be
    priced the signal is omitted and the omission is stated, because a
    confidence that silently skipped the money check reads as though the
    money checked out.
    """
    from app.models.purchase_order import PurchaseOrderItem

    priced = Decimal("0")
    priced_lines = 0
    total_lines = 0
    for item in db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).all():
        total_lines += 1
        if not item.purchase_order_item_id:
            continue
        po_item = db.get(PurchaseOrderItem, item.purchase_order_item_id)
        # PurchaseOrderItem prices the line as `rate`; there is no unit_price.
        rate = po_item.rate if po_item else None
        if rate is None:
            continue
        priced += Decimal(str(item.quantity_received or 0)) * Decimal(str(rate))
        priced_lines += 1

    if not priced_lines or not total_lines:
        score.signals.append(Signal(
            "amount", 0.0,
            "not compared: delivered lines carry no price, so the value of this "
            "delivery is unknown",
        ))
        return
    if priced_lines < total_lines:
        score.signals.append(Signal(
            "amount", 0.0,
            f"not compared: only {priced_lines} of {total_lines} delivered lines are priced",
        ))
        return

    invoice_total = Decimal(str(invoice.total_amount or 0))
    if invoice_total <= 0 or priced <= 0:
        return
    # Compared against the excluding-VAT figure where one was captured; a
    # delivery is priced at line rates, which do not carry VAT.
    net = Decimal(str(invoice.subtotal_amount)) if invoice.subtotal_amount else invoice_total
    ratio = float(min(net, priced) / max(net, priced))
    if ratio >= 0.99:
        score.add("amount", 0.15, f"delivered value {priced:.2f} matches the invoice")
    elif ratio >= 0.90:
        score.add("amount", 0.08,
                  f"delivered value {priced:.2f} is within 10% of the invoice {net:.2f}")
    else:
        score.signals.append(Signal(
            "amount", 0.0,
            f"delivered value {priced:.2f} differs from the invoice {net:.2f}",
        ))


def _description_signal(score: Score, db: Session, invoice: Invoice, delivery: Delivery) -> None:
    """
    Weak, and only used when the invoice carries free text to compare against.

    A supplier invoice in this system is a header with a total and no lines,
    so there is nothing to match line-for-line. Notes captured at import
    sometimes quote the material, which is better than nothing and worth
    very little.
    """
    blob = _texts(invoice.notes)
    if not blob:
        return
    descriptions = [
        d for (d,) in db.query(DeliveryItem.description)
        .filter(DeliveryItem.delivery_id == delivery.id).all() if d
    ]
    if not descriptions:
        return
    best = max((_similarity(blob, d) for d in descriptions), default=0.0)
    if best >= 0.75:
        score.add("description", 0.10, "the invoice text names material on this delivery note")


def score_pair(db: Session, invoice: Invoice, delivery: Delivery) -> Score:
    """
    How strongly this invoice and this delivery note belong together.

    Supplier and project are assumed already equal — see `_candidate_query`.
    """
    score = Score()

    # ── Explicit cross-reference: a fact, not a resemblance ───────────────────
    invoice_refs = (invoice.notes, invoice.invoice_number)
    delivery_refs = (delivery.comments, delivery.delivery_number,
                     delivery.supplier_delivery_note_number)
    dn_number = delivery.supplier_delivery_note_number or delivery.delivery_number

    if _mentions(invoice_refs, dn_number):
        score.explicit = True
        score.add("explicit_reference", 0.60,
                  f"the invoice quotes delivery note {dn_number}")
    elif _mentions(delivery_refs, invoice.invoice_number):
        score.explicit = True
        score.add("explicit_reference", 0.60,
                  f"the delivery note quotes invoice {invoice.invoice_number}")

    # ── Same purchase order ───────────────────────────────────────────────────
    if invoice.purchase_order_id and invoice.purchase_order_id == delivery.purchase_order_id:
        score.add("shared_purchase_order", 0.25,
                  "both documents are against the same purchase order")
    elif (invoice.purchase_order_id and delivery.purchase_order_id
          and invoice.purchase_order_id != delivery.purchase_order_id):
        # Conflicting hard references: evidence against, never a silent merge.
        score.against("shared_purchase_order", 0.30,
                      "the two documents name different purchase orders")

    # ── Same site ─────────────────────────────────────────────────────────────
    if invoice.site_id and delivery.site_id and invoice.site_id == delivery.site_id:
        score.add("site", 0.08, "both record the same site")

    _date_signal(score, invoice, delivery)
    _amount_signal(score, db, invoice, delivery)
    _description_signal(score, db, invoice, delivery)

    return score.finalise()


# ── Candidate discovery ───────────────────────────────────────────────────────

def _decided_pairs(db: Session, *, invoice_id=None, delivery_id=None) -> set[tuple]:
    """
    Pairs a person has already ruled on, in either direction.

    A rejected link is kept precisely so it lands here: without it the
    matcher would raise the same wrong pair on its next run and the reviewer
    would have to reject it again, forever.
    """
    q = db.query(InvoiceDeliveryLink.invoice_id, InvoiceDeliveryLink.delivery_id)
    if invoice_id:
        q = q.filter(InvoiceDeliveryLink.invoice_id == invoice_id)
    if delivery_id:
        q = q.filter(InvoiceDeliveryLink.delivery_id == delivery_id)
    return {(i, d) for i, d in q.all()}


def _rank(scored: list[tuple[object, Score]]) -> list[tuple[object, Score, bool]]:
    """
    Order candidates and mark the ambiguous ones.

    Two candidates within AMBIGUITY_MARGIN of each other cannot be told
    apart by the evidence, so both are marked and neither is auto-confirmed.
    An explicit reference is exempt: a document that names another document
    is not in competition with one that merely resembles it.
    """
    ordered = sorted(scored, key=lambda pair: pair[1].total, reverse=True)
    out = []
    for index, (target, score) in enumerate(ordered):
        rival = None
        if index == 0 and len(ordered) > 1:
            rival = ordered[1][1]
        elif index > 0:
            rival = ordered[0][1]
        ambiguous = bool(
            rival is not None
            and not score.explicit
            and abs(rival.total - score.total) < AMBIGUITY_MARGIN
        )
        out.append((target, score, ambiguous))
    return out


def _upsert_proposal(
    db: Session, *, project_id: uuid.UUID, invoice_id: uuid.UUID, delivery_id: uuid.UUID,
    score: Score, ambiguous: bool, actor_id: Optional[uuid.UUID],
) -> InvoiceDeliveryLink:
    """
    Record a proposal, refreshing one that is already there.

    Re-running the matcher after new evidence arrives must update the score
    rather than collide with the unique pair index or stack a duplicate.
    A link a person has already decided is never overwritten.
    """
    existing = db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.invoice_id == invoice_id,
        InvoiceDeliveryLink.delivery_id == delivery_id,
    ).one_or_none()

    rationale = score.as_rationale()
    rationale["ambiguous"] = ambiguous
    method = "explicit_reference" if score.explicit else "scored"

    if existing:
        if existing.status != LINK_PROPOSED:
            return existing
        existing.confidence = score.total
        existing.method = method
        existing.rationale = rationale
        db.flush()
        return existing

    link = InvoiceDeliveryLink(
        project_id=project_id, invoice_id=invoice_id, delivery_id=delivery_id,
        status=LINK_PROPOSED, confidence=score.total, method=method,
        rationale=rationale, created_by=actor_id,
    )
    db.add(link)
    db.flush()
    return link


def propose_for_invoice(
    db: Session, invoice_id: uuid.UUID, *, actor_id: Optional[uuid.UUID] = None,
    limit: int = 10, auto_confirm_explicit: bool = False,
) -> list[InvoiceDeliveryLink]:
    """
    Find the delivery notes this invoice is likely to cover.

    The user should not have to search hundreds of delivery notes by hand,
    which is the whole point; equally they should not be handed a list of
    everything the supplier ever delivered, so weak pairs are not recorded.
    """
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError("Invoice not found.")
    return _propose(
        db, invoice=invoice,
        deliveries=db.query(Delivery).filter(
            Delivery.supplier_id == invoice.supplier_id,
            Delivery.project_id == invoice.project_id,
        ).all(),
        invoices=None, actor_id=actor_id, limit=limit,
        auto_confirm_explicit=auto_confirm_explicit,
    )


def propose_for_delivery(
    db: Session, delivery_id: uuid.UUID, *, actor_id: Optional[uuid.UUID] = None,
    limit: int = 10, auto_confirm_explicit: bool = False,
) -> list[InvoiceDeliveryLink]:
    """
    Find the invoices that are likely to bill this delivery.

    The reverse of `propose_for_invoice`, and not an afterthought: a delivery
    note photographed on site routinely arrives weeks before the invoice, and
    recording it must not have to wait for one.
    """
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise NotFoundError("Delivery not found.")
    return _propose(
        db, invoice=None,
        deliveries=[delivery],
        invoices=db.query(Invoice).filter(
            Invoice.supplier_id == delivery.supplier_id,
            Invoice.project_id == delivery.project_id,
        ).all(),
        actor_id=actor_id, limit=limit, auto_confirm_explicit=auto_confirm_explicit,
    )


def _propose(
    db: Session, *, invoice: Optional[Invoice], deliveries: list[Delivery],
    invoices: Optional[list[Invoice]], actor_id: Optional[uuid.UUID], limit: int,
    auto_confirm_explicit: bool,
) -> list[InvoiceDeliveryLink]:
    """One scorer, read from whichever end the caller has."""
    anchor_is_invoice = invoice is not None
    delivery = deliveries[0] if not anchor_is_invoice else None

    decided = (_decided_pairs(db, invoice_id=invoice.id) if anchor_is_invoice
               else _decided_pairs(db, delivery_id=delivery.id))

    scored: list[tuple[object, Score]] = []
    if anchor_is_invoice:
        for candidate in deliveries:
            if (invoice.id, candidate.id) in decided:
                continue
            scored.append((candidate, score_pair(db, invoice, candidate)))
    else:
        for candidate in invoices or []:
            if (candidate.id, delivery.id) in decided:
                continue
            scored.append((candidate, score_pair(db, candidate, delivery)))

    results: list[InvoiceDeliveryLink] = []
    for target, score, ambiguous in _rank(scored)[:limit]:
        if score.total < PROPOSE_THRESHOLD:
            continue
        inv_id = invoice.id if anchor_is_invoice else target.id
        del_id = target.id if anchor_is_invoice else delivery.id
        project_id = invoice.project_id if anchor_is_invoice else delivery.project_id
        link = _upsert_proposal(
            db, project_id=project_id, invoice_id=inv_id, delivery_id=del_id,
            score=score, ambiguous=ambiguous, actor_id=actor_id,
        )
        # Auto-confirmation is for facts only: the documents name each other,
        # nothing else came close, and the caller asked for it.
        if (auto_confirm_explicit and score.explicit and not ambiguous
                and link.status == LINK_PROPOSED):
            _mark(db, link, LINK_CONFIRMED, actor_id,
                  notes="Confirmed automatically: the documents reference each other.")
        results.append(link)

    db.commit()
    for link in results:
        db.refresh(link)
    return results


# ── Decisions ─────────────────────────────────────────────────────────────────

def _mark(db: Session, link: InvoiceDeliveryLink, status: str,
          actor_id: Optional[uuid.UUID], *, notes: Optional[str] = None) -> None:
    before = link.status
    link.status = status
    link.decided_by = actor_id
    link.decided_at = _now()
    db.flush()
    audit_service.write_event(
        db, AuditAction.APPROVE if status == LINK_CONFIRMED else AuditAction.REJECT,
        ENTITY, actor_id=actor_id, entity_id=link.id,
        before_value={"status": before},
        after_value={"status": status, "invoice_id": str(link.invoice_id),
                     "delivery_id": str(link.delivery_id)},
        notes=notes,
    )


def _get_link(db: Session, link_id: uuid.UUID) -> InvoiceDeliveryLink:
    link = db.get(InvoiceDeliveryLink, link_id)
    if link is None:
        raise NotFoundError("Invoice-to-delivery link not found.")
    return link


def confirm_link(db: Session, link_id: uuid.UUID, actor_id: uuid.UUID) -> InvoiceDeliveryLink:
    """Accept a proposal, or revive one that was rejected by mistake."""
    link = _get_link(db, link_id)
    if link.status == LINK_CONFIRMED:
        raise ConflictError("This invoice and delivery note are already linked.")
    _mark(db, link, LINK_CONFIRMED, actor_id)
    db.commit(); db.refresh(link)
    return link


def reject_link(db: Session, link_id: uuid.UUID, actor_id: uuid.UUID,
                reason: Optional[str] = None) -> InvoiceDeliveryLink:
    """
    Rule a pair out.

    The row survives rejection so the matcher does not raise it again, which
    is also why this is not a delete.
    """
    link = _get_link(db, link_id)
    if link.status == LINK_REJECTED:
        raise ConflictError("This proposal has already been rejected.")
    # Allocations describe a relationship that no longer exists.
    db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == link.id).delete(synchronize_session=False)
    _mark(db, link, LINK_REJECTED, actor_id, notes=reason)
    db.commit(); db.refresh(link)
    return link


def create_manual_link(db: Session, invoice_id: uuid.UUID, delivery_id: uuid.UUID,
                       actor_id: uuid.UUID) -> InvoiceDeliveryLink:
    """
    Link two documents by hand, when the matcher did not or could not.

    Confirmed immediately, because a person choosing two specific documents
    is the decision the review step exists to obtain. Confidence stays NULL:
    there is no model behind a human judgement and 1.0 would claim one,
    outranking every piece of real evidence in the list.
    """
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError("Invoice not found.")
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise NotFoundError("Delivery not found.")

    if invoice.supplier_id != delivery.supplier_id:
        raise ValidationError(
            "This invoice and this delivery note are from different suppliers, so one "
            "cannot be billing for the other. Correct the supplier on whichever document "
            "has it wrong."
        )
    if invoice.project_id != delivery.project_id:
        raise ValidationError(
            "This invoice and this delivery note belong to different projects. Move the "
            "document that is on the wrong project before linking them, so project costs "
            "stay with the project that incurred them."
        )

    existing = db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.invoice_id == invoice_id,
        InvoiceDeliveryLink.delivery_id == delivery_id,
    ).one_or_none()
    if existing:
        if existing.status == LINK_CONFIRMED:
            raise ConflictError("This invoice and delivery note are already linked.")
        # A proposal or an earlier rejection being confirmed by hand.
        existing.method = "manual"
        existing.confidence = None
        _mark(db, existing, LINK_CONFIRMED, actor_id, notes="Linked by hand.")
        db.commit(); db.refresh(existing)
        return existing

    link = InvoiceDeliveryLink(
        project_id=invoice.project_id, invoice_id=invoice_id, delivery_id=delivery_id,
        status=LINK_CONFIRMED, confidence=None, method="manual",
        rationale={"signals": [], "explicit_reference": False, "ambiguous": False},
        created_by=actor_id, decided_by=actor_id, decided_at=_now(),
    )
    db.add(link); db.flush()
    audit_service.write_event(
        db, AuditAction.CREATE, ENTITY, actor_id=actor_id, entity_id=link.id,
        after_value={"invoice_id": str(invoice_id), "delivery_id": str(delivery_id),
                     "method": "manual"},
        notes="Linked by hand.",
    )
    db.commit(); db.refresh(link)
    return link


# ── Line-item allocation ──────────────────────────────────────────────────────

def _confirmed_allocated_quantity(
    db: Session, delivery_item_id: uuid.UUID, *, excluding_link_id: Optional[uuid.UUID] = None,
) -> float:
    """How much of this delivered line other confirmed invoices already claim."""
    rows = (
        db.query(InvoiceDeliveryAllocation.allocated_quantity)
        .join(InvoiceDeliveryLink, InvoiceDeliveryLink.id == InvoiceDeliveryAllocation.link_id)
        .filter(
            InvoiceDeliveryAllocation.delivery_item_id == delivery_item_id,
            InvoiceDeliveryLink.status == LINK_CONFIRMED,
        )
    )
    if excluding_link_id:
        rows = rows.filter(InvoiceDeliveryAllocation.link_id != excluding_link_id)
    return float(sum(Decimal(str(q)) for (q,) in rows.all() if q is not None))


def set_allocations(
    db: Session, link_id: uuid.UUID, allocations: list[dict], actor_id: uuid.UUID,
) -> InvoiceDeliveryLink:
    """
    Say which delivered lines this invoice covers, and how much of each.

    Replaces the link's allocations outright rather than merging: the caller
    sends the state it wants, and a line left out is a line deliberately
    removed. Merging would make "clear this allocation" impossible to express.

    Over-allocation is refused. Letting two invoices each claim the same
    delivered quantity is how the same purchase gets into project cost twice,
    and the invoice total is already counted in full against the project — so
    the refusal names both figures rather than rounding the problem away.
    """
    link = _get_link(db, link_id)
    if link.status == LINK_REJECTED:
        raise ValidationError(
            "This link has been rejected, so there is nothing to allocate against. "
            "Confirm the link first if the rejection was a mistake."
        )

    lines = {
        item.id: item for item in
        db.query(DeliveryItem).filter(DeliveryItem.delivery_id == link.delivery_id).all()
    }

    prepared = []
    for raw in allocations:
        item_id = raw.get("delivery_item_id")
        if item_id is None:
            raise ValidationError("Each allocation must name a delivered line.")
        item_id = uuid.UUID(str(item_id))
        item = lines.get(item_id)
        if item is None:
            raise ValidationError(
                "One of the allocated lines is not on this delivery note. An invoice can "
                "only be allocated against the lines of the delivery it is linked to."
            )
        quantity = raw.get("allocated_quantity")
        amount = raw.get("allocated_amount")
        if quantity is None and amount is None:
            raise ValidationError(
                f"The allocation for \"{item.description}\" records neither a quantity nor "
                f"an amount, so it says nothing about what this invoice covers."
            )
        if quantity is not None:
            quantity = float(quantity)
            if quantity <= 0:
                raise ValidationError(
                    f"The allocated quantity for \"{item.description}\" is {quantity}. "
                    f"Remove the line instead of allocating nothing to it."
                )
            received = float(item.quantity_received or 0)
            claimed_elsewhere = _confirmed_allocated_quantity(
                db, item_id, excluding_link_id=link.id)
            if link.status == LINK_CONFIRMED and quantity + claimed_elsewhere > received + 1e-6:
                raise ValidationError(
                    f"\"{item.description}\" had {received:g} delivered, and other confirmed "
                    f"invoices already account for {claimed_elsewhere:g}. Allocating a "
                    f"further {quantity:g} would bill more than was ever received."
                )
        if amount is not None:
            amount = float(amount)
            if amount < 0:
                raise ValidationError(
                    f"The allocated amount for \"{item.description}\" is negative. "
                    f"A credit belongs on a credit note, not on an allocation."
                )
        prepared.append({"delivery_item_id": item_id, "allocated_quantity": quantity,
                         "allocated_amount": amount, "notes": raw.get("notes")})

    seen = [p["delivery_item_id"] for p in prepared]
    if len(seen) != len(set(seen)):
        raise ValidationError(
            "The same delivered line appears twice in this allocation. Combine them into "
            "one line rather than sending two."
        )

    before = [
        {"delivery_item_id": str(a.delivery_item_id),
         "allocated_quantity": _f(a.allocated_quantity),
         "allocated_amount": _f(a.allocated_amount)}
        for a in db.query(InvoiceDeliveryAllocation).filter(
            InvoiceDeliveryAllocation.link_id == link.id).all()
    ]
    db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == link.id).delete(synchronize_session=False)
    for row in prepared:
        db.add(InvoiceDeliveryAllocation(link_id=link.id, created_at=_now(), **row))
    db.flush()

    audit_service.write_event(
        db, AuditAction.UPDATE, ENTITY, actor_id=actor_id, entity_id=link.id,
        before_value={"allocations": before},
        after_value={"allocations": [
            {"delivery_item_id": str(r["delivery_item_id"]),
             "allocated_quantity": r["allocated_quantity"],
             "allocated_amount": r["allocated_amount"]} for r in prepared]},
        notes="Line allocation set.",
    )
    db.commit(); db.refresh(link)
    return link


# ── Derived state ─────────────────────────────────────────────────────────────

# Reconciliation states, derived and never stored. Storing them would create
# a second source of truth that drifts the moment a link is confirmed, and
# every one of these is a pure function of the links that exist right now.
AWAITING_INVOICE = "AWAITING_INVOICE"
AWAITING_DELIVERY_NOTE = "AWAITING_DELIVERY_NOTE"
PARTIALLY_INVOICED = "PARTIALLY_INVOICED"
FULLY_INVOICED = "FULLY_INVOICED"
PARTIALLY_DELIVERED = "PARTIALLY_DELIVERED"
FULLY_DELIVERED = "FULLY_DELIVERED"
RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"
DISCREPANCY_DETECTED = "DISCREPANCY_DETECTED"


def _link_counts(db: Session, **filters) -> tuple[int, int]:
    q = db.query(InvoiceDeliveryLink).filter_by(**filters)
    confirmed = q.filter(InvoiceDeliveryLink.status == LINK_CONFIRMED).count()
    proposed = q.filter(InvoiceDeliveryLink.status == LINK_PROPOSED).count()
    return confirmed, proposed


def delivery_reconciliation(db: Session, delivery_id: uuid.UUID) -> dict:
    """
    How far this delivery note has been accounted for by invoices.

    Delivery and invoice state are reported separately and stay separate: a
    delivery note arriving is not evidence that anyone has been billed, and
    an invoice arriving is not evidence that anything was delivered. Payment
    is a third question again and is not answered here.
    """
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise NotFoundError("Delivery not found.")

    confirmed, proposed = _link_counts(db, delivery_id=delivery_id)
    items = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery_id).all()

    lines = []
    fully, partly, over = 0, 0, 0
    for item in items:
        received = float(item.quantity_received or 0)
        claimed = _confirmed_allocated_quantity(db, item.id)
        if received > 0 and claimed > received + 1e-6:
            state, over = "OVER_INVOICED", over + 1
        elif received > 0 and claimed >= received - 1e-6:
            state, fully = "FULLY_INVOICED", fully + 1
        elif claimed > 0:
            state, partly = "PARTIALLY_INVOICED", partly + 1
        else:
            state = "NOT_INVOICED"
        lines.append({
            "delivery_item_id": str(item.id), "description": item.description,
            "quantity_received": received, "quantity_invoiced": claimed, "state": state,
        })

    if over:
        state = DISCREPANCY_DETECTED
    elif not confirmed:
        state = RECONCILIATION_REQUIRED if proposed else AWAITING_INVOICE
    elif items and fully == len(items):
        state = FULLY_INVOICED
    elif fully or partly:
        state = PARTIALLY_INVOICED
    else:
        # Linked at document level with no line detail recorded yet. Honest:
        # the relationship exists, the line-by-line account does not.
        state = PARTIALLY_INVOICED
    return {
        "delivery_id": str(delivery_id), "state": state,
        "confirmed_links": confirmed, "proposed_links": proposed,
        "lines": lines,
    }


def invoice_reconciliation(db: Session, invoice_id: uuid.UUID) -> dict:
    """What delivery evidence stands behind this invoice."""
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError("Invoice not found.")

    confirmed, proposed = _link_counts(db, invoice_id=invoice_id)
    allocated = db.query(InvoiceDeliveryAllocation).join(
        InvoiceDeliveryLink, InvoiceDeliveryLink.id == InvoiceDeliveryAllocation.link_id,
    ).filter(
        InvoiceDeliveryLink.invoice_id == invoice_id,
        InvoiceDeliveryLink.status == LINK_CONFIRMED,
    ).count()

    if not confirmed:
        state = RECONCILIATION_REQUIRED if proposed else AWAITING_DELIVERY_NOTE
    elif allocated:
        state = FULLY_DELIVERED
    else:
        state = PARTIALLY_DELIVERED
    return {
        "invoice_id": str(invoice_id), "state": state,
        "confirmed_links": confirmed, "proposed_links": proposed,
        "allocated_lines": allocated,
    }


# ── Listings ──────────────────────────────────────────────────────────────────

def links_for_invoice(db: Session, invoice_id: uuid.UUID) -> list[InvoiceDeliveryLink]:
    return db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.invoice_id == invoice_id,
    ).order_by(InvoiceDeliveryLink.confidence.desc().nullsfirst()).all()


def links_for_delivery(db: Session, delivery_id: uuid.UUID) -> list[InvoiceDeliveryLink]:
    return db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.delivery_id == delivery_id,
    ).order_by(InvoiceDeliveryLink.confidence.desc().nullsfirst()).all()


def unmatched_invoices(db: Session, project_id: uuid.UUID) -> list[Invoice]:
    """
    Invoices with no delivery note behind them.

    "Unmatched" means no confirmed link: a pending proposal is not evidence
    of anything, and an invoice sitting on a guess still needs a human.
    """
    linked = db.query(InvoiceDeliveryLink.invoice_id).filter(
        InvoiceDeliveryLink.project_id == project_id,
        InvoiceDeliveryLink.status == LINK_CONFIRMED,
    ).subquery()
    return db.query(Invoice).filter(
        Invoice.project_id == project_id,
        Invoice.id.notin_(linked),
    ).order_by(Invoice.invoice_date.desc().nullslast()).all()


def unmatched_deliveries(db: Session, project_id: uuid.UUID) -> list[Delivery]:
    """Delivery notes nobody has billed yet, as far as this system can see."""
    linked = db.query(InvoiceDeliveryLink.delivery_id).filter(
        InvoiceDeliveryLink.project_id == project_id,
        InvoiceDeliveryLink.status == LINK_CONFIRMED,
    ).subquery()
    return db.query(Delivery).filter(
        Delivery.project_id == project_id,
        Delivery.id.notin_(linked),
    ).order_by(Delivery.delivery_date.desc()).all()


def pending_proposals(db: Session, project_id: uuid.UUID) -> list[InvoiceDeliveryLink]:
    """The review queue: everything the matcher suggested and nobody has ruled on."""
    return db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.project_id == project_id,
        InvoiceDeliveryLink.status == LINK_PROPOSED,
    ).order_by(InvoiceDeliveryLink.confidence.desc().nullslast()).all()
