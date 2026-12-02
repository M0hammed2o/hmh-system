"""
Company-scoped access administration.

Who may call these
------------------
`OFFICE_ADMIN_AND_ABOVE` — the same gate as the rest of user administration.
Deliberately *not* a new permission: a separate one would be a second
permissions system to keep in step with the first, and the brief's instruction
is to extend the existing architecture rather than compete with it.

The self-lockout guard
----------------------
An administrator may not narrow their own scope or drop their own last grant.
Not paternalism — this is the one mistake in this module that cannot be undone
through the product, because the endpoint that would fix it is the endpoint they
just locked themselves out of. Recovering needs database access.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from app.core.exceptions import ValidationError
from app.dependencies import (
    OFFICE_ADMIN_AND_ABOVE,
    CurrentUser,
    DbSession,
    accessible_company_ids,
)
from app.models.access import COMPANY_SCOPES, UserCompanyAccess
from app.models.company import Company
from app.models.user import User
from app.schemas.common import ApiSuccess
from app.services import audit_service

router = APIRouter(tags=["company-access"])


class CompanyGrantRead(BaseModel):
    company_id: uuid.UUID
    company_name: Optional[str] = None
    can_edit: bool = True


class CompanyAccessRead(BaseModel):
    user_id: uuid.UUID
    full_name: str
    email: str
    role: str
    company_scope: str
    reaches_all_companies: bool
    grants: list[CompanyGrantRead] = Field(default_factory=list)


class CompanyAccessWrite(BaseModel):
    company_scope: str = Field(
        description="ALL_COMPANIES or LISTED_COMPANIES",
    )
    company_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description=(
            "Companies this user may reach. Replaces the existing grants in full. "
            "Ignored while the scope is ALL_COMPANIES, but still stored, so "
            "narrowing the scope later restores these rather than granting nothing."
        ),
    )


def _read(db, user: User) -> CompanyAccessRead:
    rows = (
        db.query(UserCompanyAccess, Company.name)
        .outerjoin(Company, Company.id == UserCompanyAccess.company_id)
        .filter(UserCompanyAccess.user_id == user.id)
        .all()
    )
    return CompanyAccessRead(
        user_id=user.id,
        full_name=user.full_name,
        email=user.email,
        role=user.role.value if hasattr(user.role, "value") else str(user.role),
        company_scope=user.company_scope,
        reaches_all_companies=user.company_scope == "ALL_COMPANIES",
        grants=[
            CompanyGrantRead(
                company_id=row.company_id, company_name=name, can_edit=row.can_edit
            )
            for row, name in rows
        ],
    )


def _get_user_or_404(db, user_id: uuid.UUID) -> User:
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    return user


@router.get(
    "/users/{user_id}/company-access",
    response_model=ApiSuccess[CompanyAccessRead],
    dependencies=[OFFICE_ADMIN_AND_ABOVE],
)
def get_company_access(user_id: uuid.UUID, db: DbSession, current_user: CurrentUser):
    return ApiSuccess(data=_read(db, _get_user_or_404(db, user_id)))


@router.put(
    "/users/{user_id}/company-access",
    response_model=ApiSuccess[CompanyAccessRead],
    dependencies=[OFFICE_ADMIN_AND_ABOVE],
)
def set_company_access(
    user_id: uuid.UUID,
    payload: CompanyAccessWrite,
    db: DbSession,
    current_user: CurrentUser,
):
    """Replace a user's company scope and grants in one call."""
    target = _get_user_or_404(db, user_id)

    if payload.company_scope not in COMPANY_SCOPES:
        raise ValidationError(
            f"'{payload.company_scope}' is not a company scope. "
            f"Use one of: {', '.join(COMPANY_SCOPES)}."
        )

    requested = list(dict.fromkeys(payload.company_ids))
    if requested:
        found = {c.id for c in db.query(Company.id).filter(Company.id.in_(requested)).all()}
        missing = [str(c) for c in requested if c not in found]
        if missing:
            raise ValidationError(
                "These company ids do not exist: " + ", ".join(missing)
            )

    if payload.company_scope == "LISTED_COMPANIES" and not requested:
        raise ValidationError(
            "Scoping a user to listed companies with no companies listed would leave "
            "them unable to open any project. Grant at least one company, or leave the "
            "scope at ALL_COMPANIES."
        )

    # Self-lockout guard. An administrator who removes their own access cannot
    # restore it through this endpoint, because reaching it needs the access
    # they just removed.
    if target.id == current_user.id:
        would_lose = (
            payload.company_scope == "LISTED_COMPANIES"
            and current_user.company_scope == "ALL_COMPANIES"
        )
        if would_lose:
            raise ValidationError(
                "You cannot narrow your own company scope. Ask another administrator "
                "to do it, so that a mistake here does not lock you out of the only "
                "screen that could undo it."
            )
        existing = accessible_company_ids(db, current_user) or set()
        if existing and not set(requested) & existing:
            raise ValidationError(
                "That change would remove every company you can currently reach. "
                "Ask another administrator to make it."
            )

    before = {
        "company_scope": target.company_scope,
        "company_ids": sorted(str(c) for c in (accessible_company_ids(db, target) or [])),
    }

    db.query(UserCompanyAccess).filter(UserCompanyAccess.user_id == target.id).delete(
        synchronize_session=False
    )
    for company_id in requested:
        db.add(
            UserCompanyAccess(
                user_id=target.id,
                company_id=company_id,
                can_edit=True,
                granted_by=current_user.id,
            )
        )
    target.company_scope = payload.company_scope

    audit_service.write_event(
        db,
        action="USER_COMPANY_ACCESS_SET",
        entity_type="user",
        actor_id=current_user.id,
        entity_id=target.id,
        before_value=before,
        after_value={
            "company_scope": payload.company_scope,
            # str() because the JSON audit column cannot serialise UUID.
            "company_ids": sorted(str(c) for c in requested),
        },
        notes=f"Company access set for {target.email}",
    )
    db.commit()
    db.refresh(target)
    return ApiSuccess(data=_read(db, target))


