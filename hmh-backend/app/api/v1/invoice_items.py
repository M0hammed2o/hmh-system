"""
Supplier invoice line items, external invoice capture, and credit notes.

Thin: every rule lives in invoice_item_service and invoice_service. These
routes resolve a project, check access, and shape a response.

Access is checked through the invoice's own project on every route,
including the ones keyed on a line id rather than an invoice id. A line is
reachable by its own uuid, so checking the project only on the
invoice-scoped routes would leave the line-scoped ones as a way around
project isolation.
"""

import uuid
from typing import Optional

from fastapi import APIRouter

from app.core.exceptions import NotFoundError
from app.dependencies import (
    ALL_ROLES, OFFICE_AND_ABOVE, CurrentUser, DbSession, check_project_access,
)
from app.models.invoice import Invoice
from app.models.invoice_item import InvoiceItem
from app.schemas.common import ApiSuccess
from app.schemas.invoice import InvoiceRead
from app.schemas.invoice_item import (
    CreditNoteCreate, ExternalInvoiceCreate, InvoiceItemPatch, InvoiceItemRead,
    InvoiceItemSet, InvoiceItemWrite,
)
from app.services import invoice_item_service as svc
from app.services import invoice_service

router = APIRouter(tags=["invoices"])
project_router = APIRouter(prefix="/projects/{project_id}", tags=["invoices"])


