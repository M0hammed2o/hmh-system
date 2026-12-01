"""
Supplier statement reconciliation.

A statement is never posted. These routes compare one against the invoices
and payments already recorded and report the gaps; nothing is created,
changed, or marked as paid. See supplier_statement_service for why.
"""

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.core.exceptions import NotFoundError, ValidationError
from app.dependencies import (
    OFFICE_AND_ABOVE, CurrentUser, DbSession, check_project_access,
)
from app.schemas.common import ApiSuccess
from app.services import supplier_statement_service as svc

router = APIRouter(tags=["suppliers"])


class StatementLine(BaseModel):
    """One row off the statement: a document reference and what is claimed for it."""

    reference: str = Field(min_length=1)
    amount: float
    document_date: Optional[date] = None


class StatementReconcileRequest(BaseModel):
    """
    The statement as read, plus the account it belongs to.

    `project_id` is required rather than optional. A supplier delivers to
    several projects, and a reconciliation that spans all of them reports
    missing invoices somebody has no single place to act on — and, more
    importantly, it would show a caller invoices from projects they are not
    entitled to see. Scoping it is what makes the project-access check on
    this route meaningful.
    """

    project_id: uuid.UUID
    lines: list[StatementLine] = Field(min_length=1)
    statement_total: Optional[float] = None
    statement_date: Optional[date] = None


@router.post("/suppliers/{supplier_id}/statement-reconciliation",
             response_model=ApiSuccess[dict], dependencies=[OFFICE_AND_ABOVE])
def reconcile_statement(supplier_id: uuid.UUID, body: StatementReconcileRequest,
                        db: DbSession, current_user: CurrentUser):
    """
    Compare a supplier's statement with what this system holds.

    Reports four things per line — recorded, amount differs, not recorded,
    or settled here and still showing on their account — plus the invoices
    we hold that the statement does not mention, which is how a duplicate
    capture on our side surfaces.

    A POST because the statement's lines are the request body; it writes
    nothing, and `liability_created` is returned as false on every response
    so a caller can assert on it.
    """
    check_project_access(db, current_user, body.project_id)
    result = svc.reconcile(
        db, supplier_id,
        [{"reference": line.reference, "amount": line.amount} for line in body.lines],
        project_id=body.project_id,
        statement_total=body.statement_total,
        statement_date=body.statement_date,
    )
    return ApiSuccess(data=result, message=result["message"])


@router.post("/ai-import/documents/{document_id}/statement-reconciliation",
             response_model=ApiSuccess[dict], dependencies=[OFFICE_AND_ABOVE])
def reconcile_imported_statement(document_id: uuid.UUID, db: DbSession,
                                 current_user: CurrentUser):
    """
    Reconcile a statement that came in through the import pipeline.

    The replacement for posting it: the document has a supplier and a
    project, its extraction has the lines, and this is what to do with them
    instead of creating a liability for every line.
    """
    from app.models.ai_import import AIImportDocument, AIImportExtraction
    from app.schemas.ai_import import DocumentExtractionPayload

    document = db.get(AIImportDocument, document_id)
    if document is None:
        raise NotFoundError(f"Document {document_id} not found.")
    if document.project_id is None:
        raise ValidationError(
            "This statement is not assigned to a project, so there is no account scope "
            "to reconcile it within. Assign the project first."
        )
    check_project_access(db, current_user, document.project_id)

    extraction = (
        db.query(AIImportExtraction)
        .filter(
            AIImportExtraction.document_id == document_id,
            AIImportExtraction.is_current.is_(True),
        )
        .first()
    )
    if extraction is None:
        raise ValidationError(
            "This document has not been extracted yet, so it has no lines to compare."
        )

    payload = DocumentExtractionPayload(
        fields=extraction.fields or {},
        line_items=extraction.line_items or [],
    )
    result = svc.reconcile_document(db, document, payload, project_id=document.project_id)
    return ApiSuccess(data=result, message=result["message"])
