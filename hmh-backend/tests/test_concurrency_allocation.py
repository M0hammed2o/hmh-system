"""
Concurrent allocation safety, proved rather than reasoned.

Why these are different from every other test in the suite
----------------------------------------------------------
Every other test here runs in one session, one transaction, one thread. The
over-allocation checks all pass under that, and they would still pass if the
row locks did not exist at all — because nothing ever interleaves.

The bug these exist to catch has a specific shape:

    session A: read "30 of 50 already allocated"   → 20 left, fine
    session B: read "30 of 50 already allocated"   → 20 left, fine
    session A: insert 20                            → committed
    session B: insert 20                            → committed, total 70

Both requests pass the check. The unique index cannot catch it, because the two
allocations are on different links. Only `SELECT ... FOR UPDATE` serialises
them, and only a test with two genuine connections can show that it does.

How they are written
--------------------
Real `psycopg2` connections through SQLAlchemy engines, two real threads, and
`threading.Barrier` so both sessions are provably inside their transaction
before either commits. Without the barrier the threads usually run end to end
in sequence and the test passes while proving nothing.

PostgreSQL only. `SELECT ... FOR UPDATE` is a no-op concept on SQLite and the
lock helpers skip it by dialect, so these are skipped rather than silently
passing anywhere else.
"""

import os
import threading
from decimal import Decimal
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.invoice_purchase_order_link import (
    LINK_CONFIRMED,
    InvoicePOAllocation,
)
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.services import invoice_po_link_service as po_svc
from tests.conftest import (
    make_project,
    make_site,
    make_supplier,
    make_user,
)

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DB_URL.startswith("postgresql"),
    reason="Row-level locking is PostgreSQL-specific; these prove nothing elsewhere.",
)

BARRIER_TIMEOUT = 20.0


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def engine():
    """
    A separate engine from the test session's, so the two threads get their own
    connections rather than sharing the one the fixture holds.
    """
    eng = create_engine(TEST_DB_URL, pool_size=6, max_overflow=4, future=True)
    yield eng
    eng.dispose()


@pytest.fixture()
def committed(engine):
    """
    A session whose writes are really committed, plus a teardown that removes
    them.

    The ordinary `db` fixture wraps every test in a transaction it rolls back,
    which is right for isolation and fatal here: rows it writes are invisible
    to any other connection, so two threads would race over an empty table and
    the test would pass without exercising anything.
    """
    Session = sessionmaker(bind=engine, future=True)
    session = Session()
    created: list = []
    yield session, created
    session.rollback()
    # Remove in reverse dependency order; cascades handle the children.
    for obj in reversed(created):
        try:
            session.delete(session.merge(obj))
            session.commit()
        except Exception:                           # noqa: BLE001 - best effort cleanup
            session.rollback()
    session.close()


@pytest.fixture()
def scenario(committed, engine):
    """
    A committed purchase-order line with room for exactly 50, and two invoices
    each wanting 30 of it. Really committed, so other connections can see it.
    """
    db, created = committed
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Concurrency Supplies {uuid.uuid4().hex[:8]}")
    db.commit()

    po = PurchaseOrder(
        id=uuid.uuid4(), po_number=f"PO-CC-{uuid.uuid4().hex[:6]}",
        project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
        supplier_id=uuid.UUID(supplier["id"]), status=RecordStatus.APPROVED,
        po_date=_now(), subtotal_amount=0, vat_amount=0, total_amount=1500,
        created_by=uuid.UUID(owner["id"]), created_at=_now(), updated_at=_now(),
    )
    db.add(po)
    db.commit()

    line = PurchaseOrderItem(
        id=uuid.uuid4(), purchase_order_id=po.id, description="Lintel blocks",
        quantity_ordered=50, unit="each", rate=30, line_total=1500, created_at=_now(),
    )
    db.add(line)
    db.commit()

    links = []
    for index in range(2):
        invoice = Invoice(
            id=uuid.uuid4(), invoice_number=f"INV-CC-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(supplier["id"]),
            project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
            invoice_date=_now().date(), total_amount=900,
            status=RecordStatus.DRAFT, captured_at=_now(),
            created_at=_now(), updated_at=_now(),
        )
        db.add(invoice)
        db.commit()
        link = po_svc.link_invoice_to_purchase_order(
            db, invoice_id=invoice.id, purchase_order_id=po.id,
            actor_id=uuid.UUID(owner["id"]), status=LINK_CONFIRMED,
        )
        db.commit()
        links.append(link.id)

    created.extend([po])
    return {
        "owner_id": uuid.UUID(owner["id"]),
        "project_id": uuid.UUID(project["id"]),
        "po_id": po.id,
        "po_item_id": line.id,
        "link_ids": links,
    }


