"""
Tests — pipeline step 6: the supplier invoice.

Step 6 used to render the invoice once one existed and render nothing at all
when one did not, which is the state every request is in when it arrives
there. The screen said "Invoice Received" and offered no control of any kind.
Reported from MR-86D34CE5-0003 (Fuel Up, R7 867.50), parked on step 6 of 7.

Three ways forward now, per purchase order because invoices are per purchase
order: upload the supplier's document with the figures, key the figures in
without a document, or record that no invoice is coming. The first two are the
ordinary POST /projects/{id}/invoices/ and are exercised here through that
route; the third is POST /mrs/{mr}/pos/{po}/skip-invoice.

The tests that matter most are the two step-transition ones. Completion used
to read `has_any_invoice`:

  * `any` was already wrong for a multi-supplier request — the first invoice
    marked step 6 COMPLETE while the second supplier's was outstanding, and
    the step then stopped offering anywhere to capture it.
  * and it would have left step 7 WAITING for ever behind a skip, which is the
    same defect that was found on step 3 / step 4 when skipping the supplier
    email moved a request off step 3 with nowhere to go.

Nothing here posts to a ledger, pays anything, or creates a supplier
liability, and the assertions say so where it is load-bearing.
"""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.conftest import (
    auth, login,
    make_item, make_lot, make_project, make_site,
    make_supplier, make_user, make_user_project_access,
)


# ── Fixtures and helpers ──────────────────────────────────────────────────────

@pytest.fixture()
def s6(db: Session, client: TestClient):
    owner    = make_user(db, role="OWNER")
    office   = make_user(db, role="OFFICE_USER")
    site_mgr = make_user(db, role="SITE_MANAGER")
    project  = make_project(db, owner["id"])
    site     = make_site(db, project["id"])
    make_lot(db, project["id"], site["id"])
    make_item(db)
    supplier_a = make_supplier(db, email="a@example.test")
    supplier_b = make_supplier(db, email="b@example.test")
    make_user_project_access(db, office["id"],   project["id"])
    make_user_project_access(db, site_mgr["id"], project["id"])
    db.flush()
    return {
        "owner": owner, "office": office, "site_mgr": site_mgr,
        "project": project, "site": site,
        "supplier_a": supplier_a, "supplier_b": supplier_b,
    }


def _mr_with_pos(db, client, tok, owner_tok, s6, suppliers=None, price=786.75):
    """
    Drive a request all the way to "has purchase orders, has no invoices" —
    which is exactly the state step 6 had no answer for.

    One quote per supplier, approved by the owner, then one finalise call
    groups them into one PO per supplier.
    """
    from app.models.mr_quote import MRQuote

    suppliers = suppliers or [s6["supplier_a"]]
    r = client.post(
        f"/api/v1/projects/{s6['project']['id']}/material-requests/",
        json={
            "site_id": s6["site"]["id"],
            "priority": "NORMAL",
            "delivery_destination": "SITE_STORE",
            "preferred_supplier_id": suppliers[0]["id"],
            "items": [{"description": "Diesel", "requested_quantity": 10.0, "unit": "L"}],
        },
        headers=auth(tok),
    )
    assert r.status_code == 201, r.text
    mr = r.json()["data"]

    client.post(f"/api/v1/material-requests/{mr['id']}/submit", headers=auth(tok))
    client.post(f"/api/v1/material-requests/{mr['id']}/approve", json={}, headers=auth(tok))

    for sup in suppliers:
        q = MRQuote(
            material_request_id=uuid.UUID(mr["id"]),
            supplier_id=uuid.UUID(sup["id"]),
            description="Diesel",
            quoted_quantity=10.0,
            unit="L",
            unit_price=price / 10,
            total_price=price,
            is_selected=False,
            source="MANUAL",
            status="PENDING",
            created_at=datetime.now(timezone.utc),
        )
        db.add(q)
        db.flush()
        r = client.post(
            f"/api/v1/procurement/mrs/{mr['id']}/quotes/{q.id}/approve",
            json={}, headers=auth(owner_tok),
        )
        assert r.status_code == 200, r.text

    r = client.post(f"/api/v1/procurement/mrs/{mr['id']}/finalize-pos", headers=auth(tok))
    assert r.status_code == 200, r.text

    return mr, _steps(client, tok, mr["id"])


