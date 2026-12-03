"""
Reconciling supplier invoices against delivery notes — migration 0083.

The gap these cover: before this, every match in the system was anchored on
a purchase order, so material bought outside the system had an invoice and a
delivery note that could both be captured and never be related to each
other. Documents also arrive in either order, so both directions are
exercised here rather than one with the other assumed to follow.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.invoice_delivery_link import (
    LINK_CONFIRMED, LINK_PROPOSED, LINK_REJECTED,
    InvoiceDeliveryAllocation, InvoiceDeliveryLink,
)
from app.services import invoice_delivery_link_service as svc
from tests.conftest import (
    auth, login, make_project, make_site, make_supplier, make_user,
    make_user_project_access,
)

API = "/api/v1/procurement/invoice-delivery"


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def ctx(db, client):
    owner = make_user(db, role="OWNER")
    site_user = make_user(db, role="SITE_STAFF")
    project = make_project(db, owner["id"])
    other_project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name="Killarney Readymix")
    other_supplier = make_supplier(db, name="Steelbar Supplies")
    make_user_project_access(db, site_user["id"], project["id"])
    db.commit()
    return {
        "owner": owner, "site_user": site_user, "project": project,
        "other_project": other_project, "site": site,
        "supplier": supplier, "other_supplier": other_supplier,
        "headers": {
            "owner": auth(login(client, owner["email"], owner["password"])),
            "site": auth(login(client, site_user["email"], site_user["password"])),
        },
    }


def make_invoice(db, ctx, *, number, total=10000.0, days_ago=0, notes=None,
                 supplier=None, project=None, po_id=None, subtotal=None):
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=number,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        purchase_order_id=po_id,
        invoice_date=(_now() - timedelta(days=days_ago)).date(),
        subtotal_amount=subtotal, total_amount=total,
        status=RecordStatus.DRAFT, captured_at=_now(), notes=notes,
        created_at=_now(), updated_at=_now(),
    )
    db.add(invoice); db.commit(); db.refresh(invoice)
    return invoice


def make_po(db, ctx, number):
    """A real purchase order: deliveries.purchase_order_id has a foreign key,
    so an invented UUID is rejected by the database rather than by the code
    under test."""
    from app.models.purchase_order import PurchaseOrder
    po = PurchaseOrder(
        id=uuid.uuid4(), po_number=f"{number}-{uuid.uuid4().hex[:6]}",
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        status=RecordStatus.APPROVED, po_date=_now(),
        subtotal_amount=0, vat_amount=0, total_amount=0,
        created_by=uuid.UUID(ctx["owner"]["id"]),
        created_at=_now(), updated_at=_now(),
    )
    db.add(po); db.commit(); db.refresh(po)
    return po


def make_delivery(db, ctx, *, reference, days_ago=0, comments=None, lines=(),
                  supplier=None, project=None, po_id=None):
    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{reference}",
        supplier_delivery_note_number=reference,
        purchase_order_id=po_id,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        delivery_date=_now() - timedelta(days=days_ago),
        delivery_status=RecordStatus.RECEIVED, comments=comments,
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery); db.flush()
    for description, quantity in lines:
        db.add(DeliveryItem(
            id=uuid.uuid4(), delivery_id=delivery.id, description=description,
            quantity_received=quantity, unit="m3", created_at=_now(),
        ))
    db.commit(); db.refresh(delivery)
    return delivery


def post(client, ctx, path, body=None, headers="owner"):
    return client.post(f"{API}{path}", json=body, headers=ctx["headers"][headers])


# ── Proposing, both directions ────────────────────────────────────────────────

def test_invoice_quoting_a_delivery_note_is_matched_to_it(client, db, ctx):
    """
    The reported case: Killarney invoice 40156 naming delivery note 40258.

    An explicit cross-reference is a fact read off the paper, not a
    resemblance, so it has to beat every other candidate outright.
    """
    invoice = make_invoice(db, ctx, number="40156", notes="Ref delivery note 40258")
    wanted = make_delivery(db, ctx, reference="40258", days_ago=2,
                           lines=[("32MPa concrete", 6)])
    decoy = make_delivery(db, ctx, reference="90001", days_ago=3,
                          lines=[("32MPa concrete", 6)])

    r = post(client, ctx, f"/invoices/{invoice.id}/propose")
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    assert rows, "a delivery note quoted by the invoice must be proposed"
    top = rows[0]
    assert top["delivery_id"] == str(wanted.id)
    assert top["method"] == "explicit_reference"
    assert top["confidence"] >= 0.6
    assert top["rationale"]["explicit_reference"] is True
    assert any("40258" in s["detail"] for s in top["rationale"]["signals"])
    # The decoy may still be offered on timing alone, but never ahead.
    assert all(row["confidence"] <= top["confidence"] for row in rows)
    assert str(decoy.id) != top["delivery_id"]


def test_delivery_note_uploaded_first_finds_the_invoice_that_arrives_later(client, db, ctx):
    """
    Documents arrive in any order. A delivery note photographed on site must
    be recordable immediately and reconciled when the invoice turns up, so
    the reverse direction is a real entry point and not a fallback.
    """
    delivery = make_delivery(db, ctx, reference="0084", days_ago=10,
                             lines=[("Y12 rebar", 200)])

    # Nothing to match yet — the invoice does not exist.
    first = post(client, ctx, f"/deliveries/{delivery.id}/propose")
    assert first.status_code == 200, first.text
    assert first.json()["data"] == []

    invoice = make_invoice(db, ctx, number="INV-771", notes="our DN 0084", days_ago=3)
    second = post(client, ctx, f"/deliveries/{delivery.id}/propose")
    rows = second.json()["data"]
    assert [row["invoice_id"] for row in rows] == [str(invoice.id)]
    assert rows[0]["method"] == "explicit_reference"


def test_a_different_supplier_is_never_proposed(client, db, ctx):
    """One supplier's invoice cannot be billing another supplier's delivery."""
    invoice = make_invoice(db, ctx, number="X-1", notes="delivery note 55555")
    make_delivery(db, ctx, reference="55555", supplier=ctx["other_supplier"])

    r = post(client, ctx, f"/invoices/{invoice.id}/propose")
    assert r.json()["data"] == []


def test_a_different_project_is_never_proposed(client, db, ctx):
    """
    Crossing projects would breach the isolation every other query enforces,
    and would put one project's cost on another's books.
    """
    invoice = make_invoice(db, ctx, number="X-2", notes="delivery note 66666")
    make_delivery(db, ctx, reference="66666", project=ctx["other_project"])

    assert post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"] == []


def test_near_identical_candidates_are_flagged_ambiguous_not_merged(client, db, ctx):
    """
    Brief: flag for review rather than silently merging. Two delivery notes
    the same age with the same material cannot be told apart, and guessing
    would attach the invoice to the wrong one silently.
    """
    invoice = make_invoice(db, ctx, number="AMB-1", days_ago=1)
    make_delivery(db, ctx, reference="A-1", days_ago=2, lines=[("Sand", 10)])
    make_delivery(db, ctx, reference="A-2", days_ago=2, lines=[("Sand", 10)])

    rows = post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"]
    assert len(rows) == 2
    assert all(row["rationale"]["ambiguous"] is True for row in rows)
    assert all(row["status"] == LINK_PROPOSED for row in rows)


def test_conflicting_purchase_orders_push_the_pair_down(client, db, ctx):
    """
    Two documents naming different purchase orders are evidence against the
    pair, not for it. Without the penalty, date proximity alone would propose
    a pair the paperwork contradicts.
    """
    po_a, po_b = make_po(db, ctx, "PO-A"), make_po(db, ctx, "PO-B")
    invoice = make_invoice(db, ctx, number="PO-CONFLICT", days_ago=1)
    delivery = make_delivery(db, ctx, reference="D-9", days_ago=1, lines=[("Stone", 5)])
    neutral = svc.score_pair(db, invoice, delivery).total

    invoice.purchase_order_id = po_a.id
    delivery.purchase_order_id = po_b.id
    db.commit()
    conflicted = svc.score_pair(db, invoice, delivery).total
    assert conflicted < neutral
    assert any(s.name == "shared_purchase_order" and s.weight == 0.0
               for s in svc.score_pair(db, invoice, delivery).signals)


def test_the_amount_signal_says_so_when_it_cannot_be_computed(client, db, ctx):
    """
    Delivery lines carry a quantity and no rate, so the value of a delivery
    is unknown unless its lines came from a priced purchase-order line. A
    confidence that silently skipped the money check would read as though the
    money had checked out.
    """
    invoice = make_invoice(db, ctx, number="NOPRICE", total=5000)
    delivery = make_delivery(db, ctx, reference="NP-1", lines=[("Cement", 40)])

    signals = {s.name: s for s in svc.score_pair(db, invoice, delivery).signals}
    assert "amount" in signals
    assert signals["amount"].weight == 0.0
    assert "no price" in signals["amount"].detail


# ── Re-running ────────────────────────────────────────────────────────────────

def test_proposing_twice_updates_rather_than_duplicating(client, db, ctx):
    """
    The matcher is re-runnable as new evidence arrives. A second row for the
    same pair would collide with the unique index and double every coverage
    sum that follows.
    """
    invoice = make_invoice(db, ctx, number="RERUN", notes="dn 4242")
    delivery = make_delivery(db, ctx, reference="4242", lines=[("Stone", 3)])

    post(client, ctx, f"/invoices/{invoice.id}/propose")
    post(client, ctx, f"/invoices/{invoice.id}/propose")
    assert db.query(InvoiceDeliveryLink).filter(
        InvoiceDeliveryLink.invoice_id == invoice.id,
        InvoiceDeliveryLink.delivery_id == delivery.id,
    ).count() == 1


def test_a_rejected_pair_is_never_proposed_again(client, db, ctx):
    """
    The rejection is kept precisely so the matcher does not raise the same
    wrong pair forever. This is why rejecting is not a delete.
    """
    invoice = make_invoice(db, ctx, number="REJ", notes="dn 7001")
    make_delivery(db, ctx, reference="7001", lines=[("Sand", 1)])

    link_id = post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"][0]["id"]
    r = post(client, ctx, f"/links/{link_id}/reject", {"reason": "Different site entirely"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == LINK_REJECTED

    assert post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"] == []
    # Rejecting twice is a conflict, not a silent no-op.
    assert post(client, ctx, f"/links/{link_id}/reject").status_code == 409


# ── Auto-confirmation ─────────────────────────────────────────────────────────

def test_auto_confirm_only_fires_on_an_explicit_reference(client, db, ctx):
    """
    A financial relationship is never confirmed on a fuzzy score. The
    documents must name each other, and the caller must ask.
    """
    quoted = make_invoice(db, ctx, number="AUTO-1", notes="see delivery note 3131")
    make_delivery(db, ctx, reference="3131", lines=[("Stone", 2)])
    rows = post(client, ctx, f"/invoices/{quoted.id}/propose",
                {"auto_confirm_explicit": True}).json()["data"]
    assert rows[0]["status"] == LINK_CONFIRMED

    # Same request, but the only evidence is timing.
    guessed = make_invoice(db, ctx, number="AUTO-2", days_ago=1)
    make_delivery(db, ctx, reference="3132", days_ago=1, lines=[("Stone", 2)])
    rows2 = post(client, ctx, f"/invoices/{guessed.id}/propose",
                 {"auto_confirm_explicit": True}).json()["data"]
    assert rows2, "a same-day delivery should still be offered"
    assert all(row["status"] == LINK_PROPOSED for row in rows2)


def test_auto_confirm_is_off_by_default(client, db, ctx):
    invoice = make_invoice(db, ctx, number="AUTO-3", notes="delivery note 3333")
    make_delivery(db, ctx, reference="3333", lines=[("Stone", 2)])
    rows = post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"]
    assert rows[0]["status"] == LINK_PROPOSED


# ── Many-to-many ──────────────────────────────────────────────────────────────

def test_one_invoice_covers_several_delivery_notes(client, db, ctx):
    """A consolidated monthly invoice. The shape a column could not hold."""
    invoice = make_invoice(db, ctx, number="CONSOL-1", total=30000)
    deliveries = [make_delivery(db, ctx, reference=f"M-{n}", days_ago=n,
                                lines=[("Concrete", 10)]) for n in (3, 5, 9)]
    for delivery in deliveries:
        r = post(client, ctx, "/links",
                 {"invoice_id": str(invoice.id), "delivery_id": str(delivery.id)})
        assert r.status_code == 201, r.text

    state = client.get(f"{API}/invoices/{invoice.id}",
                       headers=ctx["headers"]["owner"]).json()["data"]
    assert state["confirmed_links"] == 3


def test_one_delivery_note_is_split_across_several_invoices(client, db, ctx):
    """The other direction: a bulk drop billed on more than one invoice."""
    delivery = make_delivery(db, ctx, reference="BULK-1", lines=[("Stone", 100)])
    for number in ("SPLIT-A", "SPLIT-B"):
        invoice = make_invoice(db, ctx, number=number)
        assert post(client, ctx, "/links", {
            "invoice_id": str(invoice.id), "delivery_id": str(delivery.id)}).status_code == 201

    state = client.get(f"{API}/deliveries/{delivery.id}",
                       headers=ctx["headers"]["owner"]).json()["data"]
    assert state["confirmed_links"] == 2


# ── Manual links ──────────────────────────────────────────────────────────────

def test_a_manual_link_records_no_confidence(client, db, ctx):
    """
    There is no model behind a human decision. 1.0 would claim one and would
    outrank every piece of real evidence in the review queue.
    """
    invoice = make_invoice(db, ctx, number="MAN-1")
    delivery = make_delivery(db, ctx, reference="MAN-D", lines=[("Sand", 4)])
    row = post(client, ctx, "/links", {
        "invoice_id": str(invoice.id), "delivery_id": str(delivery.id)}).json()["data"]
    assert row["status"] == LINK_CONFIRMED
    assert row["confidence"] is None
    assert row["method"] == "manual"


def test_a_manual_link_across_suppliers_or_projects_is_refused(client, db, ctx):
    invoice = make_invoice(db, ctx, number="MAN-2")
    wrong_supplier = make_delivery(db, ctx, reference="WS", supplier=ctx["other_supplier"])
    r = post(client, ctx, "/links", {
        "invoice_id": str(invoice.id), "delivery_id": str(wrong_supplier.id)})
    assert r.status_code == 422
    assert "different suppliers" in r.json()["message"]

    wrong_project = make_delivery(db, ctx, reference="WP", project=ctx["other_project"])
    r2 = post(client, ctx, "/links", {
        "invoice_id": str(invoice.id), "delivery_id": str(wrong_project.id)})
    assert r2.status_code == 422
    assert "different projects" in r2.json()["message"]


def test_linking_the_same_pair_twice_is_a_conflict(client, db, ctx):
    invoice = make_invoice(db, ctx, number="DUP-1")
    delivery = make_delivery(db, ctx, reference="DUP-D", lines=[("Sand", 1)])
    body = {"invoice_id": str(invoice.id), "delivery_id": str(delivery.id)}
    assert post(client, ctx, "/links", body).status_code == 201
    assert post(client, ctx, "/links", body).status_code == 409


def test_a_rejected_pair_can_be_linked_by_hand_afterwards(client, db, ctx):
    """Rejecting a proposal must not lock the pair out of a later correction."""
    invoice = make_invoice(db, ctx, number="REV-1", notes="dn 8080")
    delivery = make_delivery(db, ctx, reference="8080", lines=[("Stone", 1)])
    link_id = post(client, ctx, f"/invoices/{invoice.id}/propose").json()["data"][0]["id"]
    post(client, ctx, f"/links/{link_id}/reject")

    r = post(client, ctx, "/links",
             {"invoice_id": str(invoice.id), "delivery_id": str(delivery.id)})
    assert r.status_code == 201, r.text
    assert r.json()["data"]["status"] == LINK_CONFIRMED


# ── Line allocation ───────────────────────────────────────────────────────────

def _confirmed_link(client, db, ctx, *, invoice, delivery):
    return post(client, ctx, "/links", {
        "invoice_id": str(invoice.id), "delivery_id": str(delivery.id)}).json()["data"]


def test_allocations_record_which_delivered_lines_an_invoice_covers(client, db, ctx):
    invoice = make_invoice(db, ctx, number="ALLOC-1", total=8000)
    delivery = make_delivery(db, ctx, reference="AL-1",
                             lines=[("Concrete 25MPa", 10), ("Pump hire", 1)])
    link = _confirmed_link(client, db, ctx, invoice=invoice, delivery=delivery)
    lines = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).all()
    concrete = next(l for l in lines if "Concrete" in l.description)

    r = client.put(f"{API}/links/{link['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(concrete.id), "allocated_quantity": 10,
         "allocated_amount": 8000}]}, headers=ctx["headers"]["owner"])
    assert r.status_code == 200, r.text

    state = client.get(f"{API}/deliveries/{delivery.id}",
                       headers=ctx["headers"]["owner"]).json()["data"]
    by_line = {l["description"]: l for l in state["lines"]}
    assert by_line["Concrete 25MPa"]["state"] == "FULLY_INVOICED"
    assert by_line["Pump hire"]["state"] == "NOT_INVOICED"
    assert state["state"] == "PARTIALLY_INVOICED"


def test_allocations_are_replaced_not_merged(client, db, ctx):
    """A line left out of the request is a line deliberately removed."""
    invoice = make_invoice(db, ctx, number="ALLOC-2")
    delivery = make_delivery(db, ctx, reference="AL-2", lines=[("A", 5), ("B", 5)])
    link = _confirmed_link(client, db, ctx, invoice=invoice, delivery=delivery)
    lines = {l.description: l for l in
             db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).all()}

    url = f"{API}/links/{link['id']}/allocations"
    client.put(url, json={"allocations": [
        {"delivery_item_id": str(lines["A"].id), "allocated_quantity": 5},
        {"delivery_item_id": str(lines["B"].id), "allocated_quantity": 5}]},
        headers=ctx["headers"]["owner"])
    assert db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == uuid.UUID(link["id"])).count() == 2

    client.put(url, json={"allocations": [
        {"delivery_item_id": str(lines["A"].id), "allocated_quantity": 5}]},
        headers=ctx["headers"]["owner"])
    remaining = db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == uuid.UUID(link["id"])).all()
    assert [a.delivery_item_id for a in remaining] == [lines["A"].id]

    # And an empty set clears them, which merging would make impossible.
    client.put(url, json={"allocations": []}, headers=ctx["headers"]["owner"])
    assert db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == uuid.UUID(link["id"])).count() == 0


def test_over_allocating_a_delivered_line_is_refused(client, db, ctx):
    """
    Two invoices each claiming the same delivered quantity is how one
    purchase reaches project cost twice. The refusal names both figures.
    """
    delivery = make_delivery(db, ctx, reference="OVER-1", lines=[("Stone", 10)])
    line = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).one()

    first = make_invoice(db, ctx, number="OVER-A")
    link_a = _confirmed_link(client, db, ctx, invoice=first, delivery=delivery)
    assert client.put(f"{API}/links/{link_a['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(line.id), "allocated_quantity": 8}]},
        headers=ctx["headers"]["owner"]).status_code == 200

    second = make_invoice(db, ctx, number="OVER-B")
    link_b = _confirmed_link(client, db, ctx, invoice=second, delivery=delivery)
    r = client.put(f"{API}/links/{link_b['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(line.id), "allocated_quantity": 5}]},
        headers=ctx["headers"]["owner"])
    assert r.status_code == 422, r.text
    message = r.json()["message"]
    assert "10" in message and "8" in message and "5" in message

    # The remaining 2 is accepted, so the refusal is about the excess only.
    assert client.put(f"{API}/links/{link_b['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(line.id), "allocated_quantity": 2}]},
        headers=ctx["headers"]["owner"]).status_code == 200


def test_allocating_a_line_from_another_delivery_is_refused(client, db, ctx):
    invoice = make_invoice(db, ctx, number="XLINE")
    mine = make_delivery(db, ctx, reference="XL-1", lines=[("A", 1)])
    theirs = make_delivery(db, ctx, reference="XL-2", lines=[("B", 1)])
    foreign = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == theirs.id).one()
    link = _confirmed_link(client, db, ctx, invoice=invoice, delivery=mine)

    r = client.put(f"{API}/links/{link['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(foreign.id), "allocated_quantity": 1}]},
        headers=ctx["headers"]["owner"])
    assert r.status_code == 422
    assert "not on this delivery note" in r.json()["message"]


def test_rejecting_a_link_clears_its_allocations(client, db, ctx):
    """They describe a relationship that no longer exists."""
    invoice = make_invoice(db, ctx, number="CLR-1")
    delivery = make_delivery(db, ctx, reference="CLR-D", lines=[("A", 3)])
    line = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).one()
    link = _confirmed_link(client, db, ctx, invoice=invoice, delivery=delivery)
    client.put(f"{API}/links/{link['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(line.id), "allocated_quantity": 3}]},
        headers=ctx["headers"]["owner"])

    post(client, ctx, f"/links/{link['id']}/reject", {"reason": "wrong delivery"})
    assert db.query(InvoiceDeliveryAllocation).filter(
        InvoiceDeliveryAllocation.link_id == uuid.UUID(link["id"])).count() == 0


# ── Derived state ─────────────────────────────────────────────────────────────

def test_delivery_and_invoice_states_are_reported_independently(client, db, ctx):
    """
    Brief: receiving an invoice does not confirm delivery, and receiving a
    delivery note does not confirm an invoice was issued. Neither says
    anything about payment.
    """
    lonely_invoice = make_invoice(db, ctx, number="LONE-I")
    lonely_delivery = make_delivery(db, ctx, reference="LONE-D", lines=[("A", 1)])

    inv_state = client.get(f"{API}/invoices/{lonely_invoice.id}",
                           headers=ctx["headers"]["owner"]).json()["data"]
    del_state = client.get(f"{API}/deliveries/{lonely_delivery.id}",
                           headers=ctx["headers"]["owner"]).json()["data"]
    assert inv_state["state"] == "AWAITING_DELIVERY_NOTE"
    assert del_state["state"] == "AWAITING_INVOICE"
    # Payment is a third question and this endpoint does not answer it.
    assert "paid" not in str(inv_state).lower()


def test_a_pending_proposal_reads_as_needing_reconciliation_not_as_matched(client, db, ctx):
    invoice = make_invoice(db, ctx, number="PEND-1", notes="dn 9090")
    make_delivery(db, ctx, reference="9090", lines=[("A", 1)])
    post(client, ctx, f"/invoices/{invoice.id}/propose")

    state = client.get(f"{API}/invoices/{invoice.id}",
                       headers=ctx["headers"]["owner"]).json()["data"]
    assert state["state"] == "RECONCILIATION_REQUIRED"
    assert state["confirmed_links"] == 0


def test_over_invoiced_lines_surface_as_a_discrepancy(client, db, ctx):
    """
    Reached by allocating against a link and the delivered quantity later
    being corrected downwards — the allocation guard cannot prevent that, so
    the state must report it rather than quietly reading as fully invoiced.
    """
    invoice = make_invoice(db, ctx, number="DISC-1")
    delivery = make_delivery(db, ctx, reference="DISC-D", lines=[("A", 10)])
    line = db.query(DeliveryItem).filter(DeliveryItem.delivery_id == delivery.id).one()
    link = _confirmed_link(client, db, ctx, invoice=invoice, delivery=delivery)
    client.put(f"{API}/links/{link['id']}/allocations", json={"allocations": [
        {"delivery_item_id": str(line.id), "allocated_quantity": 10}]},
        headers=ctx["headers"]["owner"])

    line.quantity_received = 4
    db.commit()

    state = client.get(f"{API}/deliveries/{delivery.id}",
                       headers=ctx["headers"]["owner"]).json()["data"]
    assert state["state"] == "DISCREPANCY_DETECTED"
    assert state["lines"][0]["state"] == "OVER_INVOICED"


# ── Listings ──────────────────────────────────────────────────────────────────

def test_unmatched_listings_ignore_pending_proposals(client, db, ctx):
    """An invoice sitting on a guess is still unmatched; it still needs a human."""
    project_id = ctx["project"]["id"]
    base = f"/api/v1/projects/{project_id}/procurement/invoice-delivery"
    invoice = make_invoice(db, ctx, number="UM-1", notes="dn 1212")
    delivery = make_delivery(db, ctx, reference="1212", lines=[("A", 1)])

    post(client, ctx, f"/invoices/{invoice.id}/propose")
    rows = client.get(f"{base}/unmatched-invoices",
                      headers=ctx["headers"]["owner"]).json()["data"]
    assert str(invoice.id) in [row["invoice_id"] for row in rows]
    assert next(r for r in rows if r["invoice_id"] == str(invoice.id))["proposed_links"] == 1

    link_id = client.get(f"{base}/suggested",
                         headers=ctx["headers"]["owner"]).json()["data"][0]["id"]
    post(client, ctx, f"/links/{link_id}/confirm")

    after = client.get(f"{base}/unmatched-invoices",
                       headers=ctx["headers"]["owner"]).json()["data"]
    assert str(invoice.id) not in [row["invoice_id"] for row in after]
    after_del = client.get(f"{base}/unmatched-deliveries",
                           headers=ctx["headers"]["owner"]).json()["data"]
    assert str(delivery.id) not in [row["delivery_id"] for row in after_del]


def test_the_review_queue_carries_both_documents_details(client, db, ctx):
    """A list of bare UUIDs is not a review queue."""
    invoice = make_invoice(db, ctx, number="Q-1", total=1234.56, notes="dn 5151")
    make_delivery(db, ctx, reference="5151", lines=[("A", 1)])
    post(client, ctx, f"/invoices/{invoice.id}/propose")

    row = client.get(
        f"/api/v1/projects/{ctx['project']['id']}/procurement/invoice-delivery/suggested",
        headers=ctx["headers"]["owner"]).json()["data"][0]
    assert row["invoice_number"] == "Q-1"
    assert row["invoice_total"] == 1234.56
    assert row["delivery_reference"] == "5151"
    assert row["supplier_name"] == "Killarney Readymix"


# ── Permissions ───────────────────────────────────────────────────────────────

def test_site_staff_can_read_but_cannot_decide(client, db, ctx):
    """Confirming a link moves money into a project's cost. Reading does not."""
    invoice = make_invoice(db, ctx, number="PERM-1", notes="dn 3434")
    delivery = make_delivery(db, ctx, reference="3434", lines=[("A", 1)])

    assert client.get(f"{API}/invoices/{invoice.id}",
                      headers=ctx["headers"]["site"]).status_code == 200
    assert post(client, ctx, f"/invoices/{invoice.id}/propose", headers="site").status_code == 403
    assert post(client, ctx, "/links", {
        "invoice_id": str(invoice.id), "delivery_id": str(delivery.id)},
        headers="site").status_code == 403


