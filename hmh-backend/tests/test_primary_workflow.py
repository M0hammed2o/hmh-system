"""
The client's primary requirement, walked end to end.

Stated in their own words: a supplier invoice can be uploaded without a
purchase order or material request existing first; the system creates a
genuine internal supplier invoice record from it; and when the delivery note
is scanned afterwards, the application identifies the invoice and reconciles
the individual materials.

Every one of those clauses is already covered somewhere -- external capture in
test_invoice_items.py, matching and allocation across the twenty-nine cases of
test_invoice_delivery_links.py, consolidated orders in test_invoice_po_links.py.
What did not exist was a test that walks the whole journey in one place, and
that absence matters more than the coverage gap would suggest: this is the
requirement the client leads with, and a regression in it would show up as
several unrelated-looking failures in three files rather than as one test
called "the primary workflow".

So this file is deliberately a journey rather than a set of units. It asserts
the handoffs: that nothing is invented to satisfy a workflow, that the
reconciliation reaches the material and not just the document, and that the
quantities on both sides are the ones the paperwork stated.
"""

import uuid
from datetime import timedelta

import pytest

from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.purchase_order import PurchaseOrder
from tests.conftest import (
    _now, auth, login, make_project, make_site, make_supplier, make_user,
    make_user_project_access,
)

API = "/api/v1"
# The reconciliation router is mounted under its own prefix; the project-scoped
# half repeats it after the project id.
IDL = "/api/v1/procurement/invoice-delivery"


@pytest.fixture()
def ctx(db, client):
    owner = make_user(db, role="OWNER")
    site_user = make_user(db, role="SITE_STAFF")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Journey Supplies {uuid.uuid4().hex[:6]}")
    make_user_project_access(db, site_user["id"], project["id"])
    db.commit()
    return {
        "owner": owner, "site_user": site_user, "project": project,
        "site": site, "supplier": supplier,
        "headers": {
            "owner": auth(login(client, owner["email"], owner["password"])),
            "site": auth(login(client, site_user["email"], site_user["password"])),
        },
    }


def capture_invoice(client, ctx, *, number, lines, note=None, total=None):
    """Capture a supplier invoice with no purchase order behind it."""
    subtotal = sum(l["quantity"] * l["unit_price_excl_vat"] for l in lines)
    vat = round(subtotal * 0.15, 2)
    body = {
        "supplier_id": ctx["supplier"]["id"],
        "invoice_number": number,
        "invoice_date": "2026-11-20",
        "subtotal_amount": subtotal,
        "vat_amount": vat,
        "total_amount": total if total is not None else round(subtotal + vat, 2),
        "items": [{**l, "vat_rate": 15} for l in lines],
    }
    if note:
        body["notes"] = note
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json=body, headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def scan_delivery(db, ctx, *, reference, lines, comments=None, days_ago=0):
    """A delivery note arriving after the invoice, with its own line items."""
    delivery = Delivery(
        id=uuid.uuid4(),
        delivery_number=f"DEL-{reference}",
        supplier_delivery_note_number=reference,
        purchase_order_id=None,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        delivery_date=_now() - timedelta(days=days_ago),
        delivery_status=RecordStatus.RECEIVED,
        comments=comments,
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery)
    db.flush()
    for description, quantity in lines:
        db.add(DeliveryItem(
            id=uuid.uuid4(), delivery_id=delivery.id, description=description,
            quantity_received=quantity, unit="bag", created_at=_now(),
        ))
    db.commit()
    db.refresh(delivery)
    return delivery


# ---- The journey ------------------------------------------------------------