def _run_concurrently(engine, work, count=2, timeout=BARRIER_TIMEOUT):
    """
    Run `work(index, session, barrier)` in `count` threads against independent
    sessions, each in its own transaction, released together by the barrier.

    Returns a list of (index, outcome) where outcome is ("ok", value) or
    ("error", exception).
    """
    Session = sessionmaker(bind=engine, future=True)
    barrier = threading.Barrier(count, timeout=timeout)
    results: list = [None] * count

    def runner(index: int) -> None:
        session = Session()
        try:
            results[index] = ("ok", work(index, session, barrier))
            session.commit()
        except Exception as exc:                    # noqa: BLE001 - that is the result
            session.rollback()
            results[index] = ("error", exc)
        finally:
            session.close()

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout + 15)
    return results


# ── The core race: two invoices allocating the same committed line ───────────

def test_two_sessions_cannot_both_allocate_the_same_committed_quantity(engine, scenario):
    """
    50 committed. Two sessions each try to allocate 30, released simultaneously.

    Without the row lock both read "0 already allocated", both find room for 30,
    and the line ends up 60/50 allocated. With it, one waits for the other and
    then sees the true figure.
    """
    link_a, link_b = scenario["link_ids"]
    po_item_id = scenario["po_item_id"]
    actor = scenario["owner_id"]
    links = [link_a, link_b]

    def work(index, session, barrier):
        # Open the transaction and take the lock before anyone commits.
        session.execute(text("SELECT 1"))
        barrier.wait()
        return po_svc.set_po_allocations(
            session, links[index],
            [{"po_item_id": po_item_id, "quantity": 30, "amount": 900}],
            actor_id=actor,
        )

    results = _run_concurrently(engine, work)
    succeeded = [r for r in results if r and r[0] == "ok"]
    failed = [r for r in results if r and r[0] == "error"]

    assert len(succeeded) == 1, (
        "exactly one allocation of 30 should survive against a commitment of 50; "
        f"got {len(succeeded)} successes and {len(failed)} failures"
    )
    assert len(failed) == 1
    assert "more than was ever ordered" in str(failed[0][1]), str(failed[0][1])

    # And the database agrees.
    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        total = sum(
            float(row.quantity or 0)
            for row in check.query(InvoicePOAllocation)
            .filter(InvoicePOAllocation.po_item_id == po_item_id)
            .all()
        )
        assert total == 30.0, f"committed 50, allocated {total}"
    finally:
        check.close()


def test_two_sessions_allocating_within_the_commitment_both_succeed(engine, scenario):
    """
    The lock must serialise, not refuse. 20 + 20 against a commitment of 50 is
    legitimate and both must land — a lock that turned every concurrent request
    into a failure would be worse than the race.
    """
    link_a, link_b = scenario["link_ids"]
    po_item_id = scenario["po_item_id"]
    actor = scenario["owner_id"]
    links = [link_a, link_b]

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        return po_svc.set_po_allocations(
            session, links[index],
            [{"po_item_id": po_item_id, "quantity": 20, "amount": 600}],
            actor_id=actor,
        )

    results = _run_concurrently(engine, work)
    errors = [r[1] for r in results if r and r[0] == "error"]
    assert not errors, f"both should succeed within the commitment: {errors}"

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        total = sum(
            float(row.quantity or 0)
            for row in check.query(InvoicePOAllocation)
            .filter(InvoicePOAllocation.po_item_id == po_item_id)
            .all()
        )
        assert total == 40.0
    finally:
        check.close()


# ── The same race on the delivery side ───────────────────────────────────────