def test_unknown_ids_are_not_found(client, db, ctx):
    ghost = uuid.uuid4()
    assert post(client, ctx, f"/links/{ghost}/confirm").status_code == 404
    assert client.put(f"{API}/links/{ghost}/allocations", json={"allocations": []},
                      headers=ctx["headers"]["owner"]).status_code == 404


# ---- The cross-reference that was extracted and then thrown away -------------
#
# A pair is proposed at PROPOSE_THRESHOLD, which is 0.15, so a same-day pair
# clears it on timing alone and is proposed without any reference. What a
# reference changes is the outcome: it sets `explicit`, which is the only thing
# that lets a link be **auto-confirmed** instead of left as a weak suggestion.
# The matcher looks for it in `invoice.notes` and `delivery.comments`, and the
# importer was writing provenance text into both and nothing else -- so the
# reference was read off the document, stored on the import record, and then not
# carried to the one field that would have used it. The client's invoice and its
# delivery note sat at 0.2 as a proposal among others; they now reach 0.90 and
# confirm.
#
# The case this is for is in the client's own batch: a tax invoice whose
# delivery-note number appears inside a line description rather than in any
# header field.

def test_an_invoice_quoting_a_delivery_note_in_its_material_text_is_matched(db, ctx):
    """
    The end that matters: once the material text is on the invoice, the
    existing explicit-reference signal finds the delivery note by itself.
    """
    invoice = make_invoice(
        db, ctx, number="INV-XREF-1", total=429.84,
        notes=("Imported from scanned document 'inv.pdf' via AI Document Import. "
               "Material as printed on the document: "
               "Lintel SmBlock 140 x 70mm 1.200mm d/n 77041"),
    )
    delivery = make_delivery(db, ctx, reference="77041", days_ago=1,
                             lines=[("Lintel SmBlock 140 x 70mm", 6)])
    db.commit()

    score = svc.score_pair(db, invoice, delivery)
    assert score.explicit is True, score
    names = {s.name for s in score.signals}
    assert "explicit_reference" in names, names
    assert score.total >= 0.75, (
        f"score {score.total} is below the proposal threshold: {score}"
    )

    proposals = svc.propose_for_invoice(db, invoice.id)
    assert any(p.delivery_id == delivery.id for p in proposals), proposals


