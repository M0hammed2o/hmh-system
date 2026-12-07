"""
Procurement Pipeline API — Phase 4A / Phase 3Z.

Exposes the full 7-step procurement lifecycle for a Material Request so the
Procurement page can show a single, linear pipeline view instead of two
disconnected tabs.

Endpoints
---------
GET  /procurement/mrs/{mr_id}/pipeline
    Full pipeline state: MR details, 7 annotated steps, quotes, PO, invoice,
    delivery, and a missing-email warning when the supplier has no email.

POST /procurement/mrs/{mr_id}/quotes/{quote_id}/approve
    Mark a quote as APPROVED (no PO created, no email sent yet).
    Call finalize-pos when all desired quotes are approved.

POST /procurement/mrs/{mr_id}/finalize-pos
    Group all newly approved quotes by supplier, create ONE PO per supplier
    with all that supplier's items as line items, and send ONE email per
    supplier. Quotes already linked to a PO are skipped.

POST /procurement/mrs/{mr_id}/pos/{po_id}/skip-invoice
    Record that no supplier invoice will be captured for this PO, so step 6 is
    settled and step 7 becomes live. Posts nothing. The other two step-6
    actions -- capture the invoice with the supplier's document attached, and
    capture it by hand -- are the ordinary POST /projects/{id}/invoices/ and
    need nothing here.

POST /procurement/mrs/{mr_id}/quotes/{quote_id}/reject
    Reject a quote with a reason → send rejection email → mark quote REJECTED.
    Optionally pass try_another_supplier_id to switch the preferred supplier on
    the MR so the next email goes to the new supplier.
"""

import uuid
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core.resource_access import get_and_check_project_resource
from app.dependencies import CurrentUser, DbSession, OFFICE_AND_ABOVE, PROCUREMENT_LEAD_ONLY
from app.schemas.common import ApiSuccess

router = APIRouter(prefix="/procurement", tags=["procurement-pipeline"])
logger = logging.getLogger(__name__)


# ── Schemas ───────────────────────────────────────────────────────────────────

class QuoteApproveBody(BaseModel):
    notes: Optional[str] = None


class QuoteVoteBody(BaseModel):
    notes: Optional[str] = None


class QuoteRejectBody(BaseModel):
    reason: str
    try_another_supplier_id: Optional[uuid.UUID] = None


# ── Helpers ───────────────────────────────────────────────────────────────────

def _quote_dict(q) -> dict:
    return {
        "id":               str(q.id),
        "supplier_id":      str(q.supplier_id),
        "description":      q.description,
        "quoted_quantity":  float(q.quoted_quantity),
        "unit":             q.unit,
        "unit_price":       float(q.unit_price),
        "total_price":      float(q.total_price or 0),
        "boq_unit_price":   float(q.boq_unit_price) if q.boq_unit_price is not None else None,
        "boq_variance_pct": _boq_variance(q),
        "source":           q.source,
        "status":           q.status,
        "notes":            q.notes,
        "rejection_reason": q.rejection_reason,
        "rejected_at":      q.rejected_at.isoformat() if q.rejected_at else None,
        "approved_at":      q.approved_at.isoformat() if q.approved_at else None,
        "is_selected":      q.is_selected,
        "created_at":       q.created_at.isoformat() if q.created_at else None,
        "purchase_order_id": str(q.purchase_order_id) if q.purchase_order_id else None,
    }


def _boq_variance(q) -> Optional[float]:
    """Return % over/under BOQ: positive = over budget, negative = under."""
    if q.boq_unit_price and q.boq_unit_price > 0:
        return round((float(q.unit_price) - float(q.boq_unit_price)) / float(q.boq_unit_price) * 100, 1)
    return None


def _step(step: int, key: str, label: str, status: str, **extra) -> dict:
    return {"step": step, "key": key, "label": label, "status": status, **extra}


# ── GET pipeline ──────────────────────────────────────────────────────────────