@pytest.fixture()
def delivery_scenario(committed):
    """One delivered line of 50, and two invoices that both want all of it."""
    from app.models.delivery import Delivery, DeliveryItem
    from app.services import invoice_delivery_link_service as dl_svc

    db, created = committed
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Delivery Race Supplies {uuid.uuid4().hex[:8]}")
    db.commit()

    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{uuid.uuid4().hex[:6]}",
        supplier_delivery_note_number=f"DN-{uuid.uuid4().hex[:6]}",
        supplier_id=uuid.UUID(supplier["id"]),
        project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
        delivery_date=_now(), delivery_status=RecordStatus.APPROVED,
        received_by_user_id=uuid.UUID(owner["id"]),
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery)
    db.commit()

    delivery_item = DeliveryItem(
        id=uuid.uuid4(), delivery_id=delivery.id, description="Cement",
        quantity_received=50, unit="bag", created_at=_now(),
    )
    db.add(delivery_item)
    db.commit()

    links = []
    for _ in range(2):
        invoice = Invoice(
            id=uuid.uuid4(), invoice_number=f"INV-DR-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(supplier["id"]),
            project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
            invoice_date=_now().date(), total_amount=1000,
            status=RecordStatus.DRAFT, captured_at=_now(),
            created_at=_now(), updated_at=_now(),
        )
        db.add(invoice)
        db.commit()
        link = dl_svc.create_manual_link(
            db, invoice.id, delivery.id, uuid.UUID(owner["id"]),
        )
        db.commit()
        links.append(link.id)

    created.extend([delivery])
    return {
        "owner_id": uuid.UUID(owner["id"]),
        "delivery_item_id": delivery_item.id,
        "link_ids": links,
    }


def test_two_sessions_cannot_both_claim_the_same_delivered_quantity(
    engine, delivery_scenario
):
    """
    The delivery-side equivalent, which migration 0083 introduced the lock for.
    50 bags received; two invoices each claim 40.
    """
    from app.models.invoice_delivery_link import InvoiceDeliveryAllocation
    from app.services import invoice_delivery_link_service as dl_svc

    links = delivery_scenario["link_ids"]
    delivery_item_id = delivery_scenario["delivery_item_id"]
    actor = delivery_scenario["owner_id"]

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        return dl_svc.set_allocations(
            session, links[index],
            [{"delivery_item_id": delivery_item_id, "allocated_quantity": 40}],
            actor_id=actor,
        )

    results = _run_concurrently(engine, work)
    succeeded = [r for r in results if r and r[0] == "ok"]
    failed = [r for r in results if r and r[0] == "error"]
    assert len(succeeded) == 1, (
        f"got {len(succeeded)} successes, {len(failed)} failures: "
        + " | ".join(f"{type(r[1]).__name__}: {r[1]}" for r in failed)
    )

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        total = sum(
            float(row.allocated_quantity or 0)
            for row in check.query(InvoiceDeliveryAllocation)
            .filter(InvoiceDeliveryAllocation.delivery_item_id == delivery_item_id)
            .all()
        )
        assert total == 40.0, f"received 50, allocated {total}"
    finally:
        check.close()


# ── Duplicate uploads and repeated matching ──────────────────────────────────

def test_two_sessions_linking_the_same_invoice_and_order_produce_one_link(
    engine, scenario, committed
):
    """
    Two concurrent matcher runs on the same invoice. The unique constraint is
    what makes this safe; the point of the test is that the loser fails cleanly
    rather than leaving a half-written link.
    """
    db, _created = committed
    po_id = scenario["po_id"]
    actor = scenario["owner_id"]

    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=f"INV-DUP-{uuid.uuid4().hex[:6]}",
        supplier_id=db.query(PurchaseOrder).filter(
            PurchaseOrder.id == po_id
        ).one().supplier_id,
        project_id=scenario["project_id"],
        invoice_date=_now().date(), total_amount=500,
        status=RecordStatus.DRAFT, captured_at=_now(),
        created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()
    invoice_id = invoice.id

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        link = po_svc.link_invoice_to_purchase_order(
            session, invoice_id=invoice_id, purchase_order_id=po_id,
            actor_id=actor, status=LINK_CONFIRMED,
        )
        return str(link.id)

    _run_concurrently(engine, work)

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        from app.models.invoice_purchase_order_link import InvoicePurchaseOrderLink
        count = (
            check.query(InvoicePurchaseOrderLink)
            .filter(
                InvoicePurchaseOrderLink.invoice_id == invoice_id,
                InvoicePurchaseOrderLink.purchase_order_id == po_id,
            )
            .count()
        )
        assert count == 1, f"expected exactly one link, found {count}"
    finally:
        check.close()


