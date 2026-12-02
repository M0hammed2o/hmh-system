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
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from sqlalchemy import and_, not_, or_
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import AuditAction
from app.core.logging_config import get_logger
from app.models.invoice import Invoice
from app.models.invoice_item import DELIVERABLE_LINE_TYPES, InvoiceItem
from app.models.invoice_delivery_link import (
    LINK_CONFIRMED, LINK_PROPOSED, LINK_REJECTED,
    InvoiceDeliveryAllocation, InvoiceDeliveryLink,
)
from app.services import audit_service
# Reused rather than reimplemented: these are the same reference and name
# comparisons the import pipeline already uses, and two slightly different
# notions of "the same document number" would be worse than one shared one.
from app.services.ai_import_matching_service import _normalise, _ref_key, _similarity

logger = get_logger(__name__)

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

    Compared on the punctuation-stripped key, because "DN 40258", "40258" and
    "dn-40258" are the same number written three ways, and a supplier will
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


def _has_confirmed_link(
    db: Session, *, invoice_id: uuid.UUID, delivery_id: uuid.UUID,
) -> bool:
    """
    Is either of these two documents already confirmed against something else?

    Asked of both ends, because the exposure runs both ways: an invoice already
    settled by one delivery note should not silently absorb a second, and a
    delivery note already billed by one invoice should not silently settle
    another. The pair being considered is excluded, so re-running the matcher
    over a link that is already confirmed does not count itself.
    """
    return db.query(
        db.query(InvoiceDeliveryLink)
        .filter(
            InvoiceDeliveryLink.status == LINK_CONFIRMED,
            or_(
                InvoiceDeliveryLink.invoice_id == invoice_id,
                InvoiceDeliveryLink.delivery_id == delivery_id,
            ),
            not_(and_(
                InvoiceDeliveryLink.invoice_id == invoice_id,
                InvoiceDeliveryLink.delivery_id == delivery_id,
            )),
        )
        .exists()
    ).scalar()