def test_the_importer_writes_the_material_text_where_the_matcher_reads_it(db, ctx):
    """
    The note the importer writes has to carry the descriptions, or the test
    above is testing a string nothing produces.
    """
    from app.services.ai_import_posting_service import _legacy_note

    class _Doc:
        file_name = "invoice.pdf"
        is_legacy = False
        authorised_by = None

    class _Line:
        def __init__(self, description):
            self.description = description

    class _Payload:
        model = None
        provider = "regex"
        extraction_mode = "regex"
        line_items = [_Line("Lintel SmBlock 140 x 70mm 1.200mm d/n 77041")]

        def value(self, key):
            return {"document_number": "INV-XREF-1"}.get(key)

    note = _legacy_note(_Doc(), _Payload())
    assert "Material as printed on the document" in note
    assert "d/n 77041" in note, note


def test_a_document_with_no_material_lines_still_gets_a_clean_note(db, ctx):
    from app.services.ai_import_posting_service import _legacy_note

    class _Doc:
        file_name = "invoice.pdf"
        is_legacy = False
        authorised_by = None

    class _Payload:
        model = None
        provider = "regex"
        extraction_mode = "regex"
        line_items = []

        def value(self, key):
            return None

    note = _legacy_note(_Doc(), _Payload())
    assert "Material as printed" not in note
    assert note.startswith("Imported from scanned document")


