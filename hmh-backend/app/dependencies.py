"""
FastAPI dependency functions.

These are the shared building blocks that route handlers inject via Depends().
"""

import uuid
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from sqlalchemy.orm import Session

from app.core.logging_config import get_logger
from app.core.security import decode_token
from app.models.enums import UserRole

_auth_log = get_logger("hmh.auth")
from app.db.session import get_db
from app.models.user import User

# Re-export get_db so route files only need to import from dependencies
DbSession = Annotated[Session, Depends(get_db)]

# ── JWT bearer extraction ─────────────────────────────────────────────────────
_bearer = HTTPBearer(auto_error=False)

BearerCredentials = Annotated[
    HTTPAuthorizationCredentials | None, Depends(_bearer)
]


def _extract_token_payload(credentials: BearerCredentials) -> dict:
    """Decode and validate the Bearer token from the Authorization header."""
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(credentials.credentials)
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


def get_current_user_payload(
    credentials: BearerCredentials,
) -> dict:
    """
    Dependency: returns the decoded JWT payload dict.
    Use this in route handlers until a full User ORM object is needed.
    """
    return _extract_token_payload(credentials)


CurrentUserPayload = Annotated[dict, Depends(get_current_user_payload)]


def get_current_user(
    payload: CurrentUserPayload,
    db: DbSession,
) -> User:
    """
    Dependency: resolves the JWT payload to a live User ORM object.
    Raises 401 if the user is missing or inactive.
    """
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: UserRole):
    """
    Dependency factory — restricts a route to users with one of the given roles.

    Usage::

        @router.get("/admin")
        def admin_only(
            payload: CurrentUserPayload,
            _: None = Depends(require_roles(UserRole.OWNER, UserRole.OFFICE_ADMIN)),
        ):
            ...
    """
    allowed = [r.value for r in roles]

    def _check(payload: CurrentUserPayload) -> None:
        user_role = payload.get("role")
        if user_role not in allowed:
            _auth_log.warning(
                "access_denied role=%r allowed=%r user=%s",
                user_role, allowed, payload.get("sub"),
            )
            # Give a clear message to read-only accounts
            if user_role == "READ_ONLY":
                detail = (
                    "Owner account is read-only. "
                    "This action is not permitted in view-only mode. "
                    "Contact an admin if you need to make changes."
                )
            else:
                detail = f"Role '{user_role}' is not permitted. Required: {allowed}"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )
    return Depends(_check)


# ── Convenience role aliases ──────────────────────────────────────────────────
OWNER_ONLY = require_roles(UserRole.OWNER)
OFFICE_ADMIN_AND_ABOVE = require_roles(UserRole.OWNER, UserRole.OFFICE_ADMIN)
OFFICE_AND_ABOVE = require_roles(
    UserRole.OWNER, UserRole.OFFICE_ADMIN, UserRole.OFFICE_USER, UserRole.PROCUREMENT_LEAD
)
ALL_ROLES = require_roles(*list(UserRole))
# All roles that can perform write operations (excludes READ_ONLY view-only accounts)
WRITE_ROLES = require_roles(
    UserRole.OWNER,
    UserRole.OFFICE_ADMIN,
    UserRole.OFFICE_USER,
    UserRole.PROCUREMENT_LEAD,
    UserRole.SITE_MANAGER,
    UserRole.SITE_STAFF,
)
# Restricted to the procurement lead role — used for final MR approval and override
PROCUREMENT_LEAD_ONLY = require_roles(UserRole.OWNER, UserRole.PROCUREMENT_LEAD)


# ── Project isolation helper ──────────────────────────────────────────────────

_PROJECT_ACCESS_BYPASS = {
    UserRole.OWNER,
    UserRole.OFFICE_ADMIN,
    UserRole.OFFICE_USER,
    UserRole.PROCUREMENT_LEAD,
    UserRole.READ_ONLY,
}


def accessible_company_ids(db: Session, user: User) -> Optional[set[uuid.UUID]]:
    """
    The companies this user may reach, or ``None`` meaning "every company".

    ``None`` is not "no companies" — it is the unrestricted answer, and callers
    must branch on ``is None`` before treating the result as a filter. An empty
    set genuinely means the user may reach nothing, which is the correct outcome
    for a LISTED_COMPANIES account with no grants.
    """
    if getattr(user, "company_scope", "ALL_COMPANIES") == "ALL_COMPANIES":
        return None

    from app.models.access import UserCompanyAccess
    rows = (
        db.query(UserCompanyAccess.company_id)
        .filter(UserCompanyAccess.user_id == user.id)
        .all()
    )
    return {row[0] for row in rows}


