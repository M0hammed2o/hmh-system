"""
Consolidated invoicing — many purchase orders to one invoice, and back (0087).

Before this, `invoices.purchase_order_id` held exactly one order. A supplier's
month-end invoice covering five orders could be attached to the first and the
other four stayed open as committed-but-never-invoiced forever.

The three things these tests are really defending:

1. **Backward compatibility.** Every existing single-PO invoice must keep
   working, unchanged, with no manual reconstruction — including the readers
   that still go through the old column.
2. **Nothing is allocated twice.** A committed quantity is finite. Two invoices
   must not both claim it, and nor must two rows of one request.
3. **The header is never recomputed.** Allocations apportion a total; they do
   not change it.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.invoice_purchase_order_link import (
    LINK_CONFIRMED,
    LINK_PROPOSED,
    LINK_REJECTED,
    InvoicePOAllocation,
    InvoicePurchaseOrderLink,
)
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.services import invoice_po_link_service as svc
from tests.conftest import (
    auth,
    login,
    make_project,
    make_site,
    make_supplier,
    make_user,
    make_user_project_access,
)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def ctx(db, client):
    owner = make_user(db, role="OWNER")
    site_user = make_user(db, role="SITE_STAFF")
    project = make_project(db, owner["id"])
    other_project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name="Riverside Builders Supply")
    other_supplier = make_supplier(db, name="Coastal Aggregates")
    make_user_project_access(db, site_user["id"], project["id"])
    db.commit()
    return {
        "owner": owner,
        "site_user": site_user,
        "project": project,
        "other_project": other_project,
        "site": site,
        "supplier": supplier,
        "other_supplier": other_supplier,
        "headers": {
            "owner": auth(login(client, owner["email"], owner["password"])),
            "site": auth(login(client, site_user["email"], site_user["password"])),
        },
    }


def make_po(db, ctx, number, *, total=0.0, supplier=None, project=None):
    po = PurchaseOrder(
        id=uuid.uuid4(),
        po_number=f"{number}-{uuid.uuid4().hex[:6]}",
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        status=RecordStatus.APPROVED,
        po_date=_now(),
        subtotal_amount=0,
        vat_amount=0,
        total_amount=total,
        created_by=uuid.UUID(ctx["owner"]["id"]),
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(po)
    db.commit()
    db.refresh(po)
    return po


def add_po_line(db, po, *, description, quantity, rate, unit="each"):
    line = PurchaseOrderItem(
        id=uuid.uuid4(),
        purchase_order_id=po.id,
        description=description,
        quantity_ordered=quantity,
        unit=unit,
        rate=rate,
        line_total=round(quantity * rate, 2),
        created_at=_now(),
    )
    db.add(line)
    db.commit()
    db.refresh(line)
    return line


def make_invoice(db, ctx, *, number, total=10000.0, po_id=None, notes=None,
                 supplier=None, project=None):
    invoice = Invoice(
        id=uuid.uuid4(),
        invoice_number=number,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        purchase_order_id=po_id,
        invoice_date=_now().date(),
        total_amount=total,
        status=RecordStatus.DRAFT,
        captured_at=_now(),
        notes=notes,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


def confirmed_link(db, invoice, po, actor):
    link = svc.link_invoice_to_purchase_order(
        db,
        invoice_id=invoice.id,
        purchase_order_id=po.id,
        actor_id=uuid.UUID(actor["id"]),
        status=LINK_CONFIRMED,
    )
    db.commit()
    return link


# ── Backward compatibility ───────────────────────────────────────────────────

def test_an_existing_single_po_invoice_still_reads_through_the_old_column(db, ctx):
    """
    The compatibility guarantee. Existing readers — the proof pack, po_service,
    the analytics queries — all go through `invoices.purchase_order_id`.
    """
    po = make_po(db, ctx, "PO-900", total=5000)
    invoice = make_invoice(db, ctx, number="INV-900", total=5000, po_id=po.id)
    assert invoice.purchase_order_id == po.id

    confirmed_link(db, invoice, po, ctx["owner"])
    db.refresh(invoice)
    assert invoice.purchase_order_id == po.id, "the old column must survive linking"


def test_linking_a_second_order_does_not_clear_the_legacy_column(db, ctx):
    """
    Clearing the column when a second order arrives would be the tidier model
    and would break every existing reader for exactly the consolidated invoices
    this feature exists to support. It keeps pointing at the first.
    """
    first = make_po(db, ctx, "PO-901", total=3000)
    second = make_po(db, ctx, "PO-902", total=2000)
    invoice = make_invoice(db, ctx, number="INV-901", total=5000)

    confirmed_link(db, invoice, first, ctx["owner"])
    db.refresh(invoice)
    assert invoice.purchase_order_id == first.id

    confirmed_link(db, invoice, second, ctx["owner"])
    db.refresh(invoice)
    assert invoice.purchase_order_id == first.id, "must not become null or move"

    links = svc.links_for_invoice(db, invoice.id)
    assert {link.purchase_order_id for link in links} == {first.id, second.id}


# ── Many to many, both directions ────────────────────────────────────────────

def test_one_invoice_covers_several_purchase_orders(db, ctx):
    """The consolidated month-end invoice: one document, four orders."""
    orders = [make_po(db, ctx, f"PO-91{i}", total=1000 * (i + 1)) for i in range(4)]
    invoice = make_invoice(db, ctx, number="INV-CONSOLIDATED", total=10000)
    for po in orders:
        confirmed_link(db, invoice, po, ctx["owner"])

    result = svc.invoice_po_reconciliation(db, invoice.id)
    assert len(result["purchase_orders"]) == 4
    # 1000 + 2000 + 3000 + 4000
    assert result["committed_total_across_orders"] == 10000.0
    assert result["header_total"] == 10000.0
    assert result["variance_against_commitment"] == 0.0


def test_one_purchase_order_is_invoiced_in_instalments(db, ctx):
    """The other direction: a large order billed as material is released."""
    po = make_po(db, ctx, "PO-920", total=9000)
    line = add_po_line(db, po, description="Roof battens", quantity=300, rate=30)

    for index, quantity in enumerate((100, 100, 100), start=1):
        invoice = make_invoice(db, ctx, number=f"INV-92{index}", total=3000)
        link = confirmed_link(db, invoice, po, ctx["owner"])
        svc.set_po_allocations(
            db, link.id,
            [{"po_item_id": line.id, "quantity": quantity, "amount": 3000}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
        db.commit()

    position = svc.purchase_order_position(db, po.id)
    assert position["invoice_count"] == 3
    assert position["lines"][0]["invoiced_quantity"] == 300.0
    assert position["lines"][0]["outstanding_quantity"] == 0.0
    assert position["lines"][0]["state"] == "FULLY_INVOICED"


def test_partial_invoicing_reports_what_is_still_committed(db, ctx):
    po = make_po(db, ctx, "PO-930", total=9000)
    line = add_po_line(db, po, description="Cement", quantity=300, rate=30)
    invoice = make_invoice(db, ctx, number="INV-930", total=3000)
    link = confirmed_link(db, invoice, po, ctx["owner"])
    svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 100, "amount": 3000}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    position = svc.purchase_order_position(db, po.id)
    assert position["lines"][0]["state"] == "PARTIALLY_INVOICED"
    assert position["lines"][0]["outstanding_quantity"] == 200.0
    assert position["outstanding_commitment"] == 6000.0


def test_an_order_with_nothing_invoiced_is_wholly_outstanding(db, ctx):
    po = make_po(db, ctx, "PO-931", total=4000)
    add_po_line(db, po, description="Sand", quantity=20, rate=200)
    position = svc.purchase_order_position(db, po.id)
    assert position["lines"][0]["state"] == "NOT_INVOICED"
    assert position["outstanding_commitment"] == 4000.0
    assert position["invoice_count"] == 0


# ── Nothing is allocated twice ───────────────────────────────────────────────

def test_a_second_invoice_cannot_claim_quantity_already_invoiced(db, ctx):
    """
    The core double-claim. Without the check, a line committing 50 could be
    satisfied by three invoices of 50 each.
    """
    po = make_po(db, ctx, "PO-940", total=1500)
    line = add_po_line(db, po, description="Lintel blocks", quantity=50, rate=30)

    first = make_invoice(db, ctx, number="INV-940", total=1500)
    link_one = confirmed_link(db, first, po, ctx["owner"])
    svc.set_po_allocations(
        db, link_one.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    second = make_invoice(db, ctx, number="INV-941", total=1500)
    link_two = confirmed_link(db, second, po, ctx["owner"])
    from app.core.exceptions import ValidationError

    with pytest.raises(ValidationError) as exc:
        svc.set_po_allocations(
            db, link_two.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "more than was ever ordered" in str(exc.value)


def test_two_rows_in_one_request_are_totalled_before_the_check(db, ctx):
    """
    Two rows of 30 against a commitment of 50 each pass a per-row check, because
    that compares against what is *already* committed. The request's own rows
    have to be summed first.
    """
    po = make_po(db, ctx, "PO-941", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-942", total=1800)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    from app.core.exceptions import ValidationError

    with pytest.raises(ValidationError) as exc:
        svc.set_po_allocations(
            db, link.id,
            [
                {"po_item_id": line.id, "quantity": 30, "amount": 900, "invoice_item_id": None},
                {"po_item_id": line.id, "quantity": 30, "amount": 900, "notes": "second half"},
            ],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "across its rows" in str(exc.value)


def test_replacing_allocations_on_the_same_link_does_not_fight_itself(db, ctx):
    """
    Re-saving a link's own allocations must not see them as competition. The
    exclusion of the current link is what makes an edit possible at all.
    """
    po = make_po(db, ctx, "PO-942", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-943", total=1500)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    actor = uuid.UUID(ctx["owner"]["id"])
    svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}], actor_id=actor
    )
    db.commit()
    # Same quantity again — an edit, not a second claim.
    result = svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}], actor_id=actor
    )
    db.commit()
    assert result["allocations"] == 1


def test_a_proposed_link_does_not_block_the_real_invoice(db, ctx):
    """
    Only CONFIRMED links consume commitment. Counting a proposal would let a bad
    guess from the matcher block the invoice that is actually right.
    """
    po = make_po(db, ctx, "PO-943", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)

    guess = make_invoice(db, ctx, number="INV-GUESS", total=1500)
    proposed = svc.link_invoice_to_purchase_order(
        db, invoice_id=guess.id, purchase_order_id=po.id,
        actor_id=uuid.UUID(ctx["owner"]["id"]), status=LINK_PROPOSED,
    )
    db.commit()
    svc.set_po_allocations(
        db, proposed.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    real = make_invoice(db, ctx, number="INV-REAL", total=1500)
    link = confirmed_link(db, real, po, ctx["owner"])
    result = svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    assert result["allocations"] == 1


def test_rejecting_a_link_releases_its_allocations(db, ctx):
    """
    An allocation under a rejected link is invisible on every screen while still
    blocking the quantity — the worst kind of bug, because nothing shows why the
    commitment will not clear.
    """
    po = make_po(db, ctx, "PO-944", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-944", total=1500)
    link = confirmed_link(db, invoice, po, ctx["owner"])
    svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 1500}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    svc.set_link_status(db, link.id, LINK_REJECTED, actor_id=uuid.UUID(ctx["owner"]["id"]))
    db.commit()

    remaining = (
        db.query(InvoicePOAllocation).filter(InvoicePOAllocation.link_id == link.id).count()
    )
    assert remaining == 0
    assert svc.purchase_order_position(db, po.id)["lines"][0]["outstanding_quantity"] == 50.0


# ── Value over-commitment is reported, not refused ───────────────────────────

def test_invoicing_above_the_committed_value_warns_rather_than_refusing(db, ctx):
    """
    Suppliers legitimately invoice above a purchase order — a price escalation,
    a part-load surcharge. Refusing would block a real invoice; saying nothing
    would let a 40% overcharge through. It is surfaced.
    """
    po = make_po(db, ctx, "PO-950", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-950", total=2000)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    result = svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 2000}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    assert result["allocations"] == 1, "it must still be saved"
    assert result["warnings"], "and the overcharge must be reported"
    assert "above" in result["warnings"][0]


def test_a_five_cent_rounding_difference_does_not_warn(db, ctx):
    """
    One supplier's invoice and the matching purchase order in the client's own
    batch differ by exactly five cents, purely from rounding direction. Warning
    on that trains people to ignore warnings.
    """
    po = make_po(db, ctx, "PO-951", total=3699.55)
    line = add_po_line(db, po, description="Cement", quantity=50, rate=73.99)
    invoice = make_invoice(db, ctx, number="INV-951", total=3699.50)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    result = svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 50, "amount": 3699.50}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    assert result["warnings"] == []


# ── Refusals ─────────────────────────────────────────────────────────────────

def test_an_order_from_another_project_cannot_be_linked(db, ctx):
    from app.core.exceptions import ValidationError

    other = make_po(db, ctx, "PO-960", total=1000, project=ctx["other_project"])
    invoice = make_invoice(db, ctx, number="INV-960", total=1000)
    with pytest.raises(ValidationError) as exc:
        svc.link_invoice_to_purchase_order(
            db, invoice_id=invoice.id, purchase_order_id=other.id,
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "different project" in str(exc.value)


def test_an_order_from_another_supplier_cannot_be_linked(db, ctx):
    """An invoice cannot settle another supplier's commitment."""
    from app.core.exceptions import ValidationError

    other = make_po(db, ctx, "PO-961", total=1000, supplier=ctx["other_supplier"])
    invoice = make_invoice(db, ctx, number="INV-961", total=1000)
    with pytest.raises(ValidationError) as exc:
        svc.link_invoice_to_purchase_order(
            db, invoice_id=invoice.id, purchase_order_id=other.id,
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "different supplier" in str(exc.value)


def test_a_po_line_from_another_order_cannot_be_allocated(db, ctx):
    """
    Otherwise one order's commitment could be discharged through an invoice
    linked to a different one.
    """
    from app.core.exceptions import ValidationError

    po = make_po(db, ctx, "PO-962", total=1000)
    elsewhere = make_po(db, ctx, "PO-963", total=1000)
    foreign_line = add_po_line(db, elsewhere, description="Other", quantity=10, rate=100)

    invoice = make_invoice(db, ctx, number="INV-962", total=1000)
    link = confirmed_link(db, invoice, po, ctx["owner"])
    with pytest.raises(ValidationError) as exc:
        svc.set_po_allocations(
            db, link.id, [{"po_item_id": foreign_line.id, "quantity": 5, "amount": 500}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "not on this purchase order" in str(exc.value)


def test_an_allocation_with_neither_quantity_nor_amount_is_refused(db, ctx):
    from app.core.exceptions import ValidationError

    po = make_po(db, ctx, "PO-964", total=1000)
    line = add_po_line(db, po, description="Blocks", quantity=10, rate=100)
    invoice = make_invoice(db, ctx, number="INV-964", total=1000)
    link = confirmed_link(db, invoice, po, ctx["owner"])
    with pytest.raises(ValidationError):
        svc.set_po_allocations(
            db, link.id, [{"po_item_id": line.id}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )


def test_a_non_material_invoice_line_cannot_discharge_a_committed_quantity(db, ctx):
    """A transport charge does not consume a committed quantity of cement."""
    from app.core.exceptions import ValidationError
    from app.models.invoice_item import LINE_TRANSPORT, InvoiceItem

    po = make_po(db, ctx, "PO-965", total=1000)
    line = add_po_line(db, po, description="Cement", quantity=10, rate=100)
    invoice = make_invoice(db, ctx, number="INV-965", total=1000)
    transport = InvoiceItem(
        invoice_id=invoice.id, line_number=1, description="Transport ZONE 2",
        line_type=LINE_TRANSPORT, line_total_excl_vat=450,
    )
    db.add(transport)
    db.commit()

    link = confirmed_link(db, invoice, po, ctx["owner"])
    with pytest.raises(ValidationError) as exc:
        svc.set_po_allocations(
            db, link.id,
            [{"po_item_id": line.id, "invoice_item_id": transport.id, "quantity": 5}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "not material" in str(exc.value)


def test_the_database_refuses_a_duplicate_header_level_allocation(db, ctx):
    """
    NULLS NOT DISTINCT. Two header-level allocations against the same committed
    line differ only in both being NULL, and a plain UNIQUE would accept both.
    """
    from sqlalchemy.exc import IntegrityError

    po = make_po(db, ctx, "PO-966", total=1000)
    line = add_po_line(db, po, description="Blocks", quantity=10, rate=100)
    invoice = make_invoice(db, ctx, number="INV-966", total=1000)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    db.add(InvoicePOAllocation(link_id=link.id, po_item_id=line.id, quantity=1))
    db.commit()
    db.add(InvoicePOAllocation(link_id=link.id, po_item_id=line.id, quantity=1))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ── The header is never recomputed ───────────────────────────────────────────

def test_allocating_does_not_change_the_invoice_total(db, ctx):
    po = make_po(db, ctx, "PO-970", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-970", total=1500)
    before = float(invoice.total_amount)

    link = confirmed_link(db, invoice, po, ctx["owner"])
    svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 20, "amount": 600}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    db.refresh(invoice)
    assert float(invoice.total_amount) == before


def test_unallocated_value_is_reported_rather_than_forced_to_zero(db, ctx):
    """
    An invoice part-allocated against orders leaves a remainder. Reporting it is
    the point; silently balancing it would hide a line nobody has accounted for.
    """
    po = make_po(db, ctx, "PO-971", total=1500)
    line = add_po_line(db, po, description="Blocks", quantity=50, rate=30)
    invoice = make_invoice(db, ctx, number="INV-971", total=1500)
    link = confirmed_link(db, invoice, po, ctx["owner"])
    svc.set_po_allocations(
        db, link.id, [{"po_item_id": line.id, "quantity": 20, "amount": 600}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    result = svc.invoice_po_reconciliation(db, invoice.id)
    assert result["allocated_to_po_lines"] == 600.0
    assert result["unallocated"] == 900.0
    assert result["state"] == "PARTIALLY_ALLOCATED"


def test_a_header_only_invoice_still_counts_against_the_order(db, ctx):
    """
    Every invoice captured before migration 0084 is header-only. If a confirmed
    link with no line detail counted as nothing invoiced, those orders would all
    read as fully outstanding — the single most misleading number this screen
    could show.
    """
    po = make_po(db, ctx, "PO-972", total=5000)
    add_po_line(db, po, description="Blocks", quantity=50, rate=100)
    invoice = make_invoice(db, ctx, number="INV-972", total=5000)
    confirmed_link(db, invoice, po, ctx["owner"])

    position = svc.purchase_order_position(db, po.id)
    assert position["header_only_invoice_count"] == 1
    assert position["invoiced_total"] == 5000.0
    assert position["outstanding_commitment"] == 0.0


# ── Matching ─────────────────────────────────────────────────────────────────

def test_an_invoice_quoting_a_po_number_is_matched_to_it(db, ctx):
    po = make_po(db, ctx, "PO-980", total=1000)
    invoice = make_invoice(
        db, ctx, number="INV-980", total=1000,
        notes=f"Your order {po.po_number} refers",
    )
    created = svc.propose_for_invoice(db, invoice.id, actor_id=uuid.UUID(ctx["owner"]["id"]))
    db.commit()
    assert len(created) == 1
    assert created[0].purchase_order_id == po.id
    assert created[0].status == LINK_PROPOSED


def test_matching_twice_does_not_duplicate_the_link(db, ctx):
    po = make_po(db, ctx, "PO-981", total=1000)
    invoice = make_invoice(db, ctx, number="INV-981", total=1000, notes=po.po_number)
    actor = uuid.UUID(ctx["owner"]["id"])
    svc.propose_for_invoice(db, invoice.id, actor_id=actor)
    db.commit()
    svc.propose_for_invoice(db, invoice.id, actor_id=actor)
    db.commit()
    assert len(svc.links_for_invoice(db, invoice.id)) == 1


def test_rerunning_the_matcher_does_not_undo_a_rejection(db, ctx):
    """
    Someone rejected this match. Re-running the matcher is routine, and it must
    not quietly resurrect a decision a person already made.
    """
    po = make_po(db, ctx, "PO-982", total=1000)
    invoice = make_invoice(db, ctx, number="INV-982", total=1000, notes=po.po_number)
    actor = uuid.UUID(ctx["owner"]["id"])
    created = svc.propose_for_invoice(db, invoice.id, actor_id=actor)
    db.commit()
    svc.set_link_status(db, created[0].id, LINK_REJECTED, actor_id=actor)
    db.commit()

    svc.propose_for_invoice(db, invoice.id, actor_id=actor)
    db.commit()
    links = svc.links_for_invoice(db, invoice.id)
    assert len(links) == 1
    assert links[0].status == LINK_REJECTED


# ── API surface and isolation ────────────────────────────────────────────────

def test_the_api_reports_the_reconciliation(db, client, ctx):
    po = make_po(db, ctx, "PO-990", total=1000)
    invoice = make_invoice(db, ctx, number="INV-990", total=1000)
    confirmed_link(db, invoice, po, ctx["owner"])

    r = client.get(
        f"/api/v1/invoices/{invoice.id}/purchase-orders", headers=ctx["headers"]["owner"]
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["data"]["purchase_orders"]) == 1


def test_the_api_adds_a_link(db, client, ctx):
    po = make_po(db, ctx, "PO-991", total=1000)
    invoice = make_invoice(db, ctx, number="INV-991", total=1000)
    r = client.post(
        f"/api/v1/invoices/{invoice.id}/purchase-orders",
        headers=ctx["headers"]["owner"],
        json={"purchase_order_id": str(po.id), "status": "CONFIRMED"},
    )
    assert r.status_code == 200, r.text
    assert len(r.json()["data"]["purchase_orders"]) == 1


def test_a_link_id_is_not_a_way_around_project_isolation(db, client, ctx):
    """
    A link is addressed by a bare UUID with no project in it. Resolving it
    without then checking its invoice's project would be a way in for anyone
    who could guess one.
    """
    outsider = make_user(db, role="SITE_STAFF")
    db.commit()
    token = login(client, outsider["email"], outsider["password"])

    po = make_po(db, ctx, "PO-992", total=1000)
    invoice = make_invoice(db, ctx, number="INV-992", total=1000)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    r = client.patch(
        f"/api/v1/invoice-po-links/{link.id}",
        headers=auth(token),
        json={"status": "REJECTED"},
    )
    assert r.status_code == 403, r.text


def test_the_purchase_order_position_endpoint_checks_the_project(db, client, ctx):
    outsider = make_user(db, role="SITE_STAFF")
    db.commit()
    token = login(client, outsider["email"], outsider["password"])
    po = make_po(db, ctx, "PO-993", total=1000)
    r = client.get(f"/api/v1/purchase-orders/{po.id}/invoiced-position", headers=auth(token))
    assert r.status_code == 403, r.text


def test_a_site_role_cannot_set_allocations(db, client, ctx):
    po = make_po(db, ctx, "PO-994", total=1000)
    line = add_po_line(db, po, description="Blocks", quantity=10, rate=100)
    invoice = make_invoice(db, ctx, number="INV-994", total=1000)
    link = confirmed_link(db, invoice, po, ctx["owner"])

    r = client.put(
        f"/api/v1/invoice-po-links/{link.id}/allocations",
        headers=ctx["headers"]["site"],
        json={"allocations": [{"po_item_id": str(line.id), "quantity": 5}]},
    )
    assert r.status_code == 403, r.text