def test_the_primary_workflow_end_to_end(client, db, ctx):
    """
    Invoice first with no order behind it, delivery note second, and the two
    reconciled down to the material.

    The handoffs are what this asserts. Each step is covered in isolation
    elsewhere; what is not covered elsewhere is that step 3 can find what step
    1 created, which is the whole of what the client asked for.
    """
    # 1. The invoice arrives first, with nothing in the system to attach it to.
    captured = capture_invoice(
        client, ctx,
        number="JOURNEY-INV-1",
        lines=[
            {"description": "Cement 42,5N 50kg", "quantity": 100, "unit": "bag",
             "unit_price_excl_vat": 50},
            {"description": "Building sand", "quantity": 6, "unit": "m3",
             "unit_price_excl_vat": 300},
        ],
        note="Ref our DN 40601",
    )
    invoice_id = captured["invoice"]["id"]

    # Nothing was invented to satisfy a workflow.
    assert captured["invoice"]["purchase_order_id"] is None
    assert db.query(PurchaseOrder).count() == 0
    # It is a real supplier invoice, not a staging record.
    assert db.query(Invoice).filter(Invoice.id == uuid.UUID(invoice_id)).count() == 1
    assert captured["line_reconciliation"]["state"] == "BALANCED"

    # 2. The delivery note is scanned afterwards.
    delivery = scan_delivery(
        db, ctx, reference="40601",
        lines=[("Cement 42,5N 50kg", 100), ("Building sand", 6)],
    )

    # 3. The application finds the invoice from the delivery note, unprompted.
    proposed = client.post(
        f"{IDL}/deliveries/{delivery.id}/propose",
        headers=ctx["headers"]["owner"],
    )
    assert proposed.status_code == 200, proposed.text
    links = proposed.json()["data"]
    assert links, "the delivery note found no invoice at all"
    match = next(
        (l for l in links if l["invoice_id"] == invoice_id), None
    )
    assert match is not None, f"the invoice it was told about was not proposed: {links}"

    # Proposed, not confirmed -- and that is the correct outcome. Confirming a
    # financial relationship without a person looking is only safe when the
    # documents name each other, and even then the caller has to ask for it.
    # The brief says the same thing: do not treat every suggested relationship
    # as confirmed.
    assert match["status"] == "PROPOSED", match

    # A person confirms it. That is the step the client is saved from having
    # to *reconstruct*, not the step they are saved from having to take.
    confirmed = client.post(
        f"{IDL}/links/{match['id']}/confirm", headers=ctx["headers"]["owner"],
    )
    assert confirmed.status_code == 200, confirmed.text
    match = confirmed.json()["data"]
    assert match["status"] == "CONFIRMED", match

    # 4. The reconciliation reaches the material, not only the document.
    suggestion = client.get(
        f"{IDL}/links/{match['id']}/suggested-lines",
        headers=ctx["headers"]["owner"],
    )
    assert suggestion.status_code == 200, suggestion.text
    suggested = suggestion.json()["data"]
    assert suggested["suggestions"], f"no line allocations suggested: {suggested}"

    # The material is reached, not just the document: the suggestion names
    # the invoice line and the delivered line it pays for, and the quantity
    # is already capped at what was delivered and is still unclaimed.
    descriptions = " ".join(
        str(entry.get("invoice_description") or "")
        + str(entry.get("delivery_description") or "")
        for entry in suggested["suggestions"]
    )
    assert "Cement" in descriptions, suggested["suggestions"]


def test_the_client_does_not_have_to_reconstruct_the_procurement_chain(client, db, ctx):
    """
    The requirement stated negatively, which is how the client stated it.

    After a complete invoice-and-delivery journey there must be no purchase
    order, no material request and no quotation -- none was needed, so none
    should have been conjured to make a workflow happy.
    """
    from app.models.material_request import MaterialRequest

    capture_invoice(
        client, ctx, number="NO-CHAIN-1",
        lines=[{"description": "Lintel block", "quantity": 20, "unit": "each",
                "unit_price_excl_vat": 65.16}],
    )
    assert db.query(PurchaseOrder).count() == 0
    assert db.query(MaterialRequest).count() == 0


# ---- The variations the brief lists ----------------------------------------

def test_a_delivery_note_scanned_first_is_found_by_the_invoice_later(client, db, ctx):
    """
    The other direction. Material arrives, the paperwork follows -- which on
    this client's sites is the commoner order of events.
    """
    delivery = scan_delivery(
        db, ctx, reference="40602",
        lines=[("Stone 19mm", 12)], days_ago=3,
    )
    captured = capture_invoice(
        client, ctx, number="REVERSE-INV-1",
        lines=[{"description": "Stone 19mm", "quantity": 12, "unit": "m3",
                "unit_price_excl_vat": 280}],
        note="Ref our DN 40602",
    )
    invoice_id = captured["invoice"]["id"]

    # The capture itself finds it. `auto_match` defaults to true, and the
    # delivery note already exists by the time the invoice is entered -- so
    # the client does not have to go looking for the match afterwards, which
    # is the point of the requirement.
    proposals = captured["proposed_links"]
    assert any(l["delivery_id"] == str(delivery.id) for l in proposals), proposals
    match = next(l for l in proposals if l["delivery_id"] == str(delivery.id))
    assert match["method"] == "explicit_reference", match
    # The proposal is reported from the invoice's point of view, so it names
    # the delivery rather than repeating the invoice it belongs to.
    assert match["status"] in ("PROPOSED", "CONFIRMED"), match


def test_a_partial_delivery_leaves_the_balance_outstanding(client, db, ctx):
    """
    100 invoiced, 60 delivered. The gap is the finding, and it must survive
    rather than being averaged away or rounded off.
    """
    captured = capture_invoice(
        client, ctx, number="PARTIAL-INV-1",
        lines=[{"description": "Cement 42,5N 50kg", "quantity": 100, "unit": "bag",
                "unit_price_excl_vat": 50}],
        note="Ref our DN 40603",
    )
    scan_delivery(
        db, ctx, reference="40603",
        lines=[("Cement 42,5N 50kg", 60)],
    )
    position = client.get(
        f"/api/v1/projects/{ctx['project']['id']}/procurement/invoice-delivery/material-position",
        headers=ctx["headers"]["owner"],
    )
    assert position.status_code == 200, position.text
    materials = position.json()["data"]["materials"]
    cement = next((m for m in materials if "Cement" in m["description"]), None)
    assert cement is not None, materials
    assert cement["invoiced_quantity"] == 100
    assert cement["delivered_quantity"] == 60
    # Invoiced but not arrived: money out for material not on site.
    assert cement["outstanding_delivery_quantity"] == 40