@router.get("/mrs/{mr_id}/pipeline", response_model=ApiSuccess[dict], dependencies=[OFFICE_AND_ABOVE])
def get_pipeline(mr_id: uuid.UUID, db: DbSession):
    """
    Return the full 7-step pipeline state for a Material Request.

    Step statuses:
      COMPLETE  — this step is done
      CURRENT   — this is the active step requiring action
      WAITING   — not yet reached
      BLOCKED   — reached but cannot proceed (e.g. no supplier email)
    """
    from sqlalchemy.orm import joinedload
    from app.models.material_request import MaterialRequest
    from app.models.mr_quote import MRQuote
    from app.models.mr_email_log import MREmailLog
    from app.models.purchase_order import PurchaseOrder
    from app.models.supplier import Supplier

    mr = (
        db.query(MaterialRequest)
        .options(joinedload(MaterialRequest.items))
        .filter(MaterialRequest.id == mr_id)
        .first()
    )
    if not mr:
        raise HTTPException(404, "Material request not found.")

    # Resolve supplier info
    supplier: Optional[Supplier] = None
    if mr.preferred_supplier_id:
        supplier = db.get(Supplier, mr.preferred_supplier_id)
    supplier_has_email = bool(supplier and supplier.email)
    supplier_name      = supplier.name if supplier else None
    supplier_email     = supplier.email if supplier else None

    # What counts as "the supplier has been contacted".
    #
    # MANUAL_SENT belongs here and was missing.
    # `POST /material-requests/{id}/mark-sent` writes it when office staff send
    # the enquiry themselves -- by WhatsApp, by phone, or from their own mail
    # client -- and `EmailDraftModal` already treats it as sent. This pipeline
    # did not, so step 3 could never complete: the request stayed pinned there
    # for good, still offering "Resend Email", while the quotation it was
    # waiting for had already come back. Reported on MR-86D34CE5-0003
    # (Cornubia), where the supplier had quoted and the request still read
    # "3. Email to Supplier".
    #
    # Excluding it was stranger than including it: SKIPPED -- which records
    # that the supplier was deliberately *not* contacted -- has always
    # completed this step. The three statuses here all mean the enquiry
    # reached the supplier; the row keeps its own status, so the screen can
    # still say *how* it was sent.
    _CONTACTED_STATUSES = ("SENT", "MOCK_SENT", "MANUAL_SENT")

    # All email logs for this MR (chronological) — multi-supplier MRs send one
    # email per supplier so there may be several logs.
    email_logs_raw = (
        db.query(MREmailLog)
        .filter(MREmailLog.material_request_id == mr_id)
        .order_by(MREmailLog.created_at.asc())
        .all()
    )
    email_log = email_logs_raw[-1] if email_logs_raw else None  # latest, kept for compat
    email_sent = any(l.status in _CONTACTED_STATUSES for l in email_logs_raw)
    # Approver deliberately approved without emailing the supplier. The step counts
    # as done so the pipeline can still progress and close, but it is never reported
    # as sent — the UI distinguishes sent / not sent yet / intentionally skipped.
    email_skipped = (not email_sent) and any(l.status == "SKIPPED" for l in email_logs_raw)
    email_logs_list = [
        {
            "sent_to":  l.sent_to_email,
            "sent_at":  l.sent_at.isoformat() if l.sent_at else None,
            "status":   l.status,
        }
        for l in email_logs_raw
        if l.status in _CONTACTED_STATUSES
    ]

    # Quotes
    quotes_raw = (
        db.query(MRQuote)
        .filter(MRQuote.material_request_id == mr_id)
        .order_by(MRQuote.created_at)
        .all()
    )
    quotes = [_quote_dict(q) for q in quotes_raw]
    pending_quotes       = [q for q in quotes if q["status"] == "PENDING"]
    approved_quotes      = [q for q in quotes if q["status"] == "APPROVED"]
    quotes_without_po    = [q for q in approved_quotes if not q["purchase_order_id"]]

    # All POs linked to this MR — multi-supplier MRs produce one PO per supplier.
    from app.models.invoice import Invoice
    from app.models.delivery import Delivery

    pos_raw = (
        db.query(PurchaseOrder)
        .filter(PurchaseOrder.material_request_id == mr_id)
        .order_by(PurchaseOrder.created_at.asc())
        .all()
    )
    po_dicts: list[dict] = []
    for p in pos_raw:
        po_sent = bool(p.email_logs and any(
            l.status in ("SENT", "MOCK_SENT") for l in p.email_logs
        ))
        p_supplier = db.get(Supplier, p.supplier_id) if p.supplier_id else None
        inv = (
            db.query(Invoice)
            .filter(Invoice.purchase_order_id == p.id)
            .order_by(Invoice.created_at.desc())
            .first()
        )
        inv_dict = None
        if inv:
            inv_dict = {
                "id":             str(inv.id),
                "invoice_number": inv.invoice_number,
                "total_amount":   float(inv.total_amount or 0),
                "status":         inv.status.value if hasattr(inv.status, "value") else inv.status,
                "matches_po":     abs(float(inv.total_amount or 0) - float(p.total_amount or 0)) < 1,
            }
        dlv = (
            db.query(Delivery)
            .filter(Delivery.purchase_order_id == p.id)
            .order_by(Delivery.created_at.desc())
            .first()
        )
        dlv_dict = None
        if dlv:
            dlv_dict = {
                "id":                   str(dlv.id),
                "delivery_note_number": dlv.delivery_number,
                "status":               dlv.delivery_status.value if hasattr(dlv.delivery_status, "value") else str(dlv.delivery_status),
                "received_at":          dlv.created_at.isoformat() if dlv.created_at else None,
            }
        po_dicts.append({
            "id":            str(p.id),
            "po_number":     p.po_number,
            "status":        p.status.value if p.status else p.status,
            "total":         float(p.total_amount or 0),
            "sent":          po_sent,
            # The step-6 capture form needs the supplier to post an invoice
            # against this PO, and the screen only ever had the name.
            "supplier_id":   str(p.supplier_id) if p.supplier_id else None,
            "supplier_name": p_supplier.name if p_supplier else None,
            "invoice":       inv_dict,
            "delivery":      dlv_dict,
            # Migration 0089. `invoice_skipped` is false whenever an invoice
            # exists, even if the PO was skipped first: capturing one later
            # takes precedence, so the screen shows the invoice rather than
            # two contradictory answers.
            "invoice_skipped":     bool(p.invoice_skipped_at) and inv_dict is None,
            "invoice_skip_reason": p.invoice_skip_reason if inv_dict is None else None,
            "invoice_skipped_at":  (
                p.invoice_skipped_at.isoformat()
                if p.invoice_skipped_at and inv_dict is None else None
            ),
        })

    # Aggregate helpers for step-status logic
    has_any_po       = bool(pos_raw)
    has_any_invoice  = any(p["invoice"]  for p in po_dicts)
    has_any_delivery = any(p["delivery"] for p in po_dicts)

    # Step 6 is settled when every PO has an invoice or has been recorded as
    # not needing one. Per PO, not per request: a multi-supplier request has
    # one PO per supplier, so skipping the merchant who invoices monthly must
    # not also settle the one whose invoice is still in the post.
    invoice_skipped_count = sum(1 for p in po_dicts if p["invoice_skipped"])
    pos_awaiting_invoice  = [
        p for p in po_dicts if not p["invoice"] and not p["invoice_skipped"]
    ]
    step6_settled = has_any_po and not pos_awaiting_invoice
    # Keep single-item references for legacy fields
    po_dict       = po_dicts[-1] if po_dicts else None
    invoice_dict  = next((p["invoice"]  for p in reversed(po_dicts) if p["invoice"]),  None)
    delivery_dict = next((p["delivery"] for p in reversed(po_dicts) if p["delivery"]), None)

    # ── Build step annotations ────────────────────────────────────────────────

    mr_status = mr.status.value if hasattr(mr.status, "value") else str(mr.status)

    _terminal = {"CONVERTED_TO_PO", "RECEIVED", "CLOSED", "CANCELLED"}
    is_submitted = mr_status in {"SUBMITTED", "PENDING_APPROVAL", "APPROVED"} | _terminal
    is_approved  = mr_status in {"APPROVED"} | _terminal
    is_converted = mr_status in _terminal

    def _s(done: bool, current: bool, blocked: bool = False) -> str:
        if done:    return "COMPLETE"
        if blocked: return "BLOCKED"
        if current: return "CURRENT"
        return "WAITING"

    steps = [
        _step(1, "MR_SUBMITTED", "Material Request",
              _s(is_submitted, not is_submitted),
              submitted_at=mr.created_at.isoformat() if mr.created_at else None,
              item_count=len(mr.items or [])),

        _step(2, "OFFICE_APPROVAL", "Office Approval",
              _s(is_approved, is_submitted and not is_approved),
              approved_at=mr.approved_at.isoformat() if mr.approved_at else None,
              over_boq=mr.over_boq),

        _step(3, "SUPPLIER_EMAIL", "Email to Supplier",
              _s(email_sent or email_skipped,
                 is_approved and not email_sent and not email_skipped,
                 blocked=is_approved and not email_sent and not email_skipped and not supplier_has_email),
              email_sent=email_sent,
              email_skipped=email_skipped,
              email_logs=email_logs_list,
              sent_to=email_logs_list[0]["sent_to"] if email_logs_list else (email_log.sent_to_email if email_log else None),
              sent_at=email_logs_list[0]["sent_at"] if email_logs_list else (email_log.sent_at.isoformat() if email_log and email_log.sent_at else None),
              email_status=email_log.status if email_log else None,
              supplier_name=supplier_name,
              supplier_email=supplier_email,
              missing_email=is_approved and not supplier_has_email and not email_skipped),

        # `email_skipped` counts here, not just `email_sent`.
        #
        # Found by driving the browser rather than the API: skipping the email
        # completed step 3 and left this step WAITING, because the condition
        # read `email_sent` alone. The pipeline hides its quote entry box while
        # a step is WAITING, so the request moved off step 3 and still offered
        # no way to record the quotation -- which is the entire point of
        # skipping. The API test asserted `current_step > 3` and passed, and
        # could not see it.
        #
        # Either way the supplier question is settled: the enquiry went out, or
        # somebody decided deliberately that it would not. Quotation is the
        # live step in both cases.
        _step(4, "QUOTATION", "Supplier Quotation",
              _s(bool(approved_quotes),
                 (email_sent or email_skipped) and not approved_quotes,
                 blocked=False),
              quotes=quotes,
              pending_count=len(pending_quotes),
              approved_count=len(approved_quotes)),

        _step(5, "PURCHASE_ORDER", "Purchase Order",
              _s(has_any_po and not quotes_without_po,
                 bool(approved_quotes) or is_converted),
              po=po_dict,
              pos=po_dicts,
              quotes_without_po=len(quotes_without_po)),

        # Completion is `step6_settled`, not `has_any_invoice`, for two
        # separate reasons.
        #
        # A PO recorded as not needing an invoice settles this step: that is
        # the whole point of recording it, and the screen offers the action.
        #
        # And `any` was wrong even before the skip existed. On a two-supplier
        # request the first invoice marked the step COMPLETE while the second
        # supplier's was still outstanding, and the step then stopped offering
        # anywhere to capture it.
        _step(6, "INVOICE", "Invoice Received",
              _s(step6_settled, has_any_po and not step6_settled),
              invoice=invoice_dict,
              pos=po_dicts,
              invoice_skipped_count=invoice_skipped_count,
              awaiting_invoice_count=len(pos_awaiting_invoice)),

        # Triggered by step 6 being settled, not by an invoice existing.
        #
        # This is the same shape of bug as the step-3/step-4 one recorded
        # above, found the same way. Skipping the invoice completed step 6 and
        # would have left this step WAITING for ever, because the condition
        # read `has_any_invoice` -- so a request could be moved off step 6 and
        # have nowhere to go, which is exactly what the skip exists to fix.
        _step(7, "DELIVERY", "Delivery Confirmed",
              _s(has_any_delivery, step6_settled and not has_any_delivery),
              delivery=delivery_dict,
              pos=po_dicts),
    ]

    # Current active step index (first non-COMPLETE step)
    current_step = next((s["step"] for s in steps if s["status"] != "COMPLETE"), 7)

    # Auto-close MR when all 7 steps are complete
    all_complete = all(s["status"] == "COMPLETE" for s in steps)
    if all_complete and mr_status not in ("CLOSED", "CANCELLED", "PAID", "MATCHED"):
        from app.models.enums import RecordStatus as _RS
        mr.status = _RS.CLOSED
        db.commit()
        mr_status = "CLOSED"
        logger.info("pipeline auto_close mr=%s — all 7 steps complete", mr_id)

    mr_items = [
        {
            "id":                     str(i.id),
            "description":            i.description,
            "requested_quantity":     float(i.requested_quantity or 0),
            "unit":                   i.unit,
            "over_boq_quantity":      float(i.over_boq_quantity) if i.over_boq_quantity else None,
            "preferred_supplier_id":  str(i.preferred_supplier_id) if i.preferred_supplier_id else None,
        }
        for i in (mr.items or [])
    ]

    return ApiSuccess(data={
        "mr_id":             str(mr.id),
        "mr_number":         mr.request_number,
        "mr_status":         mr_status,
        "pipeline_complete": all_complete,
        "priority":          mr.priority.value if hasattr(mr.priority, "value") else mr.priority,
        "project_id":        str(mr.project_id) if mr.project_id else None,
        "lot_id":            str(mr.lot_id) if mr.lot_id else None,
        "notes":             mr.notes,
        "over_boq":          mr.over_boq,
        "items":             mr_items,
        "current_step":      current_step,
        "steps":             steps,
        "supplier": {
            "id":        str(mr.preferred_supplier_id) if mr.preferred_supplier_id else None,
            "name":      supplier_name,
            "email":     supplier_email,
            "has_email": supplier_has_email,
        },
    })


