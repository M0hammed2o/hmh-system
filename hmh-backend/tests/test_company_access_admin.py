"""
Company access on the accounts themselves: how a new one is scoped, and who
may widen it.

Migration 0086 introduced the company boundary across a table where no
account had one, so it had to default existing accounts to ALL_COMPANIES --
defaulting them to the restrictive value would have locked out every login the
moment it ran, including the group management this system exists for.

That is a transitional default for accounts which predate the boundary, and it
was still the default for accounts created *after* it. Every new site clerk was
being granted every company in the group, silently, by a column default that
was correct for an entirely different purpose. These tests are about that, and
about the two ways a boundary gets around: privilege escalation at creation,
and a background worker acting with no request to check.
"""

import uuid

import pytest

from app.core.exceptions import ValidationError
from app.models.access import (
    SCOPE_ALL_COMPANIES, SCOPE_LISTED_COMPANIES, UserCompanyAccess,
)
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.user import UserCreate
from app.services import user_service
from tests.conftest import make_project, make_user


def _company(db, name="Subsidiary"):
    """Same helper shape as tests/test_company_access.py uses."""
    from app.models.company import Company

    row = Company(name=f"{name} {uuid.uuid4().hex[:6]}")
    db.add(row)
    db.flush()
    return row


def _project_in(db, owner_id: str, company):
    """A project owned by `company`. make_project does not take one."""
    from app.models.project import Project

    project = make_project(db, owner_id)
    row = db.query(Project).filter(Project.id == uuid.UUID(project["id"])).one()
    row.company_id = company.id
    db.flush()
    return project


@pytest.fixture()
def admin(db):
    """An account with group-wide reach, which is what creates users."""
    owner = make_user(db, role="OWNER")
    row = db.get(User, uuid.UUID(owner["id"]))
    row.company_scope = SCOPE_ALL_COMPANIES
    db.commit()
    return row


@pytest.fixture()
def confined_admin(db):
    """An office administrator confined to one subsidiary."""
    user = make_user(db, role="OFFICE_ADMIN")
    row = db.get(User, uuid.UUID(user["id"]))
    row.company_scope = SCOPE_LISTED_COMPANIES
    company = _company(db, "Confined Subsidiary")
    db.add(UserCompanyAccess(user_id=row.id, company_id=company.id))
    db.commit()
    return row


# ---- The default for a new account ------------------------------------------

def test_a_new_account_is_confined_to_named_companies(db, admin):
    """
    The gap this closes. Left to the column default a new account came out at
    ALL_COMPANIES, so creating a site clerk granted them the whole group.
    """
    company = _company(db)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="New Office User",
            email=f"new-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_USER,
            company_ids=[company.id],
        ),
        admin.id,
    )
    assert user.company_scope == SCOPE_LISTED_COMPANIES
    assert user.reaches_all_companies is False
    granted = {
        str(row.company_id) for row in
        db.query(UserCompanyAccess).filter(UserCompanyAccess.user_id == user.id).all()
    }
    assert granted == {str(company.id)}


def test_companies_are_derived_from_the_projects_a_user_is_given(db, admin):
    """
    The ordinary case needs nothing extra. "Give this person these projects"
    already says which companies they work in -- the same evidence migration
    0086 used to narrow existing accounts.
    """
    company = _company(db)
    project = _project_in(db, str(admin.id), company)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Site Clerk",
            email=f"clerk-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.SITE_STAFF,
            project_ids=[uuid.UUID(project["id"])],
        ),
        admin.id,
    )
    assert user.company_scope == SCOPE_LISTED_COMPANIES
    granted = {
        str(row.company_id) for row in
        db.query(UserCompanyAccess).filter(UserCompanyAccess.user_id == user.id).all()
    }
    assert granted == {str(company.id)}


def test_an_account_with_no_establishable_company_is_confined_and_reported(db, admin):
    """
    Created, confined, and flagged -- not refused, and not granted the group.

    Refusing broke every existing caller of POST /users, the users screen
    among them, which sends no company at all. Granting the group was the
    original defect. Confined and visible is the only option that is neither,
    and it matches what migration 0086 does for the existing accounts whose
    companies its evidence could not settle.
    """
    from app.models.audit import AuditEvent

    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Unresolved",
            email=f"unres-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_USER,
        ),
        admin.id,
    )
    assert user.company_scope == SCOPE_LISTED_COMPANIES
    assert user.reaches_all_companies is False
    assert db.query(UserCompanyAccess).filter(
        UserCompanyAccess.user_id == user.id
    ).count() == 0

    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.entity_id == user.id)
        .order_by(AuditEvent.created_at.desc())
        .first()
    )
    assert (event.after_value or {}).get("company_scope_unresolved") is True
    assert "company_access_review" in (event.notes or "")


def test_group_wide_access_can_still_be_granted_explicitly(db, admin):
    """
    Group management is what this system is for. The boundary must be
    deliberate, not unavailable.
    """
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Group Finance",
            email=f"group-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_ADMIN,
            company_scope=SCOPE_ALL_COMPANIES,
        ),
        admin.id,
    )
    assert user.company_scope == SCOPE_ALL_COMPANIES
    assert user.reaches_all_companies is True


