"""
BOQ financial lifecycle reporting.

One endpoint, one shape: every stage of the money reported separately, with the
keys that must not be added together named in the response itself.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.dependencies import CurrentUser, DbSession, check_project_access
from app.schemas.common import ApiSuccess
from app.services import boq_financial_service

# Paths deliberately avoid the "/boq/" prefix. The existing BOQ router already
# serves "/projects/{project_id}/boq/{header_id}", and a literal segment under
# the same prefix is matched by that UUID parameter first — which returns a 422
# about an unparseable UUID rather than this endpoint. A distinct path removes
# the dependency on router registration order entirely.
router = APIRouter(prefix="/projects/{project_id}", tags=["boq"])


@router.get("/boq-financial-position", response_model=ApiSuccess[dict])
def boq_financial_position(
    project_id: uuid.UUID,
    db: DbSession,
    current_user: CurrentUser,
):
    """
    Committed, invoiced, paid, and what is outstanding on each — plus the
    per-BOQ-item breakdown.

    The stages are not added together anywhere in this response, and
    `do_not_sum` names the keys a caller must keep apart. A purchase order that
    has been invoiced and paid appears in all three stages; summing them reports
    three times the spend.
    """
    check_project_access(db, current_user, project_id)
    return ApiSuccess(data=boq_financial_service.project_boq_report(db, project_id))


@router.get("/boq-lifecycle-summary", response_model=ApiSuccess[dict])
def boq_lifecycle_summary(
    project_id: uuid.UUID,
    db: DbSession,
    current_user: CurrentUser,
):
    """The summary without the per-item rows, for a dashboard tile."""
    check_project_access(db, current_user, project_id)
    return ApiSuccess(
        data=boq_financial_service.project_lifecycle_position(db, project_id)
    )
