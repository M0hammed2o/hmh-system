"""
Invoice-to-delivery reconciliation routes — migration 0083.

Thin: every rule lives in invoice_delivery_link_service. The routes exist to
scope a request to a project, check access, and shape the response.

Proposing is a POST even though it reads more than it writes, because it
records proposals: a second GET would return different rows from the first.
"""

import uuid
from typing import Optional

from fastapi import APIRouter, Query

from app.dependencies import (
    ALL_ROLES, OFFICE_AND_ABOVE, CurrentUser, DbSession, check_project_access,
)
from app.models.delivery import Delivery
from app.models.invoice import Invoice
from app.models.invoice_delivery_link import InvoiceDeliveryLink
from app.schemas.common import ApiSuccess
from app.schemas.invoice_delivery_link import (
    AllocationSet, InvoiceDeliveryLinkRead, LinkReject, ManualLinkCreate, ProposeRequest,
)
from app.services import invoice_delivery_link_service as svc

router = APIRouter(prefix="/procurement/invoice-delivery", tags=["reconciliations"])
project_router = APIRouter(
    prefix="/projects/{project_id}/procurement/invoice-delivery", tags=["reconciliations"],
)


def _access(db, current_user, project_id: uuid.UUID) -> None:
    check_project_access(db, current_user, project_id)


def _decorate(db, link: InvoiceDeliveryLink) -> InvoiceDeliveryLinkRead:
    """
    One link with enough of both documents to be judged without opening them.

    A reviewer deciding whether an invoice belongs to a delivery note needs
    the numbers, dates and totals in front of them; a list of bare UUIDs is
    not a review queue.
    """
    read = InvoiceDeliveryLinkRead.model_validate(link)
    invoice = db.get(Invoice, link.invoice_id)
    delivery = db.get(Delivery, link.delivery_id)
    if invoice:
        read.invoice_number = invoice.invoice_number
        read.invoice_total = float(invoice.total_amount) if invoice.total_amount is not None else None
        read.invoice_date = invoice.invoice_date.isoformat() if invoice.invoice_date else None
        supplier = getattr(invoice, "supplier", None)
        read.supplier_name = getattr(supplier, "name", None)
    if delivery:
        read.delivery_reference = (
            delivery.supplier_delivery_note_number or delivery.delivery_number
        )
        read.delivery_date = delivery.delivery_date.isoformat() if delivery.delivery_date else None
    return read


# ── Proposing ─────────────────────────────────────────────────────────────────

@router.post("/invoices/{invoice_id}/propose",
             response_model=ApiSuccess[list[InvoiceDeliveryLinkRead]],
             dependencies=[OFFICE_AND_ABOVE])
def propose_for_invoice(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser,
                        body: Optional[ProposeRequest] = None):
    """Find the delivery notes this invoice is likely to cover."""
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        return ApiSuccess(data=[], message="Invoice not found.")
    _access(db, current_user, invoice.project_id)
    options = body or ProposeRequest()
    links = svc.propose_for_invoice(
        db, invoice_id, actor_id=current_user.id, limit=options.limit,
        auto_confirm_explicit=options.auto_confirm_explicit,
    )
    return ApiSuccess(
        data=[_decorate(db, link) for link in links],
        message=(f"{len(links)} possible delivery note(s) found." if links
                 else "No delivery note from this supplier matches this invoice."),
    )


@router.post("/deliveries/{delivery_id}/propose",
             response_model=ApiSuccess[list[InvoiceDeliveryLinkRead]],
             dependencies=[OFFICE_AND_ABOVE])
def propose_for_delivery(delivery_id: uuid.UUID, db: DbSession, current_user: CurrentUser,
                         body: Optional[ProposeRequest] = None):
    """
    Find the invoices that are likely to bill this delivery.

    The reverse direction is a first-class entry point, not a fallback: a
    delivery note photographed on site routinely arrives weeks before the
    invoice does.
    """
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        return ApiSuccess(data=[], message="Delivery not found.")
    _access(db, current_user, delivery.project_id)
    options = body or ProposeRequest()
    links = svc.propose_for_delivery(
        db, delivery_id, actor_id=current_user.id, limit=options.limit,
        auto_confirm_explicit=options.auto_confirm_explicit,
    )
    return ApiSuccess(
        data=[_decorate(db, link) for link in links],
        message=(f"{len(links)} possible invoice(s) found." if links
                 else "No invoice from this supplier matches this delivery note."),
    )


