"""
Invoice-to-purchase-order reconciliation endpoints.

Access is checked against the **invoice's** project on every route, including
the ones addressed by link id. A link id is a bare UUID with no project in it,
so a route that resolved the link without then checking its invoice would be a
way around project and company isolation for anyone who could guess one.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.dependencies import (
    OFFICE_AND_ABOVE,
    CurrentUser,
    DbSession,
    check_project_access,
)
from app.models.invoice import Invoice
from app.models.invoice_purchase_order_link import InvoicePurchaseOrderLink
from app.models.purchase_order import PurchaseOrder
from app.schemas.common import ApiSuccess
from app.services import invoice_po_link_service as po_links

router = APIRouter(tags=["invoices"])
project_router = APIRouter(prefix="/projects/{project_id}", tags=["invoices"])


class POLinkCreate(BaseModel):
    purchase_order_id: uuid.UUID
    status: str = Field(default="PROPOSED", description="PROPOSED or CONFIRMED")
    notes: Optional[str] = None


class POLinkStatusWrite(BaseModel):
    status: str = Field(description="PROPOSED, CONFIRMED or REJECTED")


class POAllocationWrite(BaseModel):
    po_item_id: uuid.UUID
    invoice_item_id: Optional[uuid.UUID] = None
    quantity: Optional[float] = Field(default=None, gt=0)
    amount: Optional[float] = Field(default=None, ge=0)
    notes: Optional[str] = None


class POAllocationSet(BaseModel):
    allocations: list[POAllocationWrite] = Field(default_factory=list)


def _invoice_with_access(db, user, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.query(Invoice).filter(Invoice.id == invoice_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    check_project_access(db, user, invoice.project_id)
    return invoice


def _link_with_access(db, user, link_id: uuid.UUID) -> InvoicePurchaseOrderLink:
    link = (
        db.query(InvoicePurchaseOrderLink)
        .filter(InvoicePurchaseOrderLink.id == link_id)
        .first()
    )
    if not link:
        raise HTTPException(status_code=404, detail="Link not found.")
    _invoice_with_access(db, user, link.invoice_id)
    return link


@router.get("/invoices/{invoice_id}/purchase-orders", response_model=ApiSuccess[dict])
def invoice_purchase_orders(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """Which purchase orders this invoice covers, and whether the money agrees."""
    _invoice_with_access(db, current_user, invoice_id)
    return ApiSuccess(data=po_links.invoice_po_reconciliation(db, invoice_id))


@router.post(
    "/invoices/{invoice_id}/purchase-orders",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def add_purchase_order_link(
    invoice_id: uuid.UUID,
    payload: POLinkCreate,
    db: DbSession,
    current_user: CurrentUser,
):
    """Relate this invoice to one more purchase order."""
    _invoice_with_access(db, current_user, invoice_id)
    po_links.link_invoice_to_purchase_order(
        db,
        invoice_id=invoice_id,
        purchase_order_id=payload.purchase_order_id,
        actor_id=current_user.id,
        status=payload.status,
        basis="Added by hand.",
        notes=payload.notes,
    )
    db.commit()
    return ApiSuccess(data=po_links.invoice_po_reconciliation(db, invoice_id))


@router.post(
    "/invoices/{invoice_id}/purchase-orders/match",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def match_purchase_orders(invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """Search for purchase orders this invoice quotes. Idempotent."""
    _invoice_with_access(db, current_user, invoice_id)
    po_links.propose_for_invoice(db, invoice_id, actor_id=current_user.id)
    db.commit()
    return ApiSuccess(data=po_links.invoice_po_reconciliation(db, invoice_id))


@router.patch(
    "/invoice-po-links/{link_id}",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def set_link_status(
    link_id: uuid.UUID,
    payload: POLinkStatusWrite,
    db: DbSession,
    current_user: CurrentUser,
):
    link = _link_with_access(db, current_user, link_id)
    po_links.set_link_status(db, link_id, payload.status, actor_id=current_user.id)
    db.commit()
    return ApiSuccess(data=po_links.invoice_po_reconciliation(db, link.invoice_id))


@router.put(
    "/invoice-po-links/{link_id}/allocations",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def set_allocations(
    link_id: uuid.UUID,
    payload: POAllocationSet,
    db: DbSession,
    current_user: CurrentUser,
):
    """Replace the line-level allocations on this link."""
    _link_with_access(db, current_user, link_id)
    result = po_links.set_po_allocations(
        db,
        link_id,
        [row.model_dump() for row in payload.allocations],
        actor_id=current_user.id,
    )
    db.commit()
    return ApiSuccess(data=result)


@router.get("/purchase-orders/{po_id}/invoiced-position", response_model=ApiSuccess[dict])
def purchase_order_position(po_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    """
    What this order committed, what has been invoiced against it, and what is
    still outstanding — per line and in total.
    """
    po = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
    if not po:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    check_project_access(db, current_user, po.project_id)
    return ApiSuccess(data=po_links.purchase_order_position(db, po_id))