# ── POST quote approve ────────────────────────────────────────────────────────

@router.post(
    "/mrs/{mr_id}/quotes/{quote_id}/approve",
    response_model=ApiSuccess[dict],
    dependencies=[PROCUREMENT_LEAD_ONLY],
)
def approve_quote(
    mr_id: uuid.UUID,
    quote_id: uuid.UUID,
    body: QuoteApproveBody,
    db: DbSession,
    current_user: CurrentUser,
):
    """
    PROCUREMENT_LEAD / OWNER override — approve a quote regardless of vote count.

    Records an override entry in mr_quote_votes (is_override=True).
    For staff voting use POST /quotes/{quote_id}/vote instead.
    """
    from app.models.material_request import MaterialRequest
    from app.models.mr_quote import MRQuote
    from app.models.mr_quote_vote import MRQuoteVote

    mr = db.get(MaterialRequest, mr_id)
    if not mr:
        raise HTTPException(404, "Material request not found.")

    quote = db.get(MRQuote, quote_id)
    if not quote or quote.material_request_id != mr_id:
        raise HTTPException(404, "Quote not found for this MR.")
    if quote.status == "APPROVED":
        raise HTTPException(409, "This quote is already approved.")

    mr_status = mr.status.value if hasattr(mr.status, "value") else str(mr.status)
    if mr_status not in ("APPROVED", "CONVERTED_TO_PO"):
        raise HTTPException(422, f"MR must be APPROVED before a quote can be accepted. Current status: {mr_status}")

    now = datetime.now(timezone.utc)
    quote.status      = "APPROVED"
    quote.is_selected = True
    quote.approved_at = now

    # Record override vote (avoid duplicate if called twice)
    existing = db.query(MRQuoteVote).filter(
        MRQuoteVote.quote_id == quote_id,
        MRQuoteVote.voted_by == current_user.id,
    ).first()
    if not existing:
        db.add(MRQuoteVote(
            quote_id=quote_id,
            voted_by=current_user.id,
            voted_at=now,
            is_override=True,
            notes=body.notes,
        ))

    db.commit()

    return ApiSuccess(
        data={"quote_id": str(quote.id), "status": "APPROVED"},
        message="Quote approved (override). Click 'Send PO to Suppliers' when ready to create POs.",
    )