# ---- What an explicit reference must NOT be allowed to do --------------------
#
# An explicit reference is the only thing that auto-confirms a link, and the
# importer now puts the printed row text where the matcher can read it -- so a
# reference fires more often than it used to. That makes the guards around
# auto-confirmation worth testing directly rather than assuming.
#
# Cross-supplier and cross-project pairs cannot arise at all: the candidate
# query requires both to be equal, so those are not tested here as auto-confirm
# cases. What can arise is a delivery note that two invoices both cite, and a
# delivery already confirmed against one invoice when a second one turns up.

def test_two_invoices_citing_one_delivery_note_do_not_both_confirm(db, ctx):
    """
    A part-invoice and a re-issue both quote the same delivery note, and the
    importer now copies the printed row text into the note -- so both score as
    explicit. Confirming both would let one delivery settle two invoices.
    """
    first = make_invoice(
        db, ctx, number="INV-RIVAL-1", total=1000.00, days_ago=0,
        notes="Material as printed on the document: Cement 50kg d/n 60501",
    )
    second = make_invoice(
        db, ctx, number="INV-RIVAL-2", total=1000.00, days_ago=0,
        notes="Material as printed on the document: Cement 50kg d/n 60501",
    )
    delivery = make_delivery(db, ctx, reference="60501", days_ago=0,
                             lines=[("Cement 50kg", 10)])
    db.commit()

    links = svc.propose_for_delivery(db, delivery.id, auto_confirm_explicit=True)
    confirmed = [l for l in links if l.status == svc.LINK_CONFIRMED]
    assert len(links) >= 2, f"both rivals should be proposed: {links}"
    assert not confirmed, (
        "two invoices citing one delivery note were auto-confirmed: "
        f"{[(str(l.invoice_id), l.status) for l in links]}"
    )