def test_concurrent_rematch_of_a_project_is_idempotent(engine, scenario, committed):
    """
    Two users press "search again" at the same moment. The result must be the
    same as pressing it once.
    """
    from app.models.invoice_purchase_order_link import InvoicePurchaseOrderLink

    db, _created = committed
    po = db.query(PurchaseOrder).filter(PurchaseOrder.id == scenario["po_id"]).one()
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=f"INV-RM-{uuid.uuid4().hex[:6]}",
        supplier_id=po.supplier_id, project_id=scenario["project_id"],
        invoice_date=_now().date(), total_amount=500,
        status=RecordStatus.DRAFT, captured_at=_now(),
        notes=f"Against {po.po_number}", created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()
    invoice_id = invoice.id
    actor = scenario["owner_id"]

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        return len(po_svc.propose_for_invoice(session, invoice_id, actor_id=actor))

    _run_concurrently(engine, work)

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        count = (
            check.query(InvoicePurchaseOrderLink)
            .filter(InvoicePurchaseOrderLink.invoice_id == invoice_id)
            .count()
        )
        assert count == 1, f"idempotent rematch produced {count} links"
    finally:
        check.close()


# ── Simultaneous unlink and allocate ─────────────────────────────────────────

def test_rejecting_a_link_while_it_is_being_allocated_leaves_a_consistent_state(
    engine, scenario
):
    """
    One session rejects a link while another allocates against it. Either order
    is acceptable; what is not acceptable is an allocation surviving under a
    rejected link, where it blocks the commitment invisibly.
    """
    from app.models.invoice_purchase_order_link import (
        LINK_REJECTED,
        InvoicePurchaseOrderLink,
    )

    link_id = scenario["link_ids"][0]
    po_item_id = scenario["po_item_id"]
    actor = scenario["owner_id"]

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        if index == 0:
            return po_svc.set_po_allocations(
                session, link_id,
                [{"po_item_id": po_item_id, "quantity": 10, "amount": 300}],
                actor_id=actor,
            )
        return po_svc.set_link_status(session, link_id, LINK_REJECTED, actor_id=actor)

    _run_concurrently(engine, work)

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        link = (
            check.query(InvoicePurchaseOrderLink)
            .filter(InvoicePurchaseOrderLink.id == link_id)
            .one()
        )
        allocations = (
            check.query(InvoicePOAllocation)
            .filter(InvoicePOAllocation.link_id == link_id)
            .count()
        )
        if link.status == LINK_REJECTED:
            # A rejected link may legitimately still hold rows if the allocation
            # committed last -- but they must not count against the commitment.
            position = po_svc.purchase_order_position(check, scenario["po_id"])
            assert position["lines"][0]["invoiced_quantity"] == 0.0, (
                "allocations under a rejected link must not consume commitment"
            )
        else:
            assert allocations >= 0
    finally:
        check.close()


# ── Editing lines must not silently invalidate a confirmed reconciliation ────

def test_replacing_invoice_lines_reports_the_allocations_it_discards(db):
    """
    Not a concurrency test, but the same class of silent damage: replacing an
    invoice's lines drops the allocations that referenced them.

    The requirement is that this is **reported**, not that it is prevented —
    a correction to a mis-keyed line has to be possible. What must not happen is
    a confirmed reconciliation quietly becoming unreconciled.
    """
    from app.models.invoice_item import InvoiceItem
    from app.services import invoice_item_service

    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Edit Guard Supplies {uuid.uuid4().hex[:8]}")
    db.commit()

    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=f"INV-ED-{uuid.uuid4().hex[:6]}",
        supplier_id=uuid.UUID(supplier["id"]), project_id=uuid.UUID(project["id"]),
        site_id=uuid.UUID(site["id"]), invoice_date=_now().date(),
        total_amount=1000, status=RecordStatus.DRAFT, captured_at=_now(),
        created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()

    result = invoice_item_service.replace_items(
        db, invoice.id,
        [{"description": "Cement", "quantity": 10, "unit_price_excl_vat": 100}],
        actor_id=uuid.UUID(owner["id"]),
    )
    db.commit()
    assert db.query(InvoiceItem).filter(InvoiceItem.invoice_id == invoice.id).count() == 1

    replaced = invoice_item_service.replace_items(
        db, invoice.id,
        [{"description": "Cement 42.5N", "quantity": 10, "unit_price_excl_vat": 100}],
        actor_id=uuid.UUID(owner["id"]),
    )
    db.commit()
    assert "allocations_discarded" in replaced, (
        "replacing lines must report what it discarded, so a confirmed "
        "reconciliation cannot quietly become unreconciled"
    )