@router.get(
    "/company-access/review",
    response_model=ApiSuccess[dict],
    dependencies=[OFFICE_ADMIN_AND_ABOVE],
)
def company_access_review(db: DbSession, current_user: CurrentUser):
    """
    Which accounts still reach every company, and what is known about each.

    This is the migration review the back-fill could not complete. Migration 0086
    narrowed every account whose companies followed from its project assignments;
    everyone still listed here either has no project assignments to infer from, or
    holds a project whose company has never been recorded. Neither can be resolved
    without someone who knows the business, so neither was guessed.
    """
    from app.models.access import UserProjectAccess
    from app.models.project import Project

    unresolved = []
    for user in db.query(User).filter(User.company_scope == "ALL_COMPANIES").all():
        rows = (
            db.query(Project.company_id, Project.name)
            .join(UserProjectAccess, UserProjectAccess.project_id == Project.id)
            .filter(UserProjectAccess.user_id == user.id)
            .all()
        )
        with_company = {r[0] for r in rows if r[0] is not None}
        without_company = [r[1] for r in rows if r[0] is None]

        if not rows:
            reason = (
                "No project assignments, so no company can be inferred. Office-level "
                "roles normally have none — their scope is a business decision."
            )
        else:
            reason = (
                f"{len(without_company)} assigned project(s) have no company recorded: "
                + ", ".join(without_company[:5])
                + ("…" if len(without_company) > 5 else "")
            )

        unresolved.append(
            {
                "user_id": str(user.id),
                "full_name": user.full_name,
                "role": user.role.value if hasattr(user.role, "value") else str(user.role),
                "is_active": user.is_active,
                "inferable_company_ids": sorted(str(c) for c in with_company),
                "projects_without_company": without_company,
                "reason": reason,
            }
        )

    total_users = db.query(User).count()
    projects_without_company = (
        db.query(Project).filter(Project.company_id.is_(None)).count()
    )
    return ApiSuccess(
        data={
            "total_users": total_users,
            "scoped_users": total_users - len(unresolved),
            "unresolved_users": unresolved,
            "projects_without_company": projects_without_company,
            "note": (
                "Accounts listed here reach every company. That is correct for group "
                "management and for system administrators, and a gap for anyone else. "
                "Setting a project's company resolves everyone assigned to it at once, "
                "so start there."
            ),
        }
    )