def test_a_delivery_already_confirmed_elsewhere_does_not_auto_confirm_again(db, ctx):
    """
    One delivery can legitimately be billed by two invoices, so a second link
    must not be *refused* -- it must stay a proposal for a person to decide.
    Auto-confirming it would quietly let the same delivered materials settle
    twice.
    """
    first = make_invoice(
        db, ctx, number="INV-SEQ-1", total=1000.00, days_ago=0,
        notes="Material as printed on the document: Cement 50kg d/n 60502",
    )
    delivery = make_delivery(db, ctx, reference="60502", days_ago=0,
                             lines=[("Cement 50kg", 10)])
    db.commit()
    svc.propose_for_delivery(db, delivery.id, auto_confirm_explicit=True)
    db.commit()

    second = make_invoice(
        db, ctx, number="INV-SEQ-2", total=500.00, days_ago=0,
        notes="Material as printed on the document: Cement 50kg d/n 60502",
    )
    db.commit()
    links = svc.propose_for_delivery(db, delivery.id, auto_confirm_explicit=True)

    new_link = [l for l in links if l.invoice_id == second.id]
    assert new_link, f"the second invoice should still be proposed: {links}"
    assert new_link[0].status == svc.LINK_PROPOSED, (
        "a second invoice was auto-confirmed against a delivery that is already "
        f"confirmed elsewhere: {new_link[0].status}"
    )