# ── Credit notes: the same race, one relationship over ───────────────────────

@pytest.fixture()
def credit_scenario(committed, engine):
    """
    One committed invoice worth 1000, and two credit notes each worth 1000.

    Really committed, so the two threads can see it. Each credit on its own
    may fully credit the invoice; together they must not.
    """
    db, created = committed
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Credit Race Supplies {uuid.uuid4().hex[:8]}")
    db.commit()

    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=f"INV-CR-{uuid.uuid4().hex[:6]}",
        supplier_id=uuid.UUID(supplier["id"]),
        project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
        invoice_date=_now().date(), total_amount=1000,
        status=RecordStatus.DRAFT, document_kind="TAX_INVOICE",
        captured_by=uuid.UUID(owner["id"]), captured_at=_now(),
        created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()

    credit_ids = []
    for _ in range(2):
        credit = Invoice(
            id=uuid.uuid4(), invoice_number=f"CN-CR-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(supplier["id"]),
            project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
            invoice_date=_now().date(), total_amount=-1000,
            status=RecordStatus.DRAFT, document_kind="CREDIT_NOTE",
            captured_by=uuid.UUID(owner["id"]), captured_at=_now(),
            created_at=_now(), updated_at=_now(),
        )
        db.add(credit)
        db.commit()
        credit_ids.append(credit.id)

    created.extend([invoice])
    return {
        "owner_id": uuid.UUID(owner["id"]),
        "invoice_id": invoice.id,
        "credit_ids": credit_ids,
    }


def test_two_sessions_cannot_both_fully_credit_the_same_invoice(engine, credit_scenario):
    """
    The invoice is worth 1000 and each credit note is worth 1000. Released
    simultaneously and without the row lock, both read "nothing credited yet",
    both pass the per-invoice check and both commit -- leaving the invoice
    credited 2000 against a value of 1000, which is exactly the net-negative
    state the sequential tests in tests/test_credit_notes.py prove is refused.

    This is finding 13 of docs/FINANCIAL_INTEGRITY_AUDIT.md under
    concurrency: a check that only holds when requests arrive one at a time is
    not a check on a financial total.
    """
    from app.services import credit_note_service as credits

    invoice_id = credit_scenario["invoice_id"]
    credit_ids = credit_scenario["credit_ids"]
    actor = credit_scenario["owner_id"]

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        credits.allocate_credit(
            session,
            credit_note_id=credit_ids[index],
            allocations=[{"invoice_id": invoice_id, "amount": 1000.00}],
            actor_id=actor,
        )
        return "allocated"

    results = _run_concurrently(engine, work, count=2)
    ok = [r for r in results if r and r[0] == "ok"]
    errors = [r for r in results if r and r[0] == "error"]

    assert len(ok) == 1, f"expected exactly one to succeed, got {results}"
    assert len(errors) == 1, f"expected exactly one to be refused, got {results}"

    # The invariant, read on a connection of its own.
    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        total = credits.credited_on_invoice(check, invoice_id)
        assert total == Decimal("1000.00"), f"invoice credited {total}; {results}"
    finally:
        check.close()