def _steps(client, tok, mr_id) -> dict:
    r = client.get(f"/api/v1/procurement/mrs/{mr_id}/pipeline", headers=auth(tok))
    assert r.status_code == 200, r.text
    return {s["step"]: s for s in r.json()["data"]["steps"]}


def _capture_invoice(client, tok, project_id, po, number="INV-1", amount=786.75):
    """Capture an invoice the way both the upload and the manual form do."""
    r = client.post(
        f"/api/v1/projects/{project_id}/invoices/",
        json={
            "invoice_number":    number,
            "supplier_id":       po["supplier_id"],
            "purchase_order_id": po["id"],
            "total_amount":      amount,
        },
        headers=auth(tok),
    )
    assert r.status_code == 201, r.text
    return r.json()["data"]


def _skip(client, tok, mr_id, po_id, reason=None):
    return client.post(
        f"/api/v1/procurement/mrs/{mr_id}/pos/{po_id}/skip-invoice",
        json={"reason": reason},
        headers=auth(tok),
    )


# ── What the screen is given to render ────────────────────────────────────────

class TestStepSixHasSomethingToRender:
    def test_step6_is_current_and_lists_the_po_awaiting_an_invoice(self, db, client, s6):
        """
        The reported defect, asserted at the API.

        `pos` must be populated and the PO must be flagged as awaiting an
        invoice. The screen filtered on `pos[*].invoice` and so drew nothing
        here; a test that only checked `steps[6]["status"] == "CURRENT"` passed
        throughout and could not see it.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        _mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        assert steps[5]["status"] == "COMPLETE"
        assert steps[6]["status"] == "CURRENT"
        assert len(steps[6]["pos"]) == 1
        po = steps[6]["pos"][0]
        assert po["invoice"] is None
        assert po["invoice_skipped"] is False
        assert steps[6]["awaiting_invoice_count"] == 1
        assert steps[6]["invoice_skipped_count"] == 0

    def test_po_carries_the_supplier_id_the_capture_form_needs(self, db, client, s6):
        """An invoice needs a supplier; the step only ever exposed the name."""
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        _mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        po = steps[6]["pos"][0]
        assert po["supplier_id"] == s6["supplier_a"]["id"]
        assert po["supplier_name"]


# ── Capturing the invoice (upload and manual share this path) ────────────────

class TestCapture:
    def test_capturing_settles_step6_and_makes_step7_live(self, db, client, s6):
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        _capture_invoice(client, tok, s6["project"]["id"], steps[6]["pos"][0])

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["status"] == "COMPLETE"
        assert steps[6]["pos"][0]["invoice"]["invoice_number"] == "INV-1"
        assert steps[7]["status"] == "CURRENT"

    def test_one_invoice_does_not_settle_a_two_supplier_request(self, db, client, s6):
        """
        The `any` bug, which predates the skip.

        Completion read `has_any_invoice`, so the first supplier's invoice
        marked the step COMPLETE while the second supplier's was still
        outstanding — and a COMPLETE step offers no capture form, so the
        second invoice had nowhere to go.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(
            db, client, tok, owner_tok, s6,
            suppliers=[s6["supplier_a"], s6["supplier_b"]],
        )
        assert len(steps[6]["pos"]) == 2, "fixture must produce one PO per supplier"

        _capture_invoice(client, tok, s6["project"]["id"], steps[6]["pos"][0], number="INV-A")

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["status"] == "CURRENT", "one of two suppliers is still outstanding"
        assert steps[6]["awaiting_invoice_count"] == 1
        assert steps[7]["status"] == "WAITING"

        _capture_invoice(client, tok, s6["project"]["id"], steps[6]["pos"][1], number="INV-B")
        steps = _steps(client, tok, mr["id"])
        assert steps[6]["status"] == "COMPLETE"
        assert steps[7]["status"] == "CURRENT"


# ── Skipping the invoice ─────────────────────────────────────────────────────

