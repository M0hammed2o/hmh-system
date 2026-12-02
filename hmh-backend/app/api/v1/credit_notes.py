"""
Credit note apportionment endpoints.

Access is checked against the **credit note's** project on every route. A
credit note id is a bare UUID with no project in it, so a route that resolved
the document without then checking its project would be a way around project
and company isolation for anyone who could guess one -- the same reason
invoice_po_links.py checks the invoice's project rather than trusting the path.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException

from app.dependencies import (
    OFFICE_AND_ABOVE,
    ALL_ROLES,
    CurrentUser,
    DbSession,
    check_project_access,
)
from app.models.invoice import Invoice
from app.schemas.common import ApiSuccess
from app.schemas.invoice_item import CreditAllocationRequest
from app.services import credit_note_service as credits

router = APIRouter(tags=["invoices"])


def _credit_or_404(db, credit_note_id: uuid.UUID, current_user) -> Invoice:
    credit = db.get(Invoice, credit_note_id)
    if credit is None:
        raise HTTPException(status_code=404, detail="Credit note not found.")
    check_project_access(db, current_user, credit.project_id)
    if not credit.is_credit_note:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Document '{credit.invoice_number}' is a {credit.document_kind}, "
                f"not a credit note."
            ),
        )
    return credit


@router.get(
    "/credit-notes/{credit_note_id}/position",
    response_model=ApiSuccess[dict],
    dependencies=[ALL_ROLES],
)
def credit_note_position(
    credit_note_id: uuid.UUID, db: DbSession, current_user: CurrentUser
):
    """
    What this credit is worth, what it has been applied to, and what is left.

    The remainder is not an error. It is a credit on the supplier's account:
    money owed back that is not yet attached to a document, which is what
    lets a credit covering several invoices be captured once and apportioned
    as the invoices are identified.
    """
    _credit_or_404(db, credit_note_id, current_user)
    return ApiSuccess(data=credits.credit_position(db, credit_note_id))


@router.post(
    "/credit-notes/{credit_note_id}/allocations",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_AND_ABOVE],
)
def allocate_credit_note(
    credit_note_id: uuid.UUID,
    body: CreditAllocationRequest,
    db: DbSession,
    current_user: CurrentUser,
):
    """
    Apportion a credit note across the invoices it covers.

    Refuses to leave any one invoice net negative. A credit larger than the
    invoice named on it is still capturable -- apportion what belongs to each
    invoice and the remainder stays an account credit -- which is the
    distinction that lets the over-credit check be strict without rejecting
    ordinary supplier paperwork.
    """
    credit = _credit_or_404(db, credit_note_id, current_user)

    # Every target invoice is checked for project access too, not just the
    # credit note. Otherwise a credit on a project the user can reach could be
    # applied to an invoice on one they cannot.
    for allocation in body.allocations:
        target = db.get(Invoice, allocation.invoice_id)
        if target is None:
            raise HTTPException(
                status_code=404,
                detail=f"Invoice {allocation.invoice_id} not found.",
            )
        check_project_access(db, current_user, target.project_id)

    result = credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[a.model_dump() for a in body.allocations],
        actor_id=current_user.id,
        replace=body.replace,
    )
    db.commit()
    return ApiSuccess(
        data=result,
        message=(
            "Credit apportioned. No stock was adjusted and the credited "
            "invoices keep the values the supplier issued."
        ),
    )


@router.get(
    "/invoices/{invoice_id}/credits",
    response_model=ApiSuccess[dict],
    dependencies=[ALL_ROLES],
)
def credits_on_invoice(
    invoice_id: uuid.UUID, db: DbSession, current_user: CurrentUser
):
    """
    What has been credited against one invoice, and what that leaves owing.

    `net_outstanding` is after credits and before payments;
    receipt_evidence_service.outstanding_on_invoice subtracts both. Reported
    separately because the credited position and the paid position answer
    different questions, and adding them together answers neither.
    """
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    check_project_access(db, current_user, invoice.project_id)

    from app.models.credit_note_allocation import CreditNoteAllocation

    rows = (
        db.query(CreditNoteAllocation)
        .filter(CreditNoteAllocation.invoice_id == invoice_id)
        .order_by(CreditNoteAllocation.created_at)
        .all()
    )
    credited = credits.credited_on_invoice(db, invoice_id)
    return ApiSuccess(data={
        "invoice_id": str(invoice_id),
        "invoice_number": invoice.invoice_number,
        "invoice_total": float(invoice.total_amount or 0),
        "credited": float(credited),
        "net_outstanding_before_payments": float(credits.net_outstanding(db, invoice)),
        "credits": [
            {
                "allocation_id": str(row.id),
                "credit_note_id": str(row.credit_note_id),
                "invoice_item_id": (
                    str(row.invoice_item_id) if row.invoice_item_id else None
                ),
                "amount": float(row.amount),
                "note": row.note,
            }
            for row in rows
        ],
        "do_not_sum": [
            "credited",
            "net_outstanding_before_payments",
        ],
        "note": (
            "Credits and payments both reduce what is owed and are reported "
            "apart. Adding them to each other double-counts the settlement."
        ),
    })