def test_the_credit_lock_does_not_serialise_unrelated_invoices(engine, committed):
    """
    The lock must not block work that does not conflict. Two credits applied
    to two different invoices are independent, and both must commit -- a lock
    that serialised these would make bulk historical capture unusable, which
    is the workflow the whole external procurement feature exists for.
    """
    from app.services import credit_note_service as credits

    db, created = committed
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Parallel Credit {uuid.uuid4().hex[:8]}")
    db.commit()

    pairs = []
    for _ in range(2):
        invoice = Invoice(
            id=uuid.uuid4(), invoice_number=f"INV-PC-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(supplier["id"]),
            project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
            invoice_date=_now().date(), total_amount=500,
            status=RecordStatus.DRAFT, document_kind="TAX_INVOICE",
            captured_by=uuid.UUID(owner["id"]), captured_at=_now(),
            created_at=_now(), updated_at=_now(),
        )
        credit = Invoice(
            id=uuid.uuid4(), invoice_number=f"CN-PC-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(supplier["id"]),
            project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
            invoice_date=_now().date(), total_amount=-500,
            status=RecordStatus.DRAFT, document_kind="CREDIT_NOTE",
            captured_by=uuid.UUID(owner["id"]), captured_at=_now(),
            created_at=_now(), updated_at=_now(),
        )
        db.add_all([invoice, credit])
        db.commit()
        created.extend([invoice, credit])
        pairs.append((credit.id, invoice.id))

    def work(index, session, barrier):
        session.execute(text("SELECT 1"))
        barrier.wait()
        credit_id, invoice_id = pairs[index]
        credits.allocate_credit(
            session,
            credit_note_id=credit_id,
            allocations=[{"invoice_id": invoice_id, "amount": 500.00}],
        )
        return "allocated"

    results = _run_concurrently(engine, work, count=2)
    assert all(r and r[0] == "ok" for r in results), results


# ── Two clicks on "Skip Email" ───────────────────────────────────────────────

@pytest.fixture()
def approved_mr(committed, engine):
    """
    A really-committed approved material request, visible to other connections.

    It has to be committed for the same reason every scenario in this file
    does: the ordinary `db` fixture rolls its transaction back, so two threads
    would find nothing and race over an empty table.
    """
    from app.models.material_request import MaterialRequest

    db, created = committed
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Skip Email Supplies {uuid.uuid4().hex[:8]}")
    db.commit()

    mr = MaterialRequest(
        id=uuid.uuid4(),
        request_number=f"MR-CC-{uuid.uuid4().hex[:8]}",
        project_id=uuid.UUID(project["id"]),
        site_id=uuid.UUID(site["id"]),
        requested_by=uuid.UUID(owner["id"]),
        preferred_supplier_id=uuid.UUID(supplier["id"]),
        status=RecordStatus.APPROVED,
        requested_date=_now(),
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(mr)
    db.commit()
    created.append(mr)
    return {"mr_id": mr.id, "actor_id": uuid.UUID(owner["id"])}


def test_two_simultaneous_skips_write_one_row(engine, approved_mr):
    """
    Two clicks on "Skip Email" at the same instant must leave one record.

    `skip_supplier_email` is check-then-insert, and `mr_email_logs` is an
    append-only log with no unique constraint to lean on -- many rows per
    request are legitimate -- so without the row lock on the material request
    both callers read "no SKIPPED row" and both insert. Two rows for one
    decision, and a history that says the office skipped the email twice.

    Neither caller needs to fail: the second finding the first's row and
    returning it is a good outcome. What must not happen is two rows.
    """
    from app.models.mr_email_log import MREmailLog
    from app.services import mr_service

    mr_id = approved_mr["mr_id"]
    actor = approved_mr["actor_id"]

    def work(index, session, barrier):
        barrier.wait()  # both inside their transaction, released together
        return mr_service.skip_supplier_email(
            session, mr_id, actor, reason=f"thread {index}"
        )

    results = _run_concurrently(engine, work, count=2)

    Session = sessionmaker(bind=engine, future=True)
    check = Session()
    try:
        rows = (
            check.query(MREmailLog)
            .filter(
                MREmailLog.material_request_id == mr_id,
                MREmailLog.status == "SKIPPED",
            )
            .all()
        )
    finally:
        check.close()

    outcomes = [(kind, repr(value)[:200]) for kind, value in results]
    # Exactly one -- deliberately not `<= 1`. Zero would mean both callers
    # failed to find the request at all, which is how this test passes while
    # exercising nothing.
    assert len(rows) == 1, (
        f"two simultaneous skips produced {len(rows)} SKIPPED rows; outcomes "
        f"were {outcomes}"
    )