def _rank(scored: list[tuple[object, Score]]) -> list[tuple[object, Score, bool]]:
    """
    Order candidates and mark the ambiguous ones.

    Two candidates within AMBIGUITY_MARGIN of each other cannot be told
    apart by the evidence, so both are marked and neither is auto-confirmed.

    An explicit reference is exempt from that -- but only while it is the
    **only** explicit candidate. The original rule said a document that names
    another document is not in competition with one that merely resembles it,
    which is true and is not the whole story: it is very much in competition
    with a second document that names the same thing. A part-invoice and a
    re-issue both quoting one delivery note are two facts that cannot both be
    acted on, and the importer now copies the printed row text into the field
    the matcher reads, so that pair arises more often than it used to. Two
    references to the same document is ambiguity, and ambiguity stays a
    proposal.
    """
    ordered = sorted(scored, key=lambda pair: pair[1].total, reverse=True)
    explicit_count = sum(1 for _, score in ordered if score.explicit)
    out = []
    for index, (target, score) in enumerate(ordered):
        rival = None
        if index == 0 and len(ordered) > 1:
            rival = ordered[1][1]
        elif index > 0:
            rival = ordered[0][1]
        exempt = score.explicit and explicit_count == 1
        ambiguous = bool(
            rival is not None
            and not exempt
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
        # Credit notes are excluded here for the same reason rematch_project
        # excludes them on the forward pass: matching one against a delivery
        # note as though it were an invoice shows the material as paid for
        # twice. The forward pass had the filter and this one did not, so a
        # credit note whose notes happened to quote the delivery number scored
        # as an explicit reference and — because rematch_project confirms
        # explicit matches automatically — was linked with no human in the loop.
        invoices=db.query(Invoice).filter(
            Invoice.supplier_id == delivery.supplier_id,
            Invoice.project_id == delivery.project_id,
            Invoice.document_kind != "CREDIT_NOTE",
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
        # nothing else came close, the caller asked for it -- and neither
        # document is already committed to something else.
        #
        # That last condition is the one that was missing. One delivery note
        # can legitimately be billed by two invoices, so a second link must not
        # be refused; but confirming it automatically lets the same delivered
        # materials settle twice, with nobody having looked. The reference is
        # still a fact, so the link is still raised -- as a proposal, for a
        # person to decide. A reference now fires far more often than it used
        # to, because the importer copies the printed row text into the field
        # the matcher reads, which is exactly why this needs a guard rather
        # than trust.
        already_committed = _has_confirmed_link(
            db, invoice_id=inv_id, delivery_id=del_id,
        )
        if (auto_confirm_explicit and score.explicit and not ambiguous
                and not already_committed and link.status == LINK_PROPOSED):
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


def assert_allocations_within_limits(db: Session, link: InvoiceDeliveryLink) -> None:
    """
    Re-check a link's existing allocations against what was delivered and invoiced.

    The over-allocation guards in `set_allocations` are gated on the link
    already being CONFIRMED, which is right while a link is only a proposal:
    a suggestion that happens to over-claim should not be refused outright, it
    should be correctable. But it left a hole on the ordinary path a person
    actually takes --

        propose  ->  set allocations  ->  confirm

    -- because nothing re-checked the allocations when the status changed. A
    link could be proposed, allocated 200 bags against 50 delivered, and then
    confirmed, at which point the over-allocation became real and permanent:
    the delivery reports OVER_INVOICED after the fact, and a legitimate second
    invoice for the remaining bags is refused because 200 is already claimed.

    Called by `confirm_link` before the status moves. Raises ValidationError
    naming both figures, so the fix is obvious from the message.
    """
    allocations = (
        db.query(InvoiceDeliveryAllocation)
        .filter(InvoiceDeliveryAllocation.link_id == link.id)
        .all()
    )
    if not allocations:
        return

    # Delivery side: everything claimed against each delivered line, by this
    # link and by every other confirmed one.
    by_delivery_item: dict = {}
    for row in allocations:
        if row.allocated_quantity is None:
            continue
        by_delivery_item.setdefault(row.delivery_item_id, 0.0)
        by_delivery_item[row.delivery_item_id] += float(row.allocated_quantity)

    for delivery_item_id, requested in by_delivery_item.items():
        item = db.get(DeliveryItem, delivery_item_id)
        if item is None:
            continue
        received = float(item.quantity_received or 0)
        claimed_elsewhere = _confirmed_allocated_quantity(
            db, delivery_item_id, excluding_link_id=link.id
        )
        if requested + claimed_elsewhere > received + 1e-6:
            raise ValidationError(
                f"This link cannot be confirmed: it allocates {requested:g} of "
                f"\"{item.description}\", {received:g} was delivered"
                + (
                    f", and other confirmed invoices already account for "
                    f"{claimed_elsewhere:g}"
                    if claimed_elsewhere else ""
                )
                + ". Correct the allocation before confirming it."
            )

    # Invoice side: the same question from the other document.
    by_invoice_item: dict = {}
    for row in allocations:
        if row.invoice_item_id is None or row.allocated_quantity is None:
            continue
        by_invoice_item.setdefault(row.invoice_item_id, 0.0)
        by_invoice_item[row.invoice_item_id] += float(row.allocated_quantity)

    for invoice_item_id, requested in by_invoice_item.items():
        invoice_item = db.get(InvoiceItem, invoice_item_id)
        if invoice_item is None or invoice_item.quantity is None:
            continue
        already = _confirmed_invoiced_quantity(
            db, invoice_item_id, excluding_link_id=link.id
        )
        invoiced = float(invoice_item.quantity)
        if requested + already > invoiced + 1e-6:
            raise ValidationError(
                f"This link cannot be confirmed: it reconciles {requested:g} against "
                f"\"{invoice_item.description}\", which was invoiced for {invoiced:g}"
                + (f" with {already:g} already reconciled" if already else "")
                + ". Correct the allocation before confirming it."
            )


def confirm_link(db: Session, link_id: uuid.UUID, actor_id: uuid.UUID) -> InvoiceDeliveryLink:
    """Accept a proposal, or revive one that was rejected by mistake."""
    link = _get_link(db, link_id)
    if link.status == LINK_CONFIRMED:
        raise ConflictError("This invoice and delivery note are already linked.")
    # The over-allocation guards in set_allocations only bite once a link is
    # CONFIRMED, so allocations attached while it was a proposal have never
    # been checked. This is the moment they become real.
    assert_allocations_within_limits(db, link)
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


def _confirmed_invoiced_quantity(
    db: Session, invoice_item_id: uuid.UUID, *, excluding_link_id: Optional[uuid.UUID] = None,
) -> float:
    """
    How much of this invoiced line is already accounted for by delivered lines.

    The mirror of _confirmed_allocated_quantity. Both sides need the check:
    without this one, a single invoiced line of 50 bags could be matched
    against three separate delivery notes of 50 bags each and the system
    would report 150 bags reconciled against an invoice that billed 50.
    """
    rows = (
        db.query(InvoiceDeliveryAllocation.allocated_quantity)
        .join(InvoiceDeliveryLink, InvoiceDeliveryLink.id == InvoiceDeliveryAllocation.link_id)
        .filter(
            InvoiceDeliveryAllocation.invoice_item_id == invoice_item_id,
            InvoiceDeliveryLink.status == LINK_CONFIRMED,
        )
    )
    if excluding_link_id:
        rows = rows.filter(InvoiceDeliveryAllocation.link_id != excluding_link_id)
    return float(sum(Decimal(str(q)) for (q,) in rows.all() if q is not None))


# ── Units ─────────────────────────────────────────────────────────────────────

# Supplier invoices and delivery notes routinely measure the same material
# differently: an invoice bills 1 pallet, the delivery note records 50 bags.
# Only conversions that are definitional go in here. A "bag" is not a fixed
# weight across materials — a bag of cement is 50kg and a bag of lime is
# 25kg — so bags never convert to kilograms here, because getting that wrong
# silently restates a delivered quantity.
_UNIT_ALIASES: dict[str, str] = {
    "ea": "each", "each": "each", "unit": "each", "units": "each", "no": "each",
    "no.": "each", "pc": "each", "pcs": "each", "piece": "each", "pieces": "each",
    "kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg",
    "t": "tonne", "ton": "tonne", "tons": "tonne", "tonne": "tonne", "tonnes": "tonne",
    # "mt" is deliberately absent, and this is not an oversight.
    #
    # South African builders' merchants print "MT" for *metres* on timber — this
    # client's own quotations carry "340.8 MT" of roof batten and "19.2 MT" of
    # webs — while bulk, aggregate and shipping documents use "MT" for metric
    # tonnes. Both conventions appear in the same client's paperwork, and the
    # token alone cannot tell them apart.
    #
    # Mapping it to "tonne" (as this table did until the real documents were
    # read) converts a 340.8 metre batten order into 340 800 kg: a thousandfold
    # error on a structural material, arrived at silently and with a number
    # plausible enough to be believed. Leaving it uncanonicalised means it has no
    # entry in _UNIT_FACTORS and therefore never converts, while two "MT"
    # quantities still compare to each other as the same unit — which is the only
    # comparison that is safe without knowing which supplier printed it.
    "g": "g", "gram": "g", "grams": "g",
    "l": "litre", "lt": "litre", "ltr": "litre", "litre": "litre", "litres": "litre",
    "liter": "litre", "liters": "litre",
    "ml": "ml",
    "m": "m", "mtr": "m", "metre": "m", "metres": "m", "meter": "m", "meters": "m",
    "mm": "mm", "cm": "cm", "km": "km",
    "m2": "m2", "sqm": "m2", "m²": "m2",
    "m3": "m3", "cum": "m3", "m³": "m3",
    "bag": "bag", "bags": "bag",
    "roll": "roll", "rolls": "roll",
    "sheet": "sheet", "sheets": "sheet",
    "box": "box", "boxes": "box",
    "pack": "pack", "packs": "pack",
    "pallet": "pallet", "pallets": "pallet",
}

# Multipliers to a canonical unit within one dimension only.
_UNIT_FACTORS: dict[str, tuple[str, Decimal]] = {
    "kg": ("mass", Decimal("1")),
    "g": ("mass", Decimal("0.001")),
    "tonne": ("mass", Decimal("1000")),
    "litre": ("volume_l", Decimal("1")),
    "ml": ("volume_l", Decimal("0.001")),
    "m": ("length", Decimal("1")),
    "mm": ("length", Decimal("0.001")),
    "cm": ("length", Decimal("0.01")),
    "km": ("length", Decimal("1000")),
    "m2": ("area", Decimal("1")),
    "m3": ("volume_m3", Decimal("1")),
    "each": ("count", Decimal("1")),
}


def canonical_unit(unit: Optional[str]) -> Optional[str]:
    if not unit:
        return None
    return _UNIT_ALIASES.get(unit.strip().lower().rstrip("."), unit.strip().lower())


def convert_quantity(
    quantity: Optional[float], from_unit: Optional[str], to_unit: Optional[str],
) -> tuple[Optional[float], str]:
    """
    Express `quantity` in `to_unit`.

    Returns (value, basis). `basis` says what happened, and is reported to
    the user rather than hidden: "same unit", "converted", "assumed
    comparable" when neither side states a unit, or "incomparable" when the
    two units are not the same dimension. An incomparable pair returns None
    rather than a number — a converted figure nobody can justify is worse
    than no figure, because it will be believed.

    None is also returned when the conversion is valid but the result does
    not survive three decimal places, which used to yield 0.000. On a
    delivery line that reads as "nothing arrived", a different claim from
    "this cannot be shown at this scale".
    """
    if quantity is None:
        return None, "no quantity"
    source = canonical_unit(from_unit)
    target = canonical_unit(to_unit)
    if source == target:
        return quantity, "same unit"
    if source is None or target is None:
        # One side did not say. Common on handwritten delivery notes, and the
        # quantities are nearly always in the same unit, but that is an
        # assumption and is labelled as one.
        return quantity, "assumed comparable (one side states no unit)"
    src = _UNIT_FACTORS.get(source)
    dst = _UNIT_FACTORS.get(target)
    if src and dst and src[0] == dst[0]:
        exact = Decimal(str(quantity)) * src[1] / dst[1]
        # ROUND_HALF_UP, not Decimal's half-even default. A quantity that
        # rounds to an even digit instead of up is a cent of value on the
        # line that prices it.
        value = exact.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if value == 0 and exact != 0:
            # The conversion is real but the result does not survive three
            # decimal places -- 1 g expressed in tonnes is 0.000001. Returning
            # 0.000 reads as "nothing arrived", which on a delivery line is a
            # different claim from "this unit pair cannot be shown at this
            # scale". No material in this system hits it; a figure that means
            # the wrong thing still should not be returned.
            return None, (
                f"{quantity} {source} is {exact} {target}, which is too small to "
                f"express at this scale"
            )
        return float(value), f"converted {source} to {target}"
    return None, f"{source} and {target} are not comparable"


# ── Allocation ────────────────────────────────────────────────────────────────

def _lock_allocation_scope(
    db: Session, link: InvoiceDeliveryLink, delivery_item_ids: list[uuid.UUID],
) -> None:
    """
    Serialise concurrent allocation of the same delivered lines.

    Without this, two requests allocating against one delivered line both
    read the same "already claimed" figure, both find room, and both commit
    — the over-allocation check passes twice and the line ends up billed
    twice. The unique index cannot catch it, because the two allocations are
    on different links.

    Locks the link row first and then the delivered lines in id order. A
    fixed order is what stops two concurrent requests holding half of each
    other's locks.

    SELECT ... FOR UPDATE is PostgreSQL-specific and this system is
    PostgreSQL-only, but the dialect is checked rather than assumed: on
    SQLite the clause raises at compile time, and an exception here would
    turn a lock that is only an optimisation into a failed allocation. The
    over-allocation checks themselves do not depend on this function
    succeeding — without it they still run, just without serialisation
    against a simultaneous request.
    """
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return
    try:
        db.query(InvoiceDeliveryLink).filter(
            InvoiceDeliveryLink.id == link.id,
        ).with_for_update().all()
        if delivery_item_ids:
            db.query(DeliveryItem).filter(
                DeliveryItem.id.in_(sorted(delivery_item_ids, key=str)),
            ).order_by(DeliveryItem.id).with_for_update().all()
    except Exception:  # noqa: BLE001 - locking is an optimisation, not the check
        logger.warning(
            "invoice_delivery allocation could not take a row lock; the "
            "over-allocation check still ran but was not serialised.",
        )


def set_allocations(
    db: Session, link_id: uuid.UUID, allocations: list[dict], actor_id: uuid.UUID,
) -> InvoiceDeliveryLink:
    """
    Say which delivered lines this invoice covers, and how much of each.

    An allocation may name an invoice line as well as a delivered line. With
    `invoice_item_id` set it is a line-to-line reconciliation, and both sides
    are checked for over-allocation; without it, it is an allocation of the
    invoice as a whole against a delivered line, which is the only thing
    migration 0083 could express and is still the right record for a
    historical invoice that has no lines.

    Replaces the link's allocations outright rather than merging: the caller
    sends the state it wants, and a line left out is a line deliberately
    removed. Merging would make "clear this allocation" impossible to express.

    Over-allocation is refused on both sides. Letting two invoices each claim
    the same delivered quantity is how the same purchase gets into project
    cost twice; letting one invoiced line be satisfied by two full deliveries
    is how the system comes to believe 100 bags arrived against an invoice
    for 50. The refusal names both figures rather than rounding the problem
    away.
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
    invoice_lines = {
        item.id: item for item in
        db.query(InvoiceItem).filter(InvoiceItem.invoice_id == link.invoice_id).all()
    }

    _lock_allocation_scope(db, link, list(lines.keys()))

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

        invoice_item_id = raw.get("invoice_item_id")
        invoice_item = None
        if invoice_item_id is not None:
            invoice_item_id = uuid.UUID(str(invoice_item_id))
            invoice_item = invoice_lines.get(invoice_item_id)
            if invoice_item is None:
                raise ValidationError(
                    "One of the allocated invoice lines is not on this invoice. A line "
                    "can only be reconciled against the invoice it is linked to."
                )
            if invoice_item.line_type not in DELIVERABLE_LINE_TYPES:
                raise ValidationError(
                    f"\"{invoice_item.description}\" is a "
                    f"{invoice_item.line_type.replace('_', ' ').lower()} charge, not "
                    f"material. Nobody delivers one, so it cannot be reconciled against "
                    f"a delivery note — matching it would count a charge as goods "
                    f"received."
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
            # The invoice side of the same question.
            if invoice_item is not None and invoice_item.quantity is not None:
                invoiced, basis = convert_quantity(
                    float(invoice_item.quantity), invoice_item.unit, item.unit,
                )
                if invoiced is None:
                    raise ValidationError(
                        f"\"{invoice_item.description}\" is invoiced in "
                        f"{invoice_item.unit or 'no stated unit'} and delivered in "
                        f"{item.unit or 'no stated unit'} — {basis}. Allocate an amount "
                        f"rather than a quantity, or correct one of the units."
                    )
                already = _confirmed_invoiced_quantity(
                    db, invoice_item_id, excluding_link_id=link.id)
                if link.status == LINK_CONFIRMED and quantity + already > invoiced + 1e-6:
                    raise ValidationError(
                        f"\"{invoice_item.description}\" was invoiced for {invoiced:g} "
                        f"{canonical_unit(item.unit) or 'units'}, and deliveries already "
                        f"account for {already:g}. Allocating a further {quantity:g} would "
                        f"reconcile more than was invoiced."
                    )
        if amount is not None:
            amount = float(amount)
            if amount < 0:
                raise ValidationError(
                    f"The allocated amount for \"{item.description}\" is negative. "
                    f"A credit belongs on a credit note, not on an allocation."
                )
        prepared.append({"delivery_item_id": item_id, "invoice_item_id": invoice_item_id,
                         "allocated_quantity": quantity,
                         "allocated_amount": amount, "notes": raw.get("notes")})

    seen = [(p["delivery_item_id"], p["invoice_item_id"]) for p in prepared]
    if len(seen) != len(set(seen)):
        raise ValidationError(
            "The same delivered line appears twice against the same invoice line in this "
            "allocation. Combine them into one row rather than sending two."
        )
    # Within one request the per-row check above compares against what is
    # already committed, so a request that splits 60 across two rows of 30
    # against a line of 50 would pass both. Totalling the request closes that.
    for target_id, item in lines.items():
        requested = sum(
            p["allocated_quantity"] or 0 for p in prepared
            if p["delivery_item_id"] == target_id
        )
        if not requested:
            continue
        received = float(item.quantity_received or 0)
        claimed_elsewhere = _confirmed_allocated_quantity(
            db, target_id, excluding_link_id=link.id)
        if link.status == LINK_CONFIRMED and requested + claimed_elsewhere > received + 1e-6:
            raise ValidationError(
                f"This allocation claims {requested:g} of \"{item.description}\" across "
                f"several invoice lines, and {received:g} was delivered"
                + (f" with {claimed_elsewhere:g} already accounted for elsewhere"
                   if claimed_elsewhere else "")
                + ". Reduce the allocation to what actually arrived."
            )

    before = [
        {"delivery_item_id": str(a.delivery_item_id),
         "invoice_item_id": str(a.invoice_item_id) if a.invoice_item_id else None,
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
             "invoice_item_id": str(r["invoice_item_id"]) if r["invoice_item_id"] else None,
             "allocated_quantity": r["allocated_quantity"],
             "allocated_amount": r["allocated_amount"]} for r in prepared]},
        notes="Line allocation set.",
    )
    db.commit(); db.refresh(link)
    return link


# ── Line-to-line suggestion ───────────────────────────────────────────────────

# How good a description match has to be before the two lines are suggested
# as the same material. Below this the pair is left out entirely rather than
# shown as a weak guess: a wrong line suggestion is accepted faster than it
# is checked, and it moves real money.
LINE_MATCH_THRESHOLD = 0.55


def suggest_line_allocations(db: Session, link_id: uuid.UUID) -> dict:
    """
    Propose which invoice line pays for which delivered line.

    Greedy on description similarity, strongest pair first, each line used
    once. Not an optimal assignment, deliberately: an optimal solver would
    pair two mediocre matches to improve a total score, which reads as
    arbitrary to the person checking it, and this list exists to be checked.

    Quantity is reported, never used to force a pairing — a partial delivery
    is exactly the case where the quantities differ and the lines still
    belong together. Price is reported the same way, because a price
    discrepancy is a finding, not a reason to deny the match.

    Nothing is written. The result is a suggestion for set_allocations.
    """
    link = _get_link(db, link_id)
    invoice_lines = [
        i for i in db.query(InvoiceItem).filter(
            InvoiceItem.invoice_id == link.invoice_id,
        ).order_by(InvoiceItem.line_number).all()
        if i.line_type in DELIVERABLE_LINE_TYPES
    ]
    delivered = db.query(DeliveryItem).filter(
        DeliveryItem.delivery_id == link.delivery_id,
    ).all()

    if not invoice_lines:
        return {
            "link_id": str(link_id), "suggestions": [],
            "unmatched_invoice_lines": [], "unmatched_delivery_lines": [
                {"delivery_item_id": str(d.id), "description": d.description} for d in delivered
            ],
            "message": (
                "This invoice has no material line items, so there is nothing to match "
                "line by line. Capture its lines first, or allocate against the invoice "
                "as a whole."
            ),
        }

    scored: list[tuple[float, object, object]] = []
    for inv in invoice_lines:
        inv_text = _normalise(inv.normalised_description or inv.description)
        for dlv in delivered:
            similarity = _similarity(inv_text, _normalise(dlv.description))
            # A shared supplier product code is a stronger statement than any
            # description comparison: it is the supplier's own identifier for
            # the same thing on both of their own documents.
            if inv.supplier_product_code and dlv.description:
                if _normalise(inv.supplier_product_code) in _normalise(dlv.description):
                    similarity = max(similarity, 0.95)
            if similarity >= LINE_MATCH_THRESHOLD:
                scored.append((similarity, inv, dlv))

    scored.sort(key=lambda row: -row[0])
    used_invoice: set = set()
    used_delivery: set = set()
    suggestions = []
    for similarity, inv, dlv in scored:
        if inv.id in used_invoice or dlv.id in used_delivery:
            continue
        used_invoice.add(inv.id)
        used_delivery.add(dlv.id)

        received = float(dlv.quantity_received or 0)
        invoiced, basis = convert_quantity(
            float(inv.quantity) if inv.quantity is not None else None, inv.unit, dlv.unit,
        )
        already = _confirmed_allocated_quantity(db, dlv.id, excluding_link_id=link.id)
        room = max(0.0, received - already)
        # Allocate the lesser of what was invoiced and what is still
        # unclaimed on the delivered line. Suggesting more than either would
        # be a proposal the system itself refuses on save.
        suggested = room if invoiced is None else min(invoiced, room)

        notes = []
        if invoiced is not None and abs(invoiced - received) > 1e-6:
            notes.append(
                f"Invoiced {invoiced:g} against {received:g} delivered"
                + (f" ({basis})" if basis not in ("same unit", "no quantity") else "")
                + "."
            )
        elif basis.startswith("assumed"):
            notes.append(basis.capitalize() + ".")
        if already:
            notes.append(f"{already:g} already allocated to other invoices.")
        unit_price = float(inv.unit_price_excl_vat) if inv.unit_price_excl_vat is not None else None
        if unit_price is not None and dlv.purchase_order_item_id:
            from app.models.purchase_order import PurchaseOrderItem
            po_item = db.get(PurchaseOrderItem, dlv.purchase_order_item_id)
            # PurchaseOrderItem's price field is `rate`, not `unit_price`.
            if po_item is not None and po_item.rate is not None:
                ordered = float(po_item.rate)
                if ordered > 0 and abs(ordered - unit_price) / ordered > 0.01:
                    notes.append(
                        f"Invoiced at {unit_price:g} against {ordered:g} on the order."
                    )

        suggestions.append({
            "invoice_item_id": str(inv.id),
            "invoice_description": inv.description,
            "invoice_quantity": _f(inv.quantity),
            "invoice_unit": inv.unit,
            "delivery_item_id": str(dlv.id),
            "delivery_description": dlv.description,
            "delivery_quantity": received,
            "delivery_unit": dlv.unit,
            "similarity": round(similarity, 3),
            "suggested_quantity": round(suggested, 3) if suggested else None,
            "unit_basis": basis,
            "notes": " ".join(notes) or None,
        })

    return {
        "link_id": str(link_id),
        "suggestions": suggestions,
        "unmatched_invoice_lines": [
            {"invoice_item_id": str(i.id), "description": i.description,
             "quantity": _f(i.quantity), "unit": i.unit}
            for i in invoice_lines if i.id not in used_invoice
        ],
        "unmatched_delivery_lines": [
            {"delivery_item_id": str(d.id), "description": d.description,
             "quantity_received": float(d.quantity_received or 0), "unit": d.unit}
            for d in delivered if d.id not in used_delivery
        ],
        "message": (
            f"{len(suggestions)} line pair(s) suggested."
            if suggestions else
            "No invoice line resembles any delivered line closely enough to suggest a "
            "pairing. Match them by hand if they do belong together."
        ),
    }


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
    """
    What delivery evidence stands behind this invoice.

    Once the invoice has line items the answer is per line, which is the
    only form in which "FULLY_DELIVERED" means anything: a document-level
    link told you the two papers are related, not that everything billed
    arrived. An invoice with no lines still answers at document level,
    exactly as it did before migration 0084, because that is all a
    header-only invoice can support.
    """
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

    material_lines = [
        i for i in db.query(InvoiceItem).filter(
            InvoiceItem.invoice_id == invoice_id,
        ).order_by(InvoiceItem.line_number).all()
        if i.line_type in DELIVERABLE_LINE_TYPES
    ]

    lines: list[dict] = []
    fully = partly = over = 0
    for item in material_lines:
        delivered = _confirmed_invoiced_quantity(db, item.id)
        invoiced = float(item.quantity) if item.quantity is not None else None
        if invoiced is None:
            # A line billed as a lump sum with no quantity. Whether it
            # arrived is a yes/no on the allocation, not a comparison.
            state = "RECONCILED" if delivered or _has_amount_allocation(db, item.id) else "NOT_RECONCILED"
            if state == "RECONCILED":
                fully += 1
        elif delivered > invoiced + 1e-6:
            state, over = "OVER_DELIVERED", over + 1
        elif delivered >= invoiced - 1e-6:
            state, fully = "FULLY_DELIVERED", fully + 1
        elif delivered > 0:
            state, partly = "PARTIALLY_DELIVERED", partly + 1
        else:
            state = "NOT_DELIVERED"
        lines.append({
            "invoice_item_id": str(item.id),
            "description": item.description,
            "quantity_invoiced": invoiced,
            "unit": item.unit,
            "quantity_delivered": delivered,
            "outstanding_quantity": (
                None if invoiced is None else round(max(0.0, invoiced - delivered), 3)
            ),
            "state": state,
        })

    if over:
        state = DISCREPANCY_DETECTED
    elif not confirmed:
        state = RECONCILIATION_REQUIRED if proposed else AWAITING_DELIVERY_NOTE
    elif material_lines:
        if fully == len(material_lines):
            state = FULLY_DELIVERED
        elif fully or partly:
            state = PARTIALLY_DELIVERED
        else:
            # Linked, but not one billed line has been accounted for yet.
            state = RECONCILIATION_REQUIRED
    elif allocated:
        state = FULLY_DELIVERED
    else:
        state = PARTIALLY_DELIVERED
    return {
        "invoice_id": str(invoice_id), "state": state,
        "confirmed_links": confirmed, "proposed_links": proposed,
        "allocated_lines": allocated,
        "invoice_lines": lines,
        "document_kind": invoice.document_kind,
    }


def _has_amount_allocation(db: Session, invoice_item_id: uuid.UUID) -> bool:
    """Whether a confirmed allocation records money against this invoice line."""
    return db.query(InvoiceDeliveryAllocation).join(
        InvoiceDeliveryLink, InvoiceDeliveryLink.id == InvoiceDeliveryAllocation.link_id,
    ).filter(
        InvoiceDeliveryAllocation.invoice_item_id == invoice_item_id,
        InvoiceDeliveryAllocation.allocated_amount.isnot(None),
        InvoiceDeliveryLink.status == LINK_CONFIRMED,
    ).first() is not None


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


# ── Material position ─────────────────────────────────────────────────────────

def _material_key(description: str, item_id) -> tuple[str, str]:
    """
    How two lines are recognised as the same material.

    The catalogue item when both lines have one — that is the only identity
    the business has actually asserted. Otherwise the normalised description,
    which groups "CEM II 42,5N 50kg" with "Cem Ii 42.5n  50KG" and does not
    pretend to group it with "cement". A description key is reported as such
    so nobody mistakes it for a catalogue figure.
    """
    if item_id is not None:
        return ("item", str(item_id))
    return ("description", _normalise(description or "") or "(no description)")


def material_position(db: Session, project_id: uuid.UUID) -> dict:
    """
    Per material: what was invoiced, what arrived, what is reconciled, and
    what is still outstanding on each side.

    Built from line items on both sides — invoice_items and delivery_items —
    not from document totals. Totals cannot answer "how much cement is still
    owed to us", which is the question this exists for.

    Quantities are summed only within one unit. A material billed in tonnes
    on one invoice and bags on another is reported as two rows with their
    units stated, rather than one row with a number that is the sum of
    incompatible things. `returned_quantity` comes from credit note lines,
    which are the only record that material went back.

    Every figure here is derived on read. Nothing is stored, so nothing can
    drift out of agreement with the allocations it came from.
    """
    from app.models.supplier import Supplier

    buckets: dict[tuple, dict] = {}

    def bucket(key, description, unit, item_id) -> dict:
        full = (key, canonical_unit(unit) or "")
        if full not in buckets:
            buckets[full] = {
                "key_type": key[0], "key": key[1],
                "description": description, "unit": canonical_unit(unit),
                "item_id": str(item_id) if item_id else None,
                "invoiced_quantity": 0.0, "delivered_quantity": 0.0,
                "reconciled_quantity": 0.0, "returned_quantity": 0.0,
                # Decimal, not float: this is money, and the figure is
                # compared against a supplier's own statement.
                "invoiced_value": Decimal("0"), "delivered_lines": 0,
                "invoiced_lines": 0,
                "suppliers": set(),
            }
        return buckets[full]

    # ── Invoiced, and returned ───────────────────────────────────────────────
    invoice_rows = (
        db.query(InvoiceItem, Invoice)
        .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
        .filter(Invoice.project_id == project_id)
        .all()
    )
    for item, invoice in invoice_rows:
        if item.line_type not in DELIVERABLE_LINE_TYPES:
            continue
        row = bucket(
            _material_key(item.normalised_description or item.description, item.item_id),
            item.description, item.unit, item.item_id,
        )
        quantity = float(item.quantity) if item.quantity is not None else 0.0
        value = (
            Decimal(str(item.line_total_excl_vat))
            if item.line_total_excl_vat is not None else Decimal("0")
        )
        if invoice.document_kind == "CREDIT_NOTE":
            # A credit note line is material going back. It reduces what was
            # bought on both counts: the quantity owed to us and the value.
            row["returned_quantity"] += quantity
            row["invoiced_quantity"] -= quantity
            row["invoiced_value"] -= abs(value)
        else:
            row["invoiced_quantity"] += quantity
            row["invoiced_value"] += value
            row["invoiced_lines"] += 1
        row["suppliers"].add(str(invoice.supplier_id))

    # ── Delivered, and reconciled ────────────────────────────────────────────
    delivery_rows = (
        db.query(DeliveryItem, Delivery)
        .join(Delivery, Delivery.id == DeliveryItem.delivery_id)
        .filter(Delivery.project_id == project_id)
        .all()
    )
    for item, delivery in delivery_rows:
        row = bucket(
            _material_key(item.description, item.item_id),
            item.description, item.unit, item.item_id,
        )
        row["delivered_quantity"] += float(item.quantity_received or 0)
        row["delivered_lines"] += 1
        row["reconciled_quantity"] += _confirmed_allocated_quantity(db, item.id)
        row["suppliers"].add(str(delivery.supplier_id))

    supplier_names = {
        str(s.id): s.name for s in db.query(Supplier.id, Supplier.name).all()
    } if buckets else {}

    materials = []
    for row in buckets.values():
        invoiced = round(row["invoiced_quantity"], 3)
        delivered = round(row["delivered_quantity"], 3)
        reconciled = round(row["reconciled_quantity"], 3)
        materials.append({
            **{k: v for k, v in row.items() if k != "suppliers"},
            "invoiced_quantity": invoiced,
            "delivered_quantity": delivered,
            "reconciled_quantity": reconciled,
            "returned_quantity": round(row["returned_quantity"], 3),
            "invoiced_value": float(
                row["invoiced_value"].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            ),
            # What we have paid for and not received.
            "outstanding_delivery_quantity": round(max(0.0, invoiced - delivered), 3),
            # What we have received and not been billed for. A real exposure:
            # the supplier will invoice it, and until they do the project
            # cost is understated.
            "outstanding_invoicing_quantity": round(max(0.0, delivered - invoiced), 3),
            # Delivered but not yet tied to an invoice line by anybody.
            "unreconciled_delivered_quantity": round(max(0.0, delivered - reconciled), 3),
            # What the quantity gap is worth, at the price we were charged:
            # positive is money paid for material that has not arrived,
            # negative is material held that has not been billed yet. Zero
            # when there is nothing to price it from — never a guess, because
            # a variance figure with no price behind it would be believed.
            # Decimal throughout, including the quantities used to pro-rate
            # it: mixing a Decimal value with a float quantity raises, and
            # dividing in float reintroduces the drift the Decimal
            # accumulator above exists to remove. The quantities are exact
            # three-decimal figures, so Decimal(str(...)) loses nothing.
            "financial_variance": float(
                (
                    row["invoiced_value"]
                    / Decimal(str(invoiced))
                    * (Decimal(str(invoiced)) - Decimal(str(delivered)))
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            ) if invoiced > 0 and row["invoiced_value"] else 0.0,
            "supplier_names": sorted(
                supplier_names.get(s) or s for s in row["suppliers"]
            ),
        })

    materials.sort(key=lambda m: (
        -abs(m["outstanding_delivery_quantity"]) - abs(m["outstanding_invoicing_quantity"]),
        m["description"].lower(),
    ))
    return {
        "project_id": str(project_id),
        "materials": materials,
        "material_count": len(materials),
        "with_outstanding_delivery": sum(
            1 for m in materials if m["outstanding_delivery_quantity"] > 0),
        "with_outstanding_invoicing": sum(
            1 for m in materials if m["outstanding_invoicing_quantity"] > 0),
        "note": (
            "Quantities are grouped by catalogue item where both sides name one, and by "
            "normalised description otherwise. A material measured in two different units "
            "appears as two rows: summing tonnes with bags would produce a number that "
            "means nothing."
        ),
    }


# ── Automatic rematching ──────────────────────────────────────────────────────

def rematch_project(
    db: Session,
    project_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    auto_confirm_explicit: bool = True,
    limit_documents: int = 200,
) -> dict:
    """
    Re-run the matcher over everything in this project that is still unmatched.

    Called whenever a new document lands, because a delivery note arriving
    today is new evidence about an invoice captured last month, and nothing
    would otherwise go back and look.

    Idempotent. `_upsert_proposal` updates the existing row for a pair rather
    than inserting a second one, `_decided_pairs` excludes every pair a human
    has already confirmed or rejected, and the unique index on
    (invoice_id, delivery_id) is the backstop if either of those is ever
    wrong. Running this twice in a row produces no new rows the second time,
    which the test suite asserts rather than assumes.
    """
    invoices = unmatched_invoices(db, project_id)[:limit_documents]
    deliveries = unmatched_deliveries(db, project_id)[:limit_documents]

    proposed = 0
    confirmed = 0
    for invoice in invoices:
        # A credit note is not billing for a delivery; it is reversing one.
        # Matching it against a delivery note as though it were an invoice
        # would show the material as paid for twice.
        if invoice.document_kind == "CREDIT_NOTE":
            continue
        for link in propose_for_invoice(
            db, invoice.id, actor_id=actor_id,
            auto_confirm_explicit=auto_confirm_explicit,
        ):
            proposed += 1
            if link.status == LINK_CONFIRMED:
                confirmed += 1

    # The reverse direction, for delivery notes that arrived before their
    # invoice. Any pair the forward pass already settled is excluded by
    # _decided_pairs, so this is not a second attempt at the same work.
    for delivery in deliveries:
        for link in propose_for_delivery(
            db, delivery.id, actor_id=actor_id,
            auto_confirm_explicit=auto_confirm_explicit,
        ):
            proposed += 1
            if link.status == LINK_CONFIRMED:
                confirmed += 1

    return {
        "project_id": str(project_id),
        "invoices_examined": len(invoices),
        "deliveries_examined": len(deliveries),
        "links_proposed": proposed,
        "links_auto_confirmed": confirmed,
        "message": (
            f"{proposed} candidate pair(s), of which {confirmed} carried an unambiguous "
            f"cross-reference and were linked automatically."
            if proposed else
            "Nothing new to match: every unmatched document has already been considered "
            "against every other."
        ),
    }