# ── Decisions ─────────────────────────────────────────────────────────────────

@router.post("/links", response_model=ApiSuccess[InvoiceDeliveryLinkRead], status_code=201,
             dependencies=[OFFICE_AND_ABOVE])
def create_manual_link(body: ManualLinkCreate, db: DbSession, current_user: CurrentUser):
    """Link two documents by hand, when the matcher did not or could not."""
    invoice = db.get(Invoice, body.invoice_id)
    if invoice is not None:
        _access(db, current_user, invoice.project_id)
    link = svc.create_manual_link(db, body.invoice_id, body.delivery_id, current_user.id)
    return ApiSuccess(data=_decorate(db, link), message="Invoice linked to delivery note.")


@router.post("/links/{link_id}/confirm", response_model=ApiSuccess[InvoiceDeliveryLinkRead],
             dependencies=[OFFICE_AND_ABOVE])
def confirm_link(link_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    link = db.get(InvoiceDeliveryLink, link_id)
    if link is not None:
        _access(db, current_user, link.project_id)
    link = svc.confirm_link(db, link_id, current_user.id)
    return ApiSuccess(data=_decorate(db, link), message="Link confirmed.")


@router.post("/links/{link_id}/reject", response_model=ApiSuccess[InvoiceDeliveryLinkRead],
             dependencies=[OFFICE_AND_ABOVE])
def reject_link(link_id: uuid.UUID, db: DbSession, current_user: CurrentUser,
                body: Optional[LinkReject] = None):
    """
    Rule a pair out.

    Not a DELETE: the rejection is what stops the matcher raising the same
    wrong pair on its next run.
    """
    link = db.get(InvoiceDeliveryLink, link_id)
    if link is not None:
        _access(db, current_user, link.project_id)
    link = svc.reject_link(db, link_id, current_user.id, (body.reason if body else None))
    return ApiSuccess(data=_decorate(db, link),
                      message="Proposal rejected. It will not be suggested again.")


@router.put("/links/{link_id}/allocations", response_model=ApiSuccess[InvoiceDeliveryLinkRead],
            dependencies=[OFFICE_AND_ABOVE])
def set_allocations(link_id: uuid.UUID, body: AllocationSet, db: DbSession,
                    current_user: CurrentUser):
    """
    Say which delivered lines this invoice covers.

    PUT, not PATCH: the body is the complete allocation state for the link,
    so a line left out is removed. There is no other way to clear one.
    """
    link = db.get(InvoiceDeliveryLink, link_id)
    if link is not None:
        _access(db, current_user, link.project_id)
    link = svc.set_allocations(
        db, link_id, [a.model_dump() for a in body.allocations], current_user.id)
    return ApiSuccess(data=_decorate(db, link), message="Line allocation saved.")


# ── Reading ───────────────────────────────────────────────────────────────────

@router.get("/invoices/{invoice_id}", response_model=ApiSuccess[dict], dependencies=[ALL_ROLES])
def invoice_state(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """What delivery evidence stands behind this invoice, and the links themselves."""
    invoice = db.get(Invoice, invoice_id)
    if invoice is not None:
        _access(db, current_user, invoice.project_id)
    state = svc.invoice_reconciliation(db, invoice_id)
    state["links"] = [_decorate(db, l).model_dump(mode="json")
                      for l in svc.links_for_invoice(db, invoice_id)]
    return ApiSuccess(data=state)


@router.get("/deliveries/{delivery_id}", response_model=ApiSuccess[dict], dependencies=[ALL_ROLES])
def delivery_state(delivery_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    How far this delivery note has been invoiced, line by line.

    Delivery and invoice state are reported separately on purpose: a
    delivery note arriving is not evidence that anyone has been billed, and
    neither says anything about payment.
    """
    delivery = db.get(Delivery, delivery_id)
    if delivery is not None:
        _access(db, current_user, delivery.project_id)
    state = svc.delivery_reconciliation(db, delivery_id)
    state["links"] = [_decorate(db, l).model_dump(mode="json")
                      for l in svc.links_for_delivery(db, delivery_id)]
    return ApiSuccess(data=state)


@project_router.get("/unmatched-invoices", response_model=ApiSuccess[list[dict]],
                    dependencies=[ALL_ROLES])
def unmatched_invoices(project_id: uuid.UUID, db: DbSession, current_user: CurrentUser,
                       limit: int = Query(default=200, ge=1, le=500)):
    """
    Invoices with no delivery note behind them.

    A pending proposal does not count as matched: an invoice sitting on a
    guess still needs somebody to look at it.
    """
    _access(db, current_user, project_id)
    rows = svc.unmatched_invoices(db, project_id)[:limit]
    return ApiSuccess(data=[{
        "invoice_id": str(i.id), "invoice_number": i.invoice_number,
        "invoice_date": i.invoice_date.isoformat() if i.invoice_date else None,
        "total_amount": float(i.total_amount) if i.total_amount is not None else None,
        "supplier_id": str(i.supplier_id),
        "supplier_name": getattr(getattr(i, "supplier", None), "name", None),
        "proposed_links": svc.invoice_reconciliation(db, i.id)["proposed_links"],
    } for i in rows])


@project_router.get("/unmatched-deliveries", response_model=ApiSuccess[list[dict]],
                    dependencies=[ALL_ROLES])
def unmatched_deliveries(project_id: uuid.UUID, db: DbSession, current_user: CurrentUser,
                         limit: int = Query(default=200, ge=1, le=500)):
    """Delivery notes nobody has billed yet, as far as this system can see."""
    _access(db, current_user, project_id)
    rows = svc.unmatched_deliveries(db, project_id)[:limit]
    return ApiSuccess(data=[{
        "delivery_id": str(d.id),
        "delivery_reference": d.supplier_delivery_note_number or d.delivery_number,
        "delivery_date": d.delivery_date.isoformat() if d.delivery_date else None,
        "supplier_id": str(d.supplier_id),
        "proposed_links": svc.delivery_reconciliation(db, d.id)["proposed_links"],
    } for d in rows])


@project_router.get("/suggested", response_model=ApiSuccess[list[InvoiceDeliveryLinkRead]],
                    dependencies=[ALL_ROLES])
def suggested_matches(project_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """The review queue: everything proposed that nobody has ruled on."""
    _access(db, current_user, project_id)
    return ApiSuccess(data=[_decorate(db, l) for l in svc.pending_proposals(db, project_id)])


# ── Line-to-line ──────────────────────────────────────────────────────────────

@router.get("/links/{link_id}/suggested-lines", response_model=ApiSuccess[dict],
            dependencies=[ALL_ROLES])
def suggested_lines(link_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    Which invoice line pays for which delivered line.

    A GET: nothing is written. The result is a suggestion to feed back to
    the allocations endpoint, and the quantities in it are already capped at
    what was delivered and what is still unclaimed, so a reviewer who
    accepts it as-is cannot create an over-allocation.
    """
    link = db.get(InvoiceDeliveryLink, link_id)
    if link is None:
        return ApiSuccess(data={"link_id": str(link_id), "suggestions": []},
                          message="Link not found.")
    _access(db, current_user, link.project_id)
    result = svc.suggest_line_allocations(db, link_id)
    return ApiSuccess(data=result, message=result["message"])


# ── Project-wide ──────────────────────────────────────────────────────────────

@project_router.get("/material-position", response_model=ApiSuccess[dict],
                    dependencies=[ALL_ROLES])
def material_position(project_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    Per material: invoiced, delivered, reconciled, returned, and outstanding
    on both sides.

    Built from line items on both sides rather than document totals, because
    "how much cement is still owed to us" cannot be answered from totals.
    """
    _access(db, current_user, project_id)
    result = svc.material_position(db, project_id)
    return ApiSuccess(
        data=result,
        message=(
            f"{result['material_count']} material(s); "
            f"{result['with_outstanding_delivery']} with material owed to us and "
            f"{result['with_outstanding_invoicing']} received but not yet billed."
        ),
    )


@project_router.post("/rematch", response_model=ApiSuccess[dict],
                     dependencies=[OFFICE_AND_ABOVE])
def rematch(project_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    Re-run the matcher over everything still unmatched in this project.

    Runs automatically when a document is imported; this is the manual
    trigger for a backlog captured before the feature existed. Idempotent:
    a second run proposes nothing new, because a pair somebody has already
    confirmed or rejected is never raised again.
    """
    _access(db, current_user, project_id)
    result = svc.rematch_project(db, project_id, current_user.id)
    return ApiSuccess(data=result, message=result["message"])