def _invoice_with_access(db, current_user, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError(f"Invoice {invoice_id} not found.")
    check_project_access(db, current_user, invoice.project_id)
    return invoice


def _line_with_access(db, current_user, item_id: uuid.UUID) -> InvoiceItem:
    item = db.get(InvoiceItem, item_id)
    if item is None:
        raise NotFoundError(f"Invoice line {item_id} not found.")
    _invoice_with_access(db, current_user, item.invoice_id)
    return item


def _decorate(db, item: InvoiceItem) -> InvoiceItemRead:
    """
    One line, with how much of it a confirmed delivery accounts for.

    A reviewer looking at an invoice line wants to know whether the material
    arrived. Returning the line without that figure means opening the
    reconciliation screen to answer the only question worth asking about it.
    """
    from app.services import invoice_delivery_link_service as links

    read = InvoiceItemRead.model_validate(item)
    delivered = links._confirmed_invoiced_quantity(db, item.id)
    read.delivered_quantity = delivered
    if item.quantity is not None:
        read.outstanding_quantity = round(max(0.0, float(item.quantity) - delivered), 3)
    return read


# -- Lines on one invoice ------------------------------------------------------

@router.get("/invoices/{invoice_id}/items",
            response_model=ApiSuccess[list[InvoiceItemRead]], dependencies=[ALL_ROLES])
def list_items(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    The invoice's lines, in document order.

    An empty list is a normal answer, not an error: every invoice captured
    before line items existed has none, and so does every invoice whose
    paper has no itemised detail to capture.
    """
    _invoice_with_access(db, current_user, invoice_id)
    items = svc.list_items(db, invoice_id)
    return ApiSuccess(
        data=[_decorate(db, i) for i in items],
        message=(
            f"{len(items)} line(s)." if items else
            "This invoice has no line items. Its header total is the financial figure "
            "on record."
        ),
    )


@router.put("/invoices/{invoice_id}/items",
            response_model=ApiSuccess[dict], dependencies=[OFFICE_AND_ABOVE])
def replace_items(invoice_id: uuid.UUID, body: InvoiceItemSet, db: DbSession,
                  current_user: CurrentUser):
    """
    Make these the invoice's lines.

    PUT, not PATCH: the body is the complete set, so a line left out is
    removed. There is no other way to delete a line captured in error from
    a scan. The response reports the variance against the header and how
    many reconciliation decisions the replacement discarded.
    """
    _invoice_with_access(db, current_user, invoice_id)
    report = svc.replace_items(
        db, invoice_id, [i.model_dump() for i in body.items], current_user.id,
    )
    return ApiSuccess(data=report, message=report["message"])


@router.post("/invoices/{invoice_id}/items",
             response_model=ApiSuccess[InvoiceItemRead], status_code=201,
             dependencies=[OFFICE_AND_ABOVE])
def add_item(invoice_id: uuid.UUID, body: InvoiceItemWrite, db: DbSession,
             current_user: CurrentUser):
    """Append one line, for a line the scan missed."""
    _invoice_with_access(db, current_user, invoice_id)
    item = svc.add_item(db, invoice_id, body.model_dump(), current_user.id)
    return ApiSuccess(data=_decorate(db, item), message="Line added.")


@router.get("/invoices/{invoice_id}/line-reconciliation",
            response_model=ApiSuccess[dict], dependencies=[ALL_ROLES])
def line_reconciliation(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    What the lines add up to, beside what the header says.

    A finding, never a correction. The header stays as the supplier issued
    it; which of the two figures is wrong is a question about the paper.
    """
    _invoice_with_access(db, current_user, invoice_id)
    report = svc.reconcile_against_header(db, invoice_id)
    return ApiSuccess(data=report, message=report["message"])


# -- One line ------------------------------------------------------------------

@router.patch("/invoice-items/{item_id}",
              response_model=ApiSuccess[InvoiceItemRead], dependencies=[OFFICE_AND_ABOVE])
def update_item(item_id: uuid.UUID, body: InvoiceItemPatch, db: DbSession,
                current_user: CurrentUser):
    """
    Correct one line.

    PATCH, because a correction touches one or two fields of a line read off
    a scan and the rest must stay as extracted. The service rebuilds the
    whole line from the merged values so a new quantity cannot be left
    beside a stale total.
    """
    _line_with_access(db, current_user, item_id)
    changes = {
        field: getattr(body, field)
        for field in body.model_fields_set
    }
    item = svc.update_item(db, item_id, changes, current_user.id)
    return ApiSuccess(data=_decorate(db, item), message="Line updated.")


@router.delete("/invoice-items/{item_id}",
               response_model=ApiSuccess[dict], dependencies=[OFFICE_AND_ABOVE])
def delete_item(item_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    Remove one line, renumbering those after it.

    The response names how many reconciliation allocations went with it.
    They cascade, and discarding somebody's reconciliation silently is worse
    than the deletion.
    """
    _line_with_access(db, current_user, item_id)
    result = svc.delete_item(db, item_id, current_user.id)
    return ApiSuccess(
        data=result,
        message=(
            f"Line removed. {result['allocations_discarded']} allocation(s) were "
            f"discarded with it."
            if result["allocations_discarded"] else "Line removed."
        ),
    )


# -- Capturing an externally procured invoice ----------------------------------

@project_router.post("/procurement/external-invoices",
                     response_model=ApiSuccess[dict], status_code=201,
                     dependencies=[OFFICE_AND_ABOVE])
def create_external_invoice(project_id: uuid.UUID, body: ExternalInvoiceCreate,
                            db: DbSession, current_user: CurrentUser):
    """
    Capture a supplier invoice for material bought outside the system.

    No purchase order, quotation, material request or requisition has to
    exist first, and none is created to satisfy a workflow. The response
    carries the invoice, the line-versus-header variance, and any delivery
    notes the matcher found — so a straightforward external purchase is one
    request and one screen.
    """
    check_project_access(db, current_user, project_id)
    result = invoice_service.create_external_invoice(db, project_id, body, current_user.id)
    invoice = result["invoice"]
    proposals = result["proposed_links"]
    confirmed = sum(1 for link in proposals if link.status == "CONFIRMED")
    return ApiSuccess(
        data={
            "invoice": InvoiceRead.model_validate(invoice).model_dump(mode="json"),
            "line_reconciliation": result["reconciliation"],
            "proposed_links": [
                {
                    "link_id": str(link.id), "delivery_id": str(link.delivery_id),
                    "status": link.status,
                    "confidence": float(link.confidence) if link.confidence is not None else None,
                    "method": link.method,
                }
                for link in proposals
            ],
        },
        message=(
            f"Invoice {invoice.invoice_number} captured."
            + (f" {len(proposals)} possible delivery note(s) found"
               + (f", {confirmed} linked automatically on an exact reference."
                  if confirmed else " for review.")
               if proposals else " No delivery note from this supplier matches it yet.")
        ),
    )


@project_router.post("/procurement/credit-notes",
                     response_model=ApiSuccess[InvoiceRead], status_code=201,
                     dependencies=[OFFICE_AND_ABOVE])
def create_credit_note(project_id: uuid.UUID, body: CreditNoteCreate,
                       db: DbSession, current_user: CurrentUser):
    """
    Record a supplier credit note: material returned, or an overcharge.

    Stored as a negative invoice, so it nets against the supplier balance
    and project spend everywhere those are already summed. `total_amount` is
    supplied positive and stored negative.
    """
    check_project_access(db, current_user, project_id)
    credit = invoice_service.create_credit_note(db, project_id, body, current_user.id)
    return ApiSuccess(
        data=InvoiceRead.model_validate(credit),
        message=(
            f"Credit note {credit.invoice_number} recorded for "
            f"{abs(float(credit.total_amount)):,.2f}. It reduces what is owed to this "
            f"supplier; no payment status was changed."
        ),
    )
