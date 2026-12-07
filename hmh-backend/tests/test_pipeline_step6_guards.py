"""
What skipping a step-6 invoice must never do, proved rather than reasoned.

Two separate questions, and the ordinary suite can answer neither well.

**What a skip must not touch.** "It posts nothing" is the claim the whole
feature rests on, and a claim like that is worth asserting against the tables
rather than the docstring: no payment, no supplier liability, no stock
movement, and — the one most easily got wrong — no quiet removal of the
financial commitment that already exists. The purchase order is a commitment
of R7 867.50 whether or not an invoice ever arrives for it, and a feature that
settles the paperwork by deleting the commitment would make the money position
read low while every screen looked tidy.

**Concurrent skip protection.** Every other test in the step-6 file runs one
session, one transaction, one thread, so the `SELECT ... FOR UPDATE` in
`skip_po_invoice` is never exercised: nothing interleaves, and the tests would
pass identically with the lock deleted. The race has a specific shape:

    session A: read "not skipped, no invoice"  → fine
    session B: read "not skipped, no invoice"  → fine
    session A: write the skip, commit          → actor A, reason A
    session B: write the skip, commit          → actor B overwrites A

Nothing in the schema can catch that — a skip is three ordinary nullable
columns, not a row with a unique key — so only the row lock serialises it, and
only two genuine connections can show that it does.

The engine / committed / barrier harness here follows
tests/test_concurrency_allocation.py, for the reasons set out at the top of
that file: the ordinary `db` fixture rolls its transaction back, so rows it
writes are invisible to another connection and two threads would race over an
empty table and pass while proving nothing.

PostgreSQL only — `SELECT ... FOR UPDATE` is not a meaningful concept
elsewhere, so these skip rather than silently pass.
"""

import os
import threading
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.exceptions import ValidationError
from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.payment import Payment
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.stock import StockLedger
from app.services import po_service
from tests.conftest import make_project, make_site, make_supplier, make_user

TEST_DB_URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not TEST_DB_URL.startswith("postgresql"),
    reason="Row-level locking is PostgreSQL-specific; these prove nothing elsewhere.",
)

BARRIER_TIMEOUT = 20.0

# The reported case, kept as the figures under test rather than round numbers,
# so a wrong total is recognisable: MR-86D34CE5-0003 / PO-86D34CE5-0003,
# Fuel Up, 250 L of diesel at R31.47, R7 867.50.
PO_TOTAL = 7867.50


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def engine():
    eng = create_engine(TEST_DB_URL, pool_size=6, max_overflow=4, future=True)
    yield eng
    eng.dispose()


@pytest.fixture()
def committed(engine):
    """A session whose writes really commit, with a best-effort teardown."""
    Session = sessionmaker(bind=engine, future=True)
    session = Session()
    created: list = []
    yield session, created
    session.rollback()
    for obj in reversed(created):
        try:
            session.delete(session.merge(obj))
            session.commit()
        except Exception:                           # noqa: BLE001 - best effort cleanup
            session.rollback()
    session.close()


@pytest.fixture()
def po_awaiting_invoice(committed):
    """
    A committed purchase order with one line, no invoice, and nothing skipped —
    the state the reported request was parked in.
    """
    db, created = committed
    owner    = make_user(db, role="OWNER")
    project  = make_project(db, owner["id"])
    site     = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Fuel Up {uuid.uuid4().hex[:8]}")
    db.commit()

    po = PurchaseOrder(
        id=uuid.uuid4(), po_number=f"PO-S6-{uuid.uuid4().hex[:6]}",
        project_id=uuid.UUID(project["id"]), site_id=uuid.UUID(site["id"]),
        supplier_id=uuid.UUID(supplier["id"]), status=RecordStatus.SENT,
        po_date=_now(), subtotal_amount=PO_TOTAL, vat_amount=0,
        total_amount=PO_TOTAL,
        created_by=uuid.UUID(owner["id"]), created_at=_now(), updated_at=_now(),
    )
    db.add(po)
    db.commit()

    line = PurchaseOrderItem(
        id=uuid.uuid4(), purchase_order_id=po.id, description="Diesel",
        quantity_ordered=250, unit="L", rate=31.47, line_total=PO_TOTAL,
        created_at=_now(),
    )
    db.add(line)
    db.commit()

    created.append(po)
    return {
        "session":    db,
        "owner_id":   uuid.UUID(owner["id"]),
        "project_id": uuid.UUID(project["id"]),
        "po_id":      po.id,
        "po_item_id": line.id,
    }