def test_conflicting_purchase_orders_are_evidence_against(db, ctx):
    """Two documents naming different purchase orders argue against the pair."""
    po_a = make_po(db, ctx, "PO-CONF-A")
    po_b = make_po(db, ctx, "PO-CONF-B")
    invoice = make_invoice(db, ctx, number="INV-CONF-1", total=1000.00, days_ago=0)
    invoice.purchase_order_id = po_a.id
    delivery = make_delivery(db, ctx, reference="60503", days_ago=0,
                             lines=[("Cement 50kg", 10)], po_id=po_b.id)
    db.commit()

    score = svc.score_pair(db, invoice, delivery)
    names = {s.name for s in score.signals}
    assert "shared_purchase_order" in names, names
    assert score.penalty > 0, score


def test_a_pair_with_no_reference_is_still_discoverable(db, ctx):
    """
    Reference-free transactions must stay findable by a person.

    The proposal threshold is 0.15, not the 0.75 an earlier note on this file
    claimed, so a same-day pair clears it on timing alone and *is* raised --
    as a proposal, with its reasoning attached, for someone to accept or
    reject. What a reference adds is `explicit`, and that is the only thing
    that permits automatic confirmation.

    This is the half of the behaviour worth protecting deliberately: a matcher
    that only surfaced pairs it could prove would leave every reference-free
    delivery invisible, and reconciling those by hand is the job the screen
    exists for.
    """
    invoice = make_invoice(db, ctx, number="INV-NOREF-1", total=750.00,
                           days_ago=0, notes="No reference printed anywhere.")
    delivery = make_delivery(db, ctx, reference="70701", days_ago=0,
                             lines=[("Unrelated material", 4)])
    db.commit()

    score = svc.score_pair(db, invoice, delivery)
    assert not score.explicit, "this pair must not look explicit"
    assert score.total >= 0.15, (
        f"a same-day pair should clear the proposal threshold: {score}"
    )

    links = svc.propose_for_delivery(db, delivery.id, auto_confirm_explicit=True)
    mine = [l for l in links if l.invoice_id == invoice.id]
    assert mine, f"the pair should be raised for manual review: {links}"
    assert mine[0].status == svc.LINK_PROPOSED, (
        f"a pair with no reference must not be confirmed automatically: "
        f"{mine[0].status}"
    )
    assert mine[0].method == "scored"
    assert mine[0].rationale, "a proposal has to carry its reasoning"