# ── GET quote votes for all quotes on an MR ───────────────────────────────────

@router.get(
    "/mrs/{mr_id}/quote-votes",
    response_model=ApiSuccess[list[dict]],
    dependencies=[OFFICE_AND_ABOVE],
)
def list_quote_votes(mr_id: uuid.UUID, db: DbSession):
    """Return all quote votes for every quote on this MR, enriched with voter name."""
    from app.models.mr_quote import MRQuote
    from app.models.mr_quote_vote import MRQuoteVote
    from app.models.user import User

    quote_ids = [q.id for q in db.query(MRQuote.id).filter(MRQuote.material_request_id == mr_id).all()]
    if not quote_ids:
        return ApiSuccess(data=[])

    votes = (
        db.query(MRQuoteVote)
        .filter(MRQuoteVote.quote_id.in_(quote_ids))
        .order_by(MRQuoteVote.voted_at.asc())
        .all()
    )
    voter_ids = {v.voted_by for v in votes if v.voted_by}
    name_map: dict = {}
    if voter_ids:
        users = db.query(User.id, User.full_name).filter(User.id.in_(voter_ids)).all()
        name_map = {str(u.id): u.full_name for u in users}

    return ApiSuccess(data=[{
        "id":            str(v.id),
        "quote_id":      str(v.quote_id),
        "voted_by":      str(v.voted_by) if v.voted_by else None,
        "voted_by_name": name_map.get(str(v.voted_by)) if v.voted_by else None,
        "voted_at":      v.voted_at.isoformat(),
        "is_override":   v.is_override,
        "notes":         v.notes,
    } for v in votes])