def _run_concurrently(engine, work, count=2, timeout=BARRIER_TIMEOUT):
    """
    Run `work(index, session, barrier)` in `count` threads on independent
    sessions, each in its own transaction, released together by the barrier.

    Without the barrier the threads usually run end to end in sequence and the
    test passes while proving nothing.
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


# ── What a skip must not touch ───────────────────────────────────────────────

class TestSkipMovesNoMoney:
    def test_skip_creates_no_invoice_payment_or_stock_movement(self, po_awaiting_invoice):
        """
        The claim the feature rests on, asserted against the tables.

        A skip is a statement about paperwork. If it reached any of these three
        it would be a transaction, and an unapproved one at that.
        """
        db    = po_awaiting_invoice["session"]
        po_id = po_awaiting_invoice["po_id"]

        po_service.skip_po_invoice(
            db, po_id, po_awaiting_invoice["owner_id"],
            reason="On the monthly fuel account",
        )

        assert db.query(Invoice).filter(Invoice.purchase_order_id == po_id).count() == 0, \
            "a skip must not mint an invoice"
        assert db.query(Payment).filter(
            Payment.invoice_id.in_(
                db.query(Invoice.id).filter(Invoice.purchase_order_id == po_id)
            )
        ).count() == 0, "a skip must not pay anything"
        assert db.query(StockLedger).filter(
            StockLedger.reference_id == po_id
        ).count() == 0, "a skip must not move stock"

    def test_skip_leaves_the_existing_commitment_intact(self, po_awaiting_invoice):
        """
        The failure mode worth guarding hardest.

        The purchase order is a commitment of R7 867.50 whether or not an
        invoice ever arrives. "Settling" step 6 by voiding, cancelling or
        deleting the order would make the money position read low while every
        screen looked tidy — so the order, its status, its total and its line
        must all come out of a skip unchanged.
        """
        db         = po_awaiting_invoice["session"]
        po_id      = po_awaiting_invoice["po_id"]
        po_item_id = po_awaiting_invoice["po_item_id"]

        before = db.get(PurchaseOrder, po_id)
        status_before, total_before = before.status, float(before.total_amount)

        po_service.skip_po_invoice(
            db, po_id, po_awaiting_invoice["owner_id"], reason="Cash collection",
        )

        db.expire_all()
        after = db.get(PurchaseOrder, po_id)
        assert after is not None, "the purchase order must still exist"
        assert after.status == status_before, "a skip must not change the PO's status"
        assert float(after.total_amount) == pytest.approx(total_before, abs=0.001)
        assert float(after.total_amount) == pytest.approx(PO_TOTAL, abs=0.001)

        line = db.get(PurchaseOrderItem, po_item_id)
        assert line is not None, "the committed line must survive"
        assert float(line.line_total) == pytest.approx(PO_TOTAL, abs=0.001)
        assert float(line.quantity_ordered) == pytest.approx(250, abs=0.001)

    def test_skip_writes_exactly_one_audit_event(self, po_awaiting_invoice):
        """Who and why, once — not nothing, and not twice."""
        from app.models.audit import AuditEvent

        db    = po_awaiting_invoice["session"]
        po_id = po_awaiting_invoice["po_id"]

        def events():
            return db.query(AuditEvent).filter(
                AuditEvent.entity_type == "purchase_order",
                AuditEvent.entity_id == po_id,
            ).count()

        before = events()
        po_service.skip_po_invoice(
            db, po_id, po_awaiting_invoice["owner_id"], reason="Statement account",
        )
        assert events() == before + 1

        # The idempotent second call records no new decision.
        po_service.skip_po_invoice(
            db, po_id, po_awaiting_invoice["owner_id"], reason="again",
        )
        assert events() == before + 1


# ── Concurrent skip protection ───────────────────────────────────────────────

class TestConcurrentSkip:
    def test_two_sessions_skipping_at_once_record_one_decision(self, engine, po_awaiting_invoice):
        """
        Two users press Skip simultaneously, released together by a barrier.

        Without the row lock both read "not skipped", both write, and the
        second silently overwrites the first — so the stored actor and reason
        belong to whoever committed last, while the first user's reason is
        gone. With it, the second waits, then takes the idempotent path and
        returns the first decision.

        Exactly one decision must survive, and both callers must succeed:
        pressing Skip at the same moment as a colleague is not an error.
        """
        po_id = po_awaiting_invoice["po_id"]
        actor = po_awaiting_invoice["owner_id"]

        def work(index, session, barrier):
            # Inside the transaction before anyone commits, so the two calls
            # genuinely overlap.
            session.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
            barrier.wait()
            po = po_service.skip_po_invoice(
                session, po_id, actor, reason=f"reason-{index}",
            )
            return po.invoice_skip_reason

        results = _run_concurrently(engine, work)

        assert all(outcome == "ok" for outcome, _ in results), \
            f"both callers must succeed, got {results}"

        reasons = {value for _, value in results}
        assert len(reasons) == 1, (
            f"both callers must come back with the same stored decision, got {reasons}"
        )

        db = po_awaiting_invoice["session"]
        db.expire_all()
        stored = db.get(PurchaseOrder, po_id)
        assert stored.invoice_skipped_at is not None
        assert stored.invoice_skip_reason in {"reason-0", "reason-1"}
        assert stored.invoice_skip_reason == reasons.pop(), \
            "the stored reason must be the one both callers were told about"

    def test_a_skip_racing_an_invoice_capture_cannot_produce_both(self, engine, po_awaiting_invoice):
        """
        The more damaging race: one user captures the invoice while another
        skips it, and the purchase order ends up recorded as settled two
        contradictory ways.

        The lock makes the two serialise. Whichever order they land in, the
        outcome has to be coherent — if the invoice got in first the skip is
        refused, and if the skip got in first the invoice is allowed and takes
        precedence, which is the documented rule. What must never happen is a
        PO carrying a skip *and* an invoice with the skip still presented as
        the answer.
        """
        po_id      = po_awaiting_invoice["po_id"]
        actor      = po_awaiting_invoice["owner_id"]
        project_id = po_awaiting_invoice["project_id"]
        db         = po_awaiting_invoice["session"]
        supplier_id = db.get(PurchaseOrder, po_id).supplier_id

        def work(index, session, barrier):
            session.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
            barrier.wait()
            if index == 0:
                po = po_service.skip_po_invoice(session, po_id, actor, reason="skipped")
                return ("skip", po.invoice_skipped_at is not None)
            session.add(Invoice(
                id=uuid.uuid4(), invoice_number=f"INV-RACE-{uuid.uuid4().hex[:6]}",
                supplier_id=supplier_id, project_id=project_id,
                purchase_order_id=po_id, invoice_date=_now().date(),
                total_amount=PO_TOTAL, status=RecordStatus.DRAFT,
                captured_at=_now(), created_at=_now(), updated_at=_now(),
            ))
            session.flush()
            return ("capture", True)

        results = _run_concurrently(engine, work)

        db.expire_all()
        po = db.get(PurchaseOrder, po_id)
        invoices = db.query(Invoice).filter(Invoice.purchase_order_id == po_id).all()

        # Either ordering is acceptable; an incoherent end state is not.
        #
        # Both landing is allowed — capture takes precedence, and the pipeline
        # presents the invoice rather than the skip, which is asserted at the
        # API in test_pipeline_step6_invoice.py. What must not happen is
        # neither landing: that would mean both callers lost and the purchase
        # order came out of the race still parked on step 6.
        assert invoices or po.invoice_skipped_at is not None, (
            "one of the two callers must have settled step 6"
        )
        if not invoices:
            assert po.invoice_skipped_at is not None, (
                "with no invoice present the skip must have succeeded — it is "
                "only ever refused because an invoice exists"
            )

        skip_result = next(
            (value for outcome, value in results
             if outcome == "ok" and isinstance(value, tuple) and value[0] == "skip"),
            None,
        )
        skip_error = next(
            (value for outcome, value in results
             if outcome == "error" and isinstance(value, ValidationError)),
            None,
        )
        assert skip_result is not None or skip_error is not None, (
            "the skip must either succeed or be refused with a ValidationError, "
            f"not fail some other way: {results}"
        )

        # Whatever the ordering, at most one invoice exists and the commitment
        # is untouched.
        assert len(invoices) <= 1
        assert float(po.total_amount) == pytest.approx(PO_TOTAL, abs=0.001)