def user_reaches_company(
    db: Session,
    user: User,
    company_id: Optional[uuid.UUID],
) -> bool:
    """
    Whether this user may work inside the given company.

    A ``company_id`` of ``None`` — a project with no company recorded — is
    reachable only by an ALL_COMPANIES account. Allowing everyone through on a
    null would reopen the whole gap through any record whose company was never
    set, which is the most likely state for exactly the old data this boundary
    is meant to contain.
    """
    allowed = accessible_company_ids(db, user)
    if allowed is None:
        return True
    if company_id is None:
        return False
    return company_id in allowed


def _project_company_id(db: Session, project_id: uuid.UUID) -> Optional[uuid.UUID]:
    from app.models.project import Project
    row = db.query(Project.company_id).filter(Project.id == project_id).first()
    return row[0] if row else None


def check_project_access(
    db: Session,
    user: User,
    project_id: uuid.UUID,
) -> None:
    """
    Raise HTTP 403 if the user does not have access to the given project.

    Two independent boundaries, applied in this order:

    1. **Company.** Every role, including OWNER, must be able to reach the
       project's company. An account scoped to ALL_COMPANIES passes this
       trivially, which is what group management needs; an account scoped to
       LISTED_COMPANIES passes only for the companies granted to it.

    2. **Project.** Site-level roles (SITE_MANAGER, SITE_STAFF,
       SITE_MANAGER_VIEW) must additionally hold an explicit UserProjectAccess
       row. Office-level roles are company-wide within the companies they reach.

    Before migration 0086 only step 2 existed, and the five roles in
    ``_PROJECT_ACCESS_BYPASS`` skipped it — so "company-wide" was system-wide,
    because no company boundary was recorded anywhere. Step 1 is that boundary.

    Call this after fetching a resource by ID to enforce isolation::

        po = _get_po_or_404(db, po_id)
        check_project_access(db, current_user, po.project_id)
    """
    # 1 — company boundary, applied to every role.
    if getattr(user, "company_scope", "ALL_COMPANIES") != "ALL_COMPANIES":
        company_id = _project_company_id(db, project_id)
        if not user_reaches_company(db, user, company_id):
            _auth_log.warning(
                "company_access_denied user=%s project=%s company=%s role=%s",
                user.id, project_id, company_id, user.role,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "You do not have access to this project's resources."
                    if company_id is not None else
                    "This project has no company recorded, so access to it cannot be "
                    "established. Ask an administrator to set the project's company."
                ),
            )

    # 2 — project boundary, for site-level roles only.
    if user.role in _PROJECT_ACCESS_BYPASS:
        return

    from app.models.access import UserProjectAccess
    access = (
        db.query(UserProjectAccess)
        .filter(
            UserProjectAccess.user_id == user.id,
            UserProjectAccess.project_id == project_id,
        )
        .first()
    )
    if not access:
        _auth_log.warning(
            "project_access_denied user=%s project=%s role=%s",
            user.id, project_id, user.role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this project's resources.",
        )


def accessible_project_ids(db: Session, user: User) -> Optional[set[uuid.UUID]]:
    """
    Every project id this user may reach, or ``None`` for "no restriction".

    This is the query-level counterpart to ``check_project_access``. A list
    endpoint that fetches rows and then checks each one leaks the *count* and the
    pagination shape even when it hides the rows; filtering in the query does not.
    """
    from app.models.access import UserProjectAccess
    from app.models.project import Project

    companies = accessible_company_ids(db, user)
    unrestricted_role = user.role in _PROJECT_ACCESS_BYPASS

    if companies is None and unrestricted_role:
        return None

    q = db.query(Project.id)
    if companies is not None:
        # Projects with no company are deliberately excluded here, matching
        # user_reaches_company: an unestablished owner is not an open door.
        q = q.filter(Project.company_id.in_(companies)) if companies else q.filter(False)
    if not unrestricted_role:
        q = q.join(
            UserProjectAccess,
            (UserProjectAccess.project_id == Project.id)
            & (UserProjectAccess.user_id == user.id),
        )
    return {row[0] for row in q.all()}