# ---- Privilege escalation ---------------------------------------------------

def test_a_confined_administrator_cannot_mint_a_group_wide_account(db, confined_admin):
    """
    Otherwise the boundary is one step away from being irrelevant: an
    administrator confined to two subsidiaries creates an account that reaches
    the whole group, logs in as it, and the confinement is gone.
    """
    with pytest.raises(ValidationError) as exc:
        user_service.create_user(
            db,
            UserCreate(
                full_name="Escalated",
                email=f"esc-{uuid.uuid4().hex[:8]}@example.com",
                role=UserRole.OFFICE_ADMIN,
                company_scope=SCOPE_ALL_COMPANIES,
            ),
            confined_admin.id,
        )
    assert "cannot be granted by an account that does not have it" in str(exc.value)


def test_a_confined_administrator_can_still_create_confined_accounts(db, confined_admin):
    """The guard must restrict escalation, not ordinary administration."""
    company = _company(db)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Ordinary",
            email=f"ord-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_USER,
            company_ids=[company.id],
        ),
        confined_admin.id,
    )
    assert user.company_scope == SCOPE_LISTED_COMPANIES


# ---- The grant survives a widening ------------------------------------------

def test_company_grants_are_recorded_even_for_a_group_wide_account(db, admin):
    """
    Kept rather than skipped, so narrowing the scope later restores the
    previous grants instead of silently granting nothing -- the same reasoning
    app/models/access.py gives for keeping them on a widening.
    """
    company = _company(db)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Wide But Listed",
            email=f"wide-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_ADMIN,
            company_scope=SCOPE_ALL_COMPANIES,
            company_ids=[company.id],
        ),
        admin.id,
    )
    rows = db.query(UserCompanyAccess).filter(
        UserCompanyAccess.user_id == user.id
    ).all()
    assert len(rows) == 1


# ---- The audit trail --------------------------------------------------------

def test_the_company_scope_is_in_the_creation_audit_event(db, admin):
    """
    A permission change nobody can reconstruct is a permission change nobody
    can review. The brief asks for audit history on these specifically.
    """
    from app.models.audit import AuditEvent

    company = _company(db)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Audited",
            email=f"aud-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.OFFICE_USER,
            company_ids=[company.id],
        ),
        admin.id,
    )
    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.entity_id == user.id)
        .order_by(AuditEvent.created_at.desc())
        .first()
    )
    assert event is not None
    after = event.after_value or {}
    assert after.get("company_scope") == SCOPE_LISTED_COMPANIES
    assert after.get("company_ids") == [str(company.id)]


def test_derivation_from_projects_is_recorded_as_such(db, admin):
    """
    Whether the companies were stated or inferred matters when reviewing a
    grant: an inferred one is only as good as the project assignment it came
    from.
    """
    from app.models.audit import AuditEvent

    company = _company(db)
    project = _project_in(db, str(admin.id), company)
    user, _ = user_service.create_user(
        db,
        UserCreate(
            full_name="Derived",
            email=f"der-{uuid.uuid4().hex[:8]}@example.com",
            role=UserRole.SITE_STAFF,
            project_ids=[uuid.UUID(project["id"])],
        ),
        admin.id,
    )
    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.entity_id == user.id)
        .order_by(AuditEvent.created_at.desc())
        .first()
    )
    assert (event.after_value or {}).get("companies_derived_from_projects") is True


# ---- Background processing ---------------------------------------------------

def test_auto_posting_re_checks_the_uploaders_boundary(db, admin, monkeypatch):
    """
    A worker runs with no HTTP request, so no dependency enforces anything.

    The upload endpoint checked the boundary, but that was a different request
    and possibly a different week. If the uploader's company access has since
    been narrowed, nothing else in the auto-post path would notice -- and the
    post would create a supplier liability in a company that account can no
    longer reach, recorded as that account's own work.

    Asserted on the guard itself rather than by driving a whole document
    through the worker: what is being tested is that the check is made and
    that a refusal routes to review instead of escaping the worker as an
    HTTPException.
    """
    from fastapi import HTTPException

    from app.models.ai_import import AIImportDocumentStatus
    from app.services import ai_import_service

    calls: list = []

    def refuse(db_, user, project_id):
        calls.append((user.id, project_id))
        raise HTTPException(status_code=403, detail="not your company")

    monkeypatch.setattr(ai_import_service, "check_project_access", refuse, raising=False)
    monkeypatch.setattr(
        "app.dependencies.check_project_access", refuse, raising=True,
    )

    company = _company(db)
    project = _project_in(db, str(admin.id), company)

    class _Doc:
        id = uuid.uuid4()
        uploaded_by = admin.id
        project_id = uuid.UUID(project["id"])
        outcome_reasons: list = []
        processing_outcome = None
        status = AIImportDocumentStatus.READY_TO_POST
        is_legacy = False

    doc = _Doc()
    ai_import_service._auto_post(db, doc, payload=None)

    assert calls, "the boundary was never checked"
    assert doc.status == AIImportDocumentStatus.AWAITING_REVIEW
    codes = [r.get("code") for r in doc.outcome_reasons]
    assert "AUTO_POST_ACCESS_REVOKED" in codes