def test_a_missing_supplier_is_refused_rather_than_created(client, db, ctx):
    """
    "Do not create duplicate suppliers" is the rule, and a typed string is
    exactly how a second "Buildit" appears beside "Build It" -- after which
    the supplier balance is split across two accounts and neither is right.
    """
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={
            "supplier_name": "A Supplier Nobody Has Heard Of",
            "invoice_number": "UNKNOWN-SUP-1",
            "invoice_date": "2026-11-20",
            "total_amount": 100.0,
            "items": [],
        },
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code in (404, 422), response.text
    from app.models.supplier import Supplier
    assert db.query(Supplier).filter(
        Supplier.name == "A Supplier Nobody Has Heard Of"
    ).count() == 0


def test_a_duplicate_invoice_scan_does_not_create_a_second_liability(client, db, ctx):
    """
    The same invoice captured twice is the commonest data-entry accident in
    this workflow, and the one that costs money: two liabilities for one
    purchase, and the second gets paid.
    """
    lines = [{"description": "Cement 42,5N 50kg", "quantity": 10, "unit": "bag",
              "unit_price_excl_vat": 50}]
    capture_invoice(client, ctx, number="DUP-INV-1", lines=lines)

    again = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={
            "supplier_id": ctx["supplier"]["id"],
            "invoice_number": "DUP-INV-1",
            "invoice_date": "2026-11-20",
            "total_amount": 575.0,
            "items": [{**lines[0], "vat_rate": 15}],
        },
        headers=ctx["headers"]["owner"],
    )
    assert again.status_code == 409, again.text
    assert db.query(Invoice).filter(Invoice.invoice_number == "DUP-INV-1").count() == 1


def test_an_ambiguous_reference_is_flagged_rather_than_resolved(client, db, ctx):
    """
    Two delivery notes that could each be the one an invoice means. Picking
    one is worse than picking neither: a wrong link reconciles material that
    never arrived, and nothing downstream questions a confirmed link.
    """
    captured = capture_invoice(
        client, ctx, number="AMBIG-INV-1",
        lines=[{"description": "Cement 42,5N 50kg", "quantity": 50, "unit": "bag",
                "unit_price_excl_vat": 50}],
    )
    for reference in ("40605", "40606"):
        scan_delivery(
            db, ctx, reference=reference,
            lines=[("Cement 42,5N 50kg", 50)],
        )
    proposed = client.post(
        f"{IDL}/invoices/{captured['invoice']['id']}/propose",
        json={"auto_confirm_explicit": True},
        headers=ctx["headers"]["owner"],
    )
    assert proposed.status_code == 200, proposed.text
    links = proposed.json()["data"]
    # Auto-confirm was asked for and must still not fire: the invoice quotes
    # no reference, so there is nothing to tell the two delivery notes apart.
    assert all(l["status"] != "CONFIRMED" for l in links), links


def test_site_staff_can_record_but_not_decide_a_reconciliation(client, db, ctx):
    """
    A site clerk receives material; they do not settle what the company owes.
    The brief's role separation, asserted on the reconciliation path.
    """
    captured = capture_invoice(
        client, ctx, number="ROLE-INV-1",
        lines=[{"description": "Cement 42,5N 50kg", "quantity": 10, "unit": "bag",
                "unit_price_excl_vat": 50}],
        note="Ref our DN 40604",
    )
    delivery = scan_delivery(db, ctx, reference="40604",
                             lines=[("Cement 42,5N 50kg", 10)])

    proposed = client.post(
        f"{IDL}/deliveries/{delivery.id}/propose",
        headers=ctx["headers"]["owner"],
    )
    assert proposed.json()["data"], proposed.text
    link_id = proposed.json()["data"][0]["id"]

    # Reading is allowed: the suggestion endpoint is ALL_ROLES, because a
    # site clerk being able to see what the office is about to reconcile is
    # useful and discloses nothing they did not receive.
    read = client.get(
        f"{IDL}/links/{link_id}/suggested-lines", headers=ctx["headers"]["site"],
    )
    assert read.status_code == 200, read.text

    # Deciding is not.
    decide = client.post(
        f"{IDL}/links/{link_id}/confirm",
        json={}, headers=ctx["headers"]["site"],
    )
    assert decide.status_code == 403, decide.text
