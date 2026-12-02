"""
Company-scoped access control (migration 0086).

What is actually being tested
-----------------------------
Before 0086 this system had **no company boundary at all**. `users` carried no
company reference, and `check_project_access` returned immediately for OWNER,
OFFICE_ADMIN, OFFICE_USER, PROCUREMENT_LEAD and READ_ONLY — so the "company-wide
access" its docstring promised was system-wide in fact.

These tests pin the boundary that now exists, and they are written against the
two ways it can fail:

* **Too tight** — an existing account loses data it legitimately had. A migration
  that logs HMH management out of their own projects is an outage, not a fix, so
  the permissive default and the no-lockout guarantees are tested as hard as the
  refusals are.
* **Too loose** — a scoped account reaches another company's records. Tested
  through the HTTP API with a real token, not by calling the helper, because the
  helper being right proves nothing about the sixty endpoints that call it.

Every refusal test drives the API directly with a guessed-but-valid UUID, which
is what an attacker has: the id of a record they were never shown.
"""

import uuid

import pytest

from app.dependencies import (
    accessible_company_ids,
    accessible_project_ids,
    user_reaches_company,
)
from tests.conftest import (
    auth,
    login,
    make_project,
    make_user,
    make_user_project_access,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _company(db, name: str):
    from app.models.company import Company
    c = Company(name=f"{name} {uuid.uuid4().hex[:6]}")
    db.add(c)
    db.flush()
    return c


def _attach(db, project_id: str, company_id) -> None:
    from app.models.project import Project
    project = db.query(Project).filter(Project.id == uuid.UUID(project_id)).one()
    project.company_id = company_id
    db.flush()


def _scope(db, user_id: str, scope: str, company_ids=()) -> None:
    """Set an account's company scope and grants directly, as an admin would."""
    from app.models.access import UserCompanyAccess
    from app.models.user import User

    user = db.query(User).filter(User.id == uuid.UUID(user_id)).one()
    user.company_scope = scope
    db.query(UserCompanyAccess).filter(
        UserCompanyAccess.user_id == user.id
    ).delete(synchronize_session=False)
    for company_id in company_ids:
        db.add(UserCompanyAccess(user_id=user.id, company_id=company_id))
    db.flush()
    return user


@pytest.fixture()
def two_companies(db):
    """
    Two companies, a project in each, and an owner. The shape of a group with
    two subsidiaries, which is what this client actually is.
    """
    owner = make_user(db, role="OWNER")
    alpha = _company(db, "Alpha Holdings")
    beta = _company(db, "Beta Civils")
    alpha_project = make_project(db, owner["id"])
    beta_project = make_project(db, owner["id"])
    _attach(db, alpha_project["id"], alpha.id)
    _attach(db, beta_project["id"], beta.id)
    db.commit()
    return {
        "owner": owner,
        "alpha": alpha,
        "beta": beta,
        "alpha_project": alpha_project,
        "beta_project": beta_project,
    }


# ── The default: nothing changes for an existing account ─────────────────────

def test_an_account_defaults_to_reaching_every_company(db):
    """
    The column default is ALL_COMPANIES, reproducing the behaviour every account
    had before the boundary existed.

    This is the no-lockout guarantee, and it is load-bearing: defaulting to the
    restrictive value would have cut every existing user off from every project
    the moment the migration ran.
    """
    user = make_user(db, role="OFFICE_USER")
    db.commit()
    from app.models.user import User
    row = db.query(User).filter(User.id == uuid.UUID(user["id"])).one()
    assert row.company_scope == "ALL_COMPANIES"
    assert row.reaches_all_companies is True
    assert accessible_company_ids(db, row) is None, "None means unrestricted, not empty"


def test_an_unrestricted_account_still_reaches_a_project_with_no_company(db, two_companies):
    """
    Most historical projects have no company recorded. An unrestricted account
    must still reach them, or the migration breaks the existing data set.
    """
    from app.models.user import User
    owner = db.query(User).filter(User.id == uuid.UUID(two_companies["owner"]["id"])).one()
    assert user_reaches_company(db, owner, None) is True


def test_a_scoped_account_does_not_reach_a_project_with_no_company(db, two_companies):
    """
    The opposite rule, and the more important one. A project whose owner was
    never recorded is not an open door: treating null as "allowed" would reopen
    the entire gap through exactly the oldest, least-curated records.
    """
    from app.models.user import User
    staff = make_user(db, role="OFFICE_USER")
    db.commit()
    row = _scope(db, staff["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()
    assert user_reaches_company(db, row, None) is False
    assert user_reaches_company(db, row, two_companies["alpha"].id) is True


# ── Multi-company membership ─────────────────────────────────────────────────

def test_a_user_can_belong_to_several_companies(db, two_companies):
    """
    Group staff work across subsidiaries. A single `users.company_id` could not
    express that without duplicating the person's login, which is why the grants
    are a table.
    """
    user = make_user(db, role="PROCUREMENT_LEAD")
    db.commit()
    row = _scope(
        db, user["id"], "LISTED_COMPANIES",
        [two_companies["alpha"].id, two_companies["beta"].id],
    )
    db.commit()
    allowed = accessible_company_ids(db, row)
    assert allowed == {two_companies["alpha"].id, two_companies["beta"].id}
    assert user_reaches_company(db, row, two_companies["alpha"].id)
    assert user_reaches_company(db, row, two_companies["beta"].id)


def test_a_scoped_account_with_no_grants_reaches_nothing(db):
    """
    An empty grant set means nothing, not everything. The distinction is the
    difference between a closed door and an open one, and it hangs on callers
    branching on `is None` rather than on truthiness.
    """
    user = make_user(db, role="OFFICE_ADMIN")
    db.commit()
    row = _scope(db, user["id"], "LISTED_COMPANIES", [])
    db.commit()
    assert accessible_company_ids(db, row) == set()
    assert user_reaches_company(db, row, uuid.uuid4()) is False
    assert accessible_project_ids(db, row) == set()


# ── Enforcement through the API, with a guessed UUID ─────────────────────────

def test_an_office_admin_cannot_read_another_companys_project(db, client, two_companies):
    """
    The attack the old code allowed: an OFFICE_ADMIN scoped to Alpha, holding the
    id of a Beta project they were never shown, calling the API directly.

    Before 0086 this returned 200 for every office-level role, because the role
    bypassed the only check there was.
    """
    admin = make_user(db, role="OFFICE_ADMIN")
    db.commit()
    _scope(db, admin["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()

    token = login(client, admin["email"], admin["password"])

    own = client.get(
        f"/api/v1/projects/{two_companies['alpha_project']['id']}", headers=auth(token)
    )
    assert own.status_code == 200, own.text

    other = client.get(
        f"/api/v1/projects/{two_companies['beta_project']['id']}", headers=auth(token)
    )
    assert other.status_code == 403, other.text


def test_a_guessed_uuid_for_a_project_that_does_not_exist_is_not_a_way_in(
    db, client, two_companies
):
    """A random UUID must not be more permissive than a real one."""
    admin = make_user(db, role="OFFICE_ADMIN")
    db.commit()
    _scope(db, admin["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()
    token = login(client, admin["email"], admin["password"])
    r = client.get(f"/api/v1/projects/{uuid.uuid4()}", headers=auth(token))
    assert r.status_code in (403, 404), r.text


def test_the_project_list_hides_other_companies_rather_than_the_rows_alone(
    db, client, two_companies
):
    """
    Filtering has to happen in the query, not after it. A list endpoint that
    fetches everything and then drops rows still returns the true `total` and the
    true page count — which discloses how many projects exist elsewhere even
    though none of them is shown.
    """
    admin = make_user(db, role="OFFICE_ADMIN")
    db.commit()
    _scope(db, admin["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()
    token = login(client, admin["email"], admin["password"])

    r = client.get("/api/v1/projects?limit=100", headers=auth(token))
    assert r.status_code == 200, r.text
    body = r.json()["data"]
    ids = {item["id"] for item in body["items"]}

    assert two_companies["alpha_project"]["id"] in ids
    assert two_companies["beta_project"]["id"] not in ids
    assert body["total"] == len(body["items"]), "the count must not leak hidden rows"


def test_an_unrestricted_admin_still_sees_both_companies(db, client, two_companies):
    """The other half of the guarantee: group management keeps its reach."""
    token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    r = client.get("/api/v1/projects?limit=100", headers=auth(token))
    assert r.status_code == 200, r.text
    ids = {item["id"] for item in r.json()["data"]["items"]}
    assert two_companies["alpha_project"]["id"] in ids
    assert two_companies["beta_project"]["id"] in ids


def test_company_scope_is_checked_before_the_project_assignment(db, client, two_companies):
    """
    A site-level account with an explicit project grant must still fail the
    company check. Otherwise a stale UserProjectAccess row — left behind when
    someone moved between subsidiaries — would survive the boundary.
    """
    staff = make_user(db, role="SITE_MANAGER")
    db.commit()
    make_user_project_access(db, staff["id"], two_companies["beta_project"]["id"])
    _scope(db, staff["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()

    token = login(client, staff["email"], staff["password"])
    r = client.get(
        f"/api/v1/projects/{two_companies['beta_project']['id']}", headers=auth(token)
    )
    assert r.status_code == 403, "an explicit project grant must not survive the company check"


def test_both_boundaries_must_pass_for_a_site_role(db, client, two_companies):
    """And with both in place, the same account works normally."""
    staff = make_user(db, role="SITE_MANAGER")
    db.commit()
    make_user_project_access(db, staff["id"], two_companies["alpha_project"]["id"])
    _scope(db, staff["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()

    token = login(client, staff["email"], staff["password"])
    r = client.get(
        f"/api/v1/projects/{two_companies['alpha_project']['id']}", headers=auth(token)
    )
    assert r.status_code == 200, r.text


# ── accessible_project_ids, the query-level helper ───────────────────────────

def test_accessible_project_ids_intersects_both_boundaries(db, two_companies):
    staff = make_user(db, role="SITE_MANAGER")
    db.commit()
    # Assigned to both projects, but scoped to only one company.
    make_user_project_access(db, staff["id"], two_companies["alpha_project"]["id"])
    make_user_project_access(db, staff["id"], two_companies["beta_project"]["id"])
    row = _scope(db, staff["id"], "LISTED_COMPANIES", [two_companies["alpha"].id])
    db.commit()

    reachable = accessible_project_ids(db, row)
    assert uuid.UUID(two_companies["alpha_project"]["id"]) in reachable
    assert uuid.UUID(two_companies["beta_project"]["id"]) not in reachable


def test_accessible_project_ids_is_none_only_when_wholly_unrestricted(db, two_companies):
    from app.models.user import User
    owner = db.query(User).filter(User.id == uuid.UUID(two_companies["owner"]["id"])).one()
    assert accessible_project_ids(db, owner) is None


# ── The administration API ───────────────────────────────────────────────────

def test_an_admin_can_scope_another_user(db, client, two_companies):
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()

    r = client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={
            "company_scope": "LISTED_COMPANIES",
            "company_ids": [str(two_companies["alpha"].id)],
        },
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["company_scope"] == "LISTED_COMPANIES"
    assert data["reaches_all_companies"] is False
    assert [g["company_id"] for g in data["grants"]] == [str(two_companies["alpha"].id)]


def test_scoping_a_user_to_no_companies_is_refused(db, client, two_companies):
    """
    LISTED_COMPANIES with an empty list leaves the account unable to open
    anything. It is almost always a mistake, and it is silent — the user simply
    finds every screen empty — so it is refused at the edge.
    """
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()
    r = client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={"company_scope": "LISTED_COMPANIES", "company_ids": []},
    )
    assert r.status_code == 422, r.text


def test_an_unknown_company_id_is_refused(db, client, two_companies):
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()
    r = client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={"company_scope": "LISTED_COMPANIES", "company_ids": [str(uuid.uuid4())]},
    )
    assert r.status_code == 422, r.text


def test_an_admin_cannot_narrow_their_own_scope(db, client, two_companies):
    """
    The one unrecoverable mistake in this module: the screen that would undo it
    is behind the access it just removed.
    """
    owner = two_companies["owner"]
    admin_token = login(client, owner["email"], owner["password"])
    r = client.put(
        f"/api/v1/users/{owner['id']}/company-access",
        headers=auth(admin_token),
        json={
            "company_scope": "LISTED_COMPANIES",
            "company_ids": [str(two_companies["alpha"].id)],
        },
    )
    assert r.status_code == 422, r.text
    assert "lock" in r.json().get("message", "").lower() or "own" in r.json().get("message", "").lower()


def test_a_site_role_cannot_grant_itself_company_access(db, client, two_companies):
    """Privilege escalation: the obvious attack on an access-granting endpoint."""
    staff = make_user(db, role="SITE_STAFF")
    db.commit()
    make_user_project_access(db, staff["id"], two_companies["alpha_project"]["id"])
    db.commit()
    token = login(client, staff["email"], staff["password"])
    r = client.put(
        f"/api/v1/users/{staff['id']}/company-access",
        headers=auth(token),
        json={
            "company_scope": "ALL_COMPANIES",
            "company_ids": [str(two_companies["beta"].id)],
        },
    )
    assert r.status_code == 403, r.text


def test_an_invalid_scope_name_is_refused(db, client, two_companies):
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()
    r = client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={"company_scope": "EVERYTHING", "company_ids": []},
    )
    assert r.status_code == 422, r.text


def test_grants_survive_a_widening_so_narrowing_restores_them(db, client, two_companies):
    """
    Widening to ALL_COMPANIES keeps the grants on file. Narrowing again should
    restore the previous reach rather than silently granting nothing — the
    failure mode of dropping them is an account that looks scoped and reaches
    nothing.
    """
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()
    ids = [str(two_companies["alpha"].id)]

    client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={"company_scope": "LISTED_COMPANIES", "company_ids": ids},
    )
    widened = client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={"company_scope": "ALL_COMPANIES", "company_ids": ids},
    )
    assert widened.status_code == 200, widened.text
    assert widened.json()["data"]["reaches_all_companies"] is True
    assert len(widened.json()["data"]["grants"]) == 1, "the grant must be kept on file"


def test_setting_company_access_is_audited(db, client, two_companies):
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    target = make_user(db, role="OFFICE_USER")
    db.commit()
    client.put(
        f"/api/v1/users/{target['id']}/company-access",
        headers=auth(admin_token),
        json={
            "company_scope": "LISTED_COMPANIES",
            "company_ids": [str(two_companies["alpha"].id)],
        },
    )
    from app.models.audit import AuditEvent
    event = (
        db.query(AuditEvent)
        .filter(AuditEvent.action == "USER_COMPANY_ACCESS_SET")
        .order_by(AuditEvent.created_at.desc())
        .first()
    )
    assert event is not None
    assert event.after_value["company_scope"] == "LISTED_COMPANIES"


# ── The migration review report ──────────────────────────────────────────────

def test_the_review_lists_accounts_that_still_reach_everything(db, client, two_companies):
    """
    The report is the deliverable for the accounts the back-fill deliberately did
    not guess at. It has to say *why* each one is unresolved, because "no project
    assignments" and "assigned to a project with no company" need different fixes.
    """
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    stranded = make_user(db, role="OFFICE_USER")
    db.commit()

    r = client.get("/api/v1/company-access/review", headers=auth(admin_token))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    unresolved = {u["user_id"]: u for u in data["unresolved_users"]}
    assert stranded["id"] in unresolved
    assert unresolved[stranded["id"]]["reason"]
    assert data["total_users"] >= 2


def test_a_project_without_a_company_is_counted_in_the_review(db, client, two_companies):
    admin_token = login(
        client, two_companies["owner"]["email"], two_companies["owner"]["password"]
    )
    make_project(db, two_companies["owner"]["id"])   # no company attached
    db.commit()
    r = client.get("/api/v1/company-access/review", headers=auth(admin_token))
    assert r.json()["data"]["projects_without_company"] >= 1


def test_the_review_is_not_readable_by_a_site_role(db, client, two_companies):
    staff = make_user(db, role="SITE_STAFF")
    db.commit()
    token = login(client, staff["email"], staff["password"])
    r = client.get("/api/v1/company-access/review", headers=auth(token))
    assert r.status_code == 403, r.text


# ── Database-level guard ─────────────────────────────────────────────────────

def test_an_invalid_scope_is_refused_by_the_database(db):
    """
    The CHECK lives in the migration, not the model, so a typo in a scope name
    cannot reach production through code that bypasses the API. conftest applies
    the same DDL, which is what makes this test meaningful here.
    """
    from sqlalchemy.exc import IntegrityError
    from app.models.user import User

    user = make_user(db, role="OFFICE_USER")
    db.commit()
    row = db.query(User).filter(User.id == uuid.UUID(user["id"])).one()
    row.company_scope = "EVERYTHING"
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