class TestSkip:
    def test_skip_settles_step6_and_unblocks_step7(self, db, client, s6):
        """
        The regression guard worth keeping.

        A skip that completed step 6 while step 7 still waited on
        `has_any_invoice` would move a request off step 6 and leave it with
        nowhere to go — the exact defect found on step 3 / step 4.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        r = _skip(client, tok, mr["id"], steps[6]["pos"][0]["id"], reason="On the monthly account")
        assert r.status_code == 200, r.text

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["status"] == "COMPLETE"
        assert steps[7]["status"] == "CURRENT", "a skipped invoice must not park the request"

    def test_skip_records_who_when_and_why_and_posts_nothing(self, db, client, s6):
        from app.models.invoice import Invoice
        from app.models.purchase_order import PurchaseOrder

        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po_id = steps[6]["pos"][0]["id"]

        r = _skip(client, tok, mr["id"], po_id, reason="Cash collection — till slip in the file")
        assert r.status_code == 200, r.text
        assert r.json()["data"]["reason"] == "Cash collection — till slip in the file"

        db.expire_all()
        po = db.get(PurchaseOrder, uuid.UUID(po_id))
        assert po.invoice_skipped_at is not None
        assert str(po.invoice_skipped_by) == s6["office"]["id"]
        assert po.invoice_skip_reason == "Cash collection — till slip in the file"

        # It is a decision about paperwork, not a transaction.
        assert db.query(Invoice).filter(Invoice.purchase_order_id == po.id).count() == 0

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["pos"][0]["invoice_skipped"] is True
        assert steps[6]["invoice_skipped_count"] == 1
        assert steps[6]["awaiting_invoice_count"] == 0

    def test_skip_without_a_reason_is_allowed_and_says_so(self, db, client, s6):
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        r = _skip(client, tok, mr["id"], steps[6]["pos"][0]["id"])
        assert r.status_code == 200, r.text
        assert r.json()["data"]["reason"] is None

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["pos"][0]["invoice_skip_reason"] is None
        assert steps[6]["status"] == "COMPLETE"

    def test_skipping_twice_keeps_the_first_decision(self, db, client, s6):
        """Idempotent, and it must not overwrite who decided or why."""
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po_id = steps[6]["pos"][0]["id"]

        first = _skip(client, tok, mr["id"], po_id, reason="First reason")
        assert first.status_code == 200, first.text

        second = _skip(client, tok, mr["id"], po_id, reason="Different reason")
        assert second.status_code == 200, second.text
        assert second.json()["data"]["reason"] == "First reason"
        assert second.json()["data"]["skipped_at"] == first.json()["data"]["skipped_at"]

    def test_skip_is_refused_once_an_invoice_exists(self, db, client, s6):
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po = steps[6]["pos"][0]

        _capture_invoice(client, tok, s6["project"]["id"], po, number="INV-REAL")

        r = _skip(client, tok, mr["id"], po["id"], reason="changed my mind")
        assert r.status_code == 422, r.text
        assert "INV-REAL" in r.json()["message"]

    def test_an_invoice_captured_after_a_skip_takes_precedence(self, db, client, s6):
        """
        Same rule as the supplier email: the later, more specific fact wins,
        and the screen must not show both answers at once.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po = steps[6]["pos"][0]

        assert _skip(client, tok, mr["id"], po["id"], reason="thought none was coming").status_code == 200
        _capture_invoice(client, tok, s6["project"]["id"], po, number="INV-LATE")

        steps = _steps(client, tok, mr["id"])
        shown = steps[6]["pos"][0]
        assert shown["invoice"]["invoice_number"] == "INV-LATE"
        assert shown["invoice_skipped"] is False
        assert shown["invoice_skip_reason"] is None
        assert steps[6]["invoice_skipped_count"] == 0
        assert steps[6]["status"] == "COMPLETE"

    def test_skipping_one_of_two_pos_leaves_the_other_outstanding(self, db, client, s6):
        """
        Why the flag is on the purchase order and not the request: skipping
        the merchant who invoices monthly must not silently settle the one
        whose invoice is still in the post.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(
            db, client, tok, owner_tok, s6,
            suppliers=[s6["supplier_a"], s6["supplier_b"]],
        )

        assert _skip(client, tok, mr["id"], steps[6]["pos"][0]["id"], reason="account").status_code == 200

        steps = _steps(client, tok, mr["id"])
        assert steps[6]["status"] == "CURRENT"
        assert steps[6]["invoice_skipped_count"] == 1
        assert steps[6]["awaiting_invoice_count"] == 1
        assert steps[7]["status"] == "WAITING"


# ── Who may do it, and to what ───────────────────────────────────────────────

class TestAccess:
    def test_site_manager_cannot_skip_an_invoice(self, db, client, s6):
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)

        site_tok = login(client, s6["site_mgr"]["email"], s6["site_mgr"]["password"])
        r = _skip(client, site_tok, mr["id"], steps[6]["pos"][0]["id"])
        assert r.status_code == 403, r.text

    def test_a_po_from_another_request_cannot_be_skipped_through_this_one(self, db, client, s6):
        """
        Without the second check, any material request the caller can reach
        would authorise skipping any purchase order in the database.
        """
        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr_one, steps_one = _mr_with_pos(db, client, tok, owner_tok, s6)
        mr_two, steps_two = _mr_with_pos(db, client, tok, owner_tok, s6)

        foreign_po = steps_two[6]["pos"][0]["id"]
        r = _skip(client, tok, mr_one["id"], foreign_po)
        assert r.status_code == 404, r.text

        from app.models.purchase_order import PurchaseOrder
        db.expire_all()
        assert db.get(PurchaseOrder, uuid.UUID(foreign_po)).invoice_skipped_at is None

    def test_a_company_scoped_office_account_is_refused(self, db, client, s6):
        """
        Proof that check_project_access actually runs on this route.

        An office role is company-wide by design within the companies it
        reaches (see check_project_access, step 2), so an office account
        scoped to ALL_COMPANIES reaches every project and is *not* the
        boundary to test — asserting otherwise would test a rule the system
        deliberately does not have. The boundary that exists is the company
        one from migration 0086, and it is what this asserts: an account
        narrowed to LISTED_COMPANIES with no grant covering this project is
        refused, and the purchase order is left untouched.
        """
        from app.models.purchase_order import PurchaseOrder
        from app.models.user import User

        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po_id = steps[6]["pos"][0]["id"]

        outsider = make_user(db, role="OFFICE_USER")
        db.query(User).filter(User.id == uuid.UUID(outsider["id"])).update(
            {"company_scope": "LISTED_COMPANIES"}
        )
        db.flush()
        out_tok = login(client, outsider["email"], outsider["password"])

        r = _skip(client, out_tok, mr["id"], po_id)
        assert r.status_code == 403, r.text

        db.expire_all()
        assert db.get(PurchaseOrder, uuid.UUID(po_id)).invoice_skipped_at is None


# ── The schema itself ────────────────────────────────────────────────────────

class TestSchemaGuard:
    def test_a_reason_without_a_timestamp_is_impossible(self, db, client, s6):
        """
        ck_po_invoice_skip_coherent (migration 0089).

        A skip is read off `invoice_skipped_at` alone, so a row carrying only a
        reason would be invisible to every reader while looking deliberate in
        the table. This check lives only in migration DDL, which is why
        conftest adds it — create_all() never emits it, and without that block
        this test would pass against a database production would refuse.
        """
        from app.models.purchase_order import PurchaseOrder

        tok = login(client, s6["office"]["email"], s6["office"]["password"])
        owner_tok = login(client, s6["owner"]["email"], s6["owner"]["password"])
        _mr, steps = _mr_with_pos(db, client, tok, owner_tok, s6)
        po_id = steps[6]["pos"][0]["id"]

        with pytest.raises(Exception) as exc:
            db.execute(
                text(
                    "UPDATE purchase_orders SET invoice_skip_reason = 'orphan' "
                    "WHERE id = :pid"
                ),
                {"pid": po_id},
            )
            db.flush()
        assert "ck_po_invoice_skip_coherent" in str(exc.value)
        db.rollback()

        # And the ordinary, coherent row is accepted.
        db.execute(
            text(
                "UPDATE purchase_orders "
                "   SET invoice_skipped_at = now(), invoice_skip_reason = 'fine' "
                " WHERE id = :pid"
            ),
            {"pid": po_id},
        )
        db.flush()
        db.expire_all()
        assert db.get(PurchaseOrder, uuid.UUID(po_id)).invoice_skip_reason == "fine"