# ── POST staff vote on a quote ────────────────────────────────────────────────

QUOTE_VOTES_REQUIRED = 3


@router.post(
    "/mrs/{mr_id}/quotes/{quote_id}/vote",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def vote_quote(
    mr_id: uuid.UUID,
    quote_id: uuid.UUID,
    body: QuoteVoteBody,
    db: DbSession,
    current_user: CurrentUser,
):
    """Cast a staff approval vote on a quote.

    Any OFFICE_AND_ABOVE user (except PROCUREMENT_LEAD) may vote.
    Three votes auto-approve the quote. PROCUREMENT_LEAD must use /approve.
    """
    from app.models.enums import UserRole
    if current_user.role == UserRole.PROCUREMENT_LEAD:
        raise HTTPException(status_code=403, detail="PROCUREMENT_LEAD must use /approve instead.")

    from app.models.material_request import MaterialRequest
    from app.models.mr_quote import MRQuote
    from app.models.mr_quote_vote import MRQuoteVote

    mr = db.get(MaterialRequest, mr_id)
    if not mr:
        raise HTTPException(404, "Material request not found.")

    mr_status = mr.status.value if hasattr(mr.status, "value") else str(mr.status)
    if mr_status not in ("APPROVED", "CONVERTED_TO_PO"):
        raise HTTPException(422, f"MR must be APPROVED before a quote can be voted on. Current status: {mr_status}")

    quote = db.get(MRQuote, quote_id)
    if not quote or quote.material_request_id != mr_id:
        raise HTTPException(404, "Quote not found for this MR.")
    if quote.status != "PENDING":
        raise HTTPException(409, f"Quote is already {quote.status}.")

    existing = db.query(MRQuoteVote).filter(
        MRQuoteVote.quote_id == quote_id,
        MRQuoteVote.voted_by == current_user.id,
    ).first()
    if existing:
        raise HTTPException(409, "You have already voted on this quote.")

    now = datetime.now(timezone.utc)
    db.add(MRQuoteVote(
        quote_id=quote_id,
        voted_by=current_user.id,
        voted_at=now,
        is_override=False,
        notes=body.notes,
    ))
    db.flush()

    staff_votes = db.query(MRQuoteVote).filter(
        MRQuoteVote.quote_id == quote_id,
        MRQuoteVote.is_override.is_(False),
    ).count()

    if staff_votes >= QUOTE_VOTES_REQUIRED:
        quote.status      = "APPROVED"
        quote.is_selected = True
        quote.approved_at = now

    db.commit()

    return ApiSuccess(
        data={"quote_id": str(quote_id), "vote_count": staff_votes, "status": quote.status},
        message=(
            f"Vote recorded ({staff_votes}/3)."
            + (" Quote approved!" if quote.status == "APPROVED" else "")
        ),
    )


# ── POST finalize-pos ─────────────────────────────────────────────────────────

@router.post(
    "/mrs/{mr_id}/finalize-pos",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def finalize_pos(mr_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    Create one PO per supplier from all newly approved quotes and send one
    email per supplier. Quotes already linked to a PO are skipped so this
    endpoint is safe to call multiple times.

    If a supplier already has an APPROVED PO from this MR (i.e. the user
    approved more quotes after the first batch was sent), the new items are
    merged into that existing PO instead of creating a duplicate.
    """
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP
    from app.models.material_request import MaterialRequest
    from app.models.mr_quote import MRQuote
    from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
    from app.models.enums import RecordStatus, VatMode
    from app.models.supplier import Supplier
    from app.services import mr_service
    from app.services.email_service import send_po_email

    mr = db.get(MaterialRequest, mr_id)
    if not mr:
        raise HTTPException(404, "Material request not found.")

    mr_status = mr.status.value if hasattr(mr.status, "value") else str(mr.status)
    if mr_status not in ("APPROVED", "CONVERTED_TO_PO"):
        raise HTTPException(422, f"MR must be APPROVED to create POs. Current status: {mr_status}")

    # Only process approved quotes not yet linked to a PO
    pending_quotes = (
        db.query(MRQuote)
        .filter(
            MRQuote.material_request_id == mr_id,
            MRQuote.status == "APPROVED",
            MRQuote.purchase_order_id.is_(None),
        )
        .order_by(MRQuote.created_at)
        .all()
    )

    if not pending_quotes:
        raise HTTPException(422, "No approved quotes without a PO. Approve at least one quote first.")

    # Group by supplier
    by_supplier: dict = defaultdict(list)
    for q in pending_quotes:
        by_supplier[q.supplier_id].append(q)

    created_pos = []
    now = datetime.now(timezone.utc)

    for supplier_id, quotes in by_supplier.items():
        # Check if an APPROVED PO for this MR+supplier already exists.
        # If so, add the new items to it rather than creating a duplicate PO.
        existing_po = (
            db.query(PurchaseOrder)
            .filter(
                PurchaseOrder.material_request_id == mr_id,
                PurchaseOrder.supplier_id == supplier_id,
                PurchaseOrder.status == RecordStatus.APPROVED,
            )
            .order_by(PurchaseOrder.po_date.desc())
            .first()
        )

        if existing_po:
            # Merge new items into the existing PO
            added_subtotal = Decimal("0")
            for idx, q in enumerate(quotes, 1):
                qty  = Decimal(str(float(q.quoted_quantity)))
                rate = Decimal(str(float(q.unit_price)))
                line_total = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                added_subtotal += line_total
                poi = PurchaseOrderItem(
                    purchase_order_id=existing_po.id,
                    item_id=q.item_id,
                    lot_id=mr.lot_id,
                    description=q.description or f"Item {idx}",
                    quantity_ordered=float(qty),
                    unit=q.unit or "",
                    rate=float(rate),
                    vat_mode=VatMode.EXCLUSIVE,
                    vat_rate=15.0,
                    line_total=float(line_total),
                    quantity_received=0.0,
                    created_at=now,
                )
                db.add(poi)
                q.purchase_order_id = existing_po.id

            # Recalculate PO totals
            new_subtotal = Decimal(str(existing_po.subtotal_amount or 0)) + added_subtotal
            new_vat = (new_subtotal * Decimal("15") / Decimal("115")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            existing_po.subtotal_amount = float(new_subtotal)
            existing_po.vat_amount      = float(new_vat)
            existing_po.total_amount    = float(new_subtotal)

            db.flush()
            po = existing_po
            merged = True
        else:
            po_items = [
                {
                    "description": q.description,
                    "quantity":    float(q.quoted_quantity),
                    "unit":        q.unit or "",
                    "rate":        float(q.unit_price),
                    "item_id":     str(q.item_id) if q.item_id else None,
                }
                for q in quotes
            ]
            try:
                po = mr_service.convert_to_po(
                    db,
                    mr_id=mr_id,
                    supplier_id=supplier_id,
                    items_with_rates=po_items,
                    actor_id=current_user.id,
                )
            except Exception as exc:
                raise HTTPException(422, str(exc)) from exc

            for q in quotes:
                q.purchase_order_id = po.id
            merged = False

        # Send / re-send PO email (best-effort)
        email_result: dict = {"status": "NOT_SENT", "sent_to": None}
        try:
            log = send_po_email(db, po, sent_by_id=current_user.id, mr_id=mr_id)
            email_result = {
                "status":  log.status if hasattr(log, "status") else str(log),
                "sent_to": log.sent_to_email if hasattr(log, "sent_to_email") else None,
            }
        except Exception:
            logger.exception("PO email failed in finalize-pos mr=%s supplier=%s", mr_id, supplier_id)

        supplier = db.get(Supplier, supplier_id)
        created_pos.append({
            "po_id":         str(po.id),
            "po_number":     po.po_number,
            "supplier_name": supplier.name if supplier else None,
            "total_amount":  float(po.total_amount or 0),
            "email":         email_result,
            "merged":        merged,
        })

    db.commit()

    count = len(created_pos)
    new_count    = sum(1 for p in created_pos if not p["merged"])
    merged_count = sum(1 for p in created_pos if p["merged"])
    parts = []
    if new_count:    parts.append(f"Created {new_count} PO(s)")
    if merged_count: parts.append(f"merged items into {merged_count} existing PO(s)")
    return ApiSuccess(
        data={"pos": created_pos, "count": count},
        message="; ".join(parts) + ".",
    )


# ── POST quote reject ─────────────────────────────────────────────────────────

@router.post(
    "/mrs/{mr_id}/quotes/{quote_id}/reject",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def reject_quote(
    mr_id: uuid.UUID,
    quote_id: uuid.UUID,
    body: QuoteRejectBody,
    db: DbSession,
    current_user: CurrentUser,
):
    """
    Reject a supplier quote.

    1. Marks the quote as REJECTED with the given reason.
    2. Sends a rejection email to the supplier with the reason.
    3. If try_another_supplier_id is provided, updates the MR's preferred
       supplier so the next email goes to the new supplier.

    Returns {"quote_id", "email_status", "switched_supplier": bool}.
    """
    from app.models.material_request import MaterialRequest
    from app.models.mr_quote import MRQuote
    from app.models.supplier import Supplier
    from app.services.email_service import send_quote_rejection_email

    if not body.reason or not body.reason.strip():
        raise HTTPException(422, "A rejection reason is required.")

    mr = db.get(MaterialRequest, mr_id)
    if not mr:
        raise HTTPException(404, "Material request not found.")

    quote = db.get(MRQuote, quote_id)
    if not quote or quote.material_request_id != mr_id:
        raise HTTPException(404, "Quote not found for this MR.")
    if quote.status == "REJECTED":
        raise HTTPException(409, "This quote is already rejected.")

    now = datetime.now(timezone.utc)
    quote.status           = "REJECTED"
    quote.rejection_reason = body.reason.strip()
    quote.rejected_at      = now

    # Optionally switch to another supplier
    switched_supplier = False
    if body.try_another_supplier_id:
        new_supplier = db.get(Supplier, body.try_another_supplier_id)
        if not new_supplier:
            raise HTTPException(404, "Replacement supplier not found.")
        mr.preferred_supplier_id = body.try_another_supplier_id  # type: ignore[assignment]
        switched_supplier = True

    db.commit()

    # Send rejection email
    email_result = send_quote_rejection_email(
        db, mr, quote, body.reason.strip(), sent_by_id=current_user.id
    )

    return ApiSuccess(
        data={
            "quote_id":         str(quote.id),
            "status":           "REJECTED",
            "email_status":     email_result["status"],
            "sent_to":          email_result["sent_to"],
            "switched_supplier": switched_supplier,
        },
        message=(
            "Quote rejected and supplier notified."
            + (" Switched to new supplier." if switched_supplier else "")
        ),
    )


# ── DELETE quote ──────────────────────────────────────────────────────────────

@router.delete(
    "/mrs/{mr_id}/quotes/{quote_id}",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def delete_quote(
    mr_id: uuid.UUID,
    quote_id: uuid.UUID,
    db: DbSession,
    current_user: CurrentUser,
):
    """
    Delete a PENDING quote.

    Only PENDING quotes may be deleted — approved quotes are part of the
    committed procurement record and cannot be removed.
    This is primarily used to clear incorrectly auto-extracted email quotes
    so the email can be re-processed and produce correct records.
    """
    from app.models.mr_quote import MRQuote

    quote = db.get(MRQuote, quote_id)
    if not quote or quote.material_request_id != mr_id:
        raise HTTPException(404, "Quote not found for this MR.")
    if quote.status != "PENDING":
        raise HTTPException(409, f"Only PENDING quotes can be deleted (this quote is {quote.status}).")

    db.delete(quote)
    db.commit()
    return ApiSuccess(data={"quote_id": str(quote_id), "deleted": True}, message="Quote deleted.")


# ── POST skip invoice (step 6) ────────────────────────────────────────────────

class SkipInvoiceBody(BaseModel):
    reason: Optional[str] = None


@router.post(
    "/mrs/{mr_id}/pos/{po_id}/skip-invoice",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def skip_po_invoice(
    mr_id: uuid.UUID,
    po_id: uuid.UUID,
    db: DbSession,
    current_user: CurrentUser,
    body: SkipInvoiceBody | None = None,
):
    """
    Record that no supplier invoice will be captured for this purchase order.

    Step 6 offered no action of any kind: it rendered the invoice once one
    existed and rendered nothing when one did not, which is the state every
    request is in when it gets there. The other two ways out -- capture the
    invoice with the supplier's document attached, or key it in by hand --
    both write an ordinary invoice through POST /projects/{id}/invoices/, so
    this route is only the third.

    For purchases that never produce an invoice the office will capture here:
    an account purchase reconciled off the monthly statement, a cash
    collection, a delivery invoiced on its own delivery note.

    Posts nothing, pays nothing, creates no supplier liability. Capturing an
    invoice afterwards still works and takes precedence.
    """
    from app.models.material_request import MaterialRequest
    from app.models.purchase_order import PurchaseOrder
    from app.services import po_service

    # Project scope is checked on the material request, which is the resource
    # the caller named and the one the pipeline panel is open on. Then the PO
    # is checked to belong to that request -- without the second check a valid
    # MR id would authorise skipping any PO in the database.
    get_and_check_project_resource(
        db, current_user, MaterialRequest, mr_id, "Material request not found."
    )
    po = db.get(PurchaseOrder, po_id)
    if not po or po.material_request_id != mr_id:
        raise HTTPException(404, "Purchase order not found for this request.")

    po = po_service.skip_po_invoice(
        db, po_id, current_user.id, reason=(body.reason if body else None)
    )
    return ApiSuccess(
        data={
            "po_id":       str(po.id),
            "po_number":   po.po_number,
            "skipped_at":  po.invoice_skipped_at.isoformat() if po.invoice_skipped_at else None,
            "reason":      po.invoice_skip_reason,
        },
        message=f"{po.po_number} recorded as not awaiting an invoice. "
                "Nothing was posted, and an invoice can still be captured later.",
    )
