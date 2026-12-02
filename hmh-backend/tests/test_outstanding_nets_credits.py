"""
Two places answer "what do we still owe", and they disagreed.

`receipt_evidence_service.outstanding_on_invoice` subtracts credits allocated
against an invoice -- that is what migration 0088 was for. The operations
summary behind the dashboard sums `Invoice.total_amount` over unpaid statuses
and never mentions credits, and a credit note is captured as DRAFT, which is
not one of those statuses. So a part-credited invoice reads as reduced on the
invoice screen and as the full amount on the dashboard.

Overstating a liability is the safer direction to be wrong in, but a figure
that contradicts the screen beside it is worse than either: whoever reconciles
them cannot tell which to believe, and the answer is not written down anywhere.

What is *not* netted here, deliberately: a credit sitting unallocated on the
supplier's account. It is not set against any particular invoice, so reducing
any particular invoice's balance by it would be guessing which one it covers.
It shows on the supplier's account, which is where it belongs.
"""

import uuid
from decimal import Decimal

import pytest

from app.models.enums import RecordStatus
from app.services import credit_note_service as credits
from app.services import dashboard_service
from tests.conftest import (  # noqa: F401
    make_project, make_site, make_supplier, make_user, _now,
)
from tests.test_credit_notes import ctx, make_credit, make_invoice  # noqa: F401


def _outstanding(db, ctx):
    return dashboard_service.get_ops_summary(
        db, uuid.UUID(ctx["project"]["id"])
    )["financial"]["outstanding_total"]


def _payable(db, ctx, invoice):
    """Put an invoice into a status the outstanding figure counts."""
    invoice.status = RecordStatus.APPROVED
    db.flush()


def test_the_outstanding_figure_nets_an_allocated_credit(db, ctx):
    """
    The property: a credit allocated against an unpaid invoice reduces the
    outstanding figure by the amount allocated, so the dashboard and the
    invoice agree.
    """
    invoice = make_invoice(db, ctx, number="INV-OUT-001", total=10000.0)
    _payable(db, ctx, invoice)
    db.commit()
    assert _outstanding(db, ctx) == pytest.approx(10000.00)

    credit = make_credit(db, ctx, number="CN-OUT-001", total=4000.0)
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": Decimal("4000.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _outstanding(db, ctx) == pytest.approx(6000.00), (
        "the dashboard still reports the full invoice after a credit was "
        "allocated against it"
    )


def test_an_unallocated_credit_does_not_move_the_figure(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-OUT-002", total=5000.0)
    _payable(db, ctx, invoice)
    make_credit(db, ctx, number="CN-OUT-002", total=1500.0)
    db.commit()

    assert _outstanding(db, ctx) == pytest.approx(5000.00)


def test_a_credit_note_is_never_itself_counted_as_a_payable(db, ctx):
    """
    A credit note is not something owed. If one ever reached a payable status
    it would subtract itself twice -- once as its own negative total, once as
    the allocation -- and the figure would be wrong in the dangerous
    direction.
    """
    invoice = make_invoice(db, ctx, number="INV-OUT-003", total=8000.0)
    _payable(db, ctx, invoice)
    credit = make_credit(db, ctx, number="CN-OUT-003", total=2000.0)
    credit.status = RecordStatus.APPROVED
    db.flush()
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": Decimal("2000.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _outstanding(db, ctx) == pytest.approx(6000.00)


def test_a_fully_credited_invoice_leaves_nothing_outstanding(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-OUT-004", total=3000.0)
    _payable(db, ctx, invoice)
    credit = make_credit(db, ctx, number="CN-OUT-004", total=3000.0)
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": Decimal("3000.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _outstanding(db, ctx) == pytest.approx(0.00)


def test_a_credit_against_a_paid_invoice_does_not_create_a_negative(db, ctx):
    """
    A paid invoice is not in the outstanding figure at all, so the credit
    against it must not be subtracted from the invoices that are -- otherwise
    one supplier's refund reduces what is owed to another.
    """
    paid = make_invoice(db, ctx, number="INV-OUT-005", total=2000.0)
    paid.status = RecordStatus.PAID
    unpaid = make_invoice(db, ctx, number="INV-OUT-006", total=7000.0)
    _payable(db, ctx, unpaid)
    credit = make_credit(db, ctx, number="CN-OUT-005", total=2000.0)
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": paid.id, "amount": Decimal("2000.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _outstanding(db, ctx) == pytest.approx(7000.00)


# ---- The same figure on the procurement analytics screen ---------------------
#
# Findings 19 and 20 were two mistakes in dashboard_service. They lived in
# procurement_analytics_service too, which is a second screen reporting the
# same number -- found by checking every place that sums invoice totals for a
# balance rather than by assuming the first one was the only one.

def _analytics_outstanding(db, ctx):
    from app.services import procurement_analytics_service as analytics

    return analytics.get_dashboard_stats(
        db, project_id=uuid.UUID(ctx["project"]["id"])
    )["outstanding_payments"]


def test_the_analytics_outstanding_figure_nets_an_allocated_credit(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-AN-001", total=9000.0)
    invoice.status = RecordStatus.APPROVED
    db.flush()
    credit = make_credit(db, ctx, number="CN-AN-001", total=3000.0)
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": Decimal("3000.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _analytics_outstanding(db, ctx) == pytest.approx(6000.00)


def test_the_analytics_figure_agrees_with_the_dashboard(db, ctx):
    """
    The property that matters more than either number: two screens reporting
    the same quantity must report the same value.
    """
    invoice = make_invoice(db, ctx, number="INV-AN-002", total=4000.0)
    invoice.status = RecordStatus.APPROVED
    db.flush()
    credit = make_credit(db, ctx, number="CN-AN-002", total=1500.0)
    db.commit()
    credits.allocate_credit(
        db,
        credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": Decimal("1500.00")}],
        actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    assert _analytics_outstanding(db, ctx) == pytest.approx(_outstanding(db, ctx))
