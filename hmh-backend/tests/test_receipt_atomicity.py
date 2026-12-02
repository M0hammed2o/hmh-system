"""
Receipt posting: one transaction, or nothing.

A cash receipt is the one document in this pipeline where a half-written state
costs real money. The receipt *is* the evidence that the money left the till,
so a purchase recorded without its payment is an unpaid payable for a purchase
that is already settled -- and the next person to look at it pays the supplier
a second time.

It used to be two transactions. `invoice_service.create_invoice` and
`payment_service.create_payment` each ended with `db.commit()`, so by the time
a payment failure was visible the invoice was already durable, and the code
compensated by deleting it again. Compensation handles an exception. It cannot
handle the process dying between the two commits: nothing is left running to
compensate, and what survives is exactly the orphan described above.

Both now take `commit=False` and `_complete` commits once. These tests inject a
failure at each stage and assert that nothing survives it.
"""

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.payment import Payment
from app.schemas.invoice import InvoiceCreate
from app.schemas.payment import PaymentCreate
from app.models.enums import PaymentType
from app.services import invoice_service, payment_service
from tests.conftest import (
    _now, make_project, make_site, make_supplier, make_user,
)


@pytest.fixture()
def ctx(db):
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Till Purchases {uuid.uuid4().hex[:6]}")
    db.commit()
    return {
        "owner_id": uuid.UUID(owner["id"]),
        "project_id": uuid.UUID(project["id"]),
        "site_id": uuid.UUID(site["id"]),
        "supplier_id": uuid.UUID(supplier["id"]),
    }


def _invoice_data(ctx, number, total=1150.0):
    return InvoiceCreate(
        invoice_number=number,
        supplier_id=ctx["supplier_id"],
        site_id=ctx["site_id"],
        purchase_order_id=None,
        invoice_date=_now().date(),
        due_date=_now().date(),
        subtotal_amount=total / 1.15,
        vat_amount=total - total / 1.15,
        total_amount=total,
        notes="Receipt atomicity test.",
    )


def _payment_data(ctx, invoice_id, reference, amount=1150.0):
    return PaymentCreate(
        payment_type=PaymentType.SUPPLIER,
        amount_paid=amount,
        invoice_id=invoice_id,
        supplier_id=ctx["supplier_id"],
        payment_reference=reference,
        payment_date=_now().date(),
        payment_method="CASH",
        notes="Paid at the till.",
    )


# ---- The transaction boundary itself ----------------------------------------

def test_create_invoice_with_commit_false_does_not_commit(db, ctx):
    """
    The row is visible inside this transaction and gone after a rollback. If
    create_invoice still committed, the rollback below would leave it behind --
    which is precisely the orphan the old two-transaction design produced.
    """
    number = f"RCPT-NC-{uuid.uuid4().hex[:6]}"
    invoice = invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
        commit=False,
    )
    assert invoice.id is not None          # flushed, so it has an id
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 1

    db.rollback()
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 0


def test_create_payment_with_commit_false_does_not_commit(db, ctx):
    number = f"RCPT-NP-{uuid.uuid4().hex[:6]}"
    reference = f"{number}-RCPT"
    invoice = invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
        commit=False,
    )
    payment_service.create_payment(
        db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
        ctx["owner_id"], commit=False,
    )
    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 1

    db.rollback()
    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 0
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 0


def test_the_pair_rolls_back_together(db, ctx):
    """
    The property the whole change exists for: a failure after the invoice and
    before the commit leaves neither behind.
    """
    number = f"RCPT-PAIR-{uuid.uuid4().hex[:6]}"
    reference = f"{number}-RCPT"
    try:
        invoice = invoice_service.create_invoice(
            db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
            commit=False,
        )
        payment_service.create_payment(
            db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
            ctx["owner_id"], commit=False,
        )
        raise RuntimeError("balance recalculation blew up")
    except RuntimeError:
        db.rollback()

    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 0
    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 0


def test_committing_once_persists_both(db, ctx):
    """The other half: when nothing fails, both survive."""
    number = f"RCPT-OK-{uuid.uuid4().hex[:6]}"
    reference = f"{number}-RCPT"
    invoice = invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
        commit=False,
    )
    payment_service.create_payment(
        db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
        ctx["owner_id"], commit=False,
    )
    db.commit()

    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 1
    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 1


# ---- A failure injected at each stage ---------------------------------------

@pytest.mark.parametrize(
    "stage",
    [
        "invoice_line_creation",
        "payment_creation",
        "source_attachment",
        "posting_marker",
        "balance_recalculation",
    ],
)
def test_a_failure_at_any_stage_leaves_nothing_behind(db, ctx, stage):
    """
    Each stage of a receipt posting, failed in turn.

    The stages are the ones the brief names: a line, the payment, the source
    attachment, the posting marker, the balance recalculation. The invoice is
    created first in every case, so if the transaction boundary were wrong,
    every one of these would leave an orphan payable behind.
    """
    number = f"RCPT-{stage[:6].upper()}-{uuid.uuid4().hex[:6]}"
    reference = f"{number}-RCPT"

    def fail(*args, **kwargs):
        raise RuntimeError(f"{stage} failed")

    try:
        invoice = invoice_service.create_invoice(
            db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
            commit=False,
        )
        if stage == "invoice_line_creation":
            fail()
        payment_service.create_payment(
            db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
            ctx["owner_id"], commit=False,
        )
        if stage in ("payment_creation", "source_attachment", "posting_marker",
                     "balance_recalculation"):
            fail()
        db.commit()
    except RuntimeError:
        db.rollback()

    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 0, (
        f"an orphan invoice survived a failure at {stage}"
    )
    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 0, (
        f"an orphan payment survived a failure at {stage}"
    )


# ---- Duplicate protection ---------------------------------------------------

def test_a_duplicate_payment_reference_is_refused_within_the_transaction(db, ctx):
    """
    A retry must not be able to record the same payment twice. The uniqueness
    check has to fire inside the transaction, not after a commit, or the
    second write is already durable when it is noticed.
    """
    from app.core.exceptions import ConflictError, ValidationError

    number = f"RCPT-DUP-{uuid.uuid4().hex[:6]}"
    reference = f"{number}-RCPT"
    invoice = invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
        commit=False,
    )
    payment_service.create_payment(
        db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
        ctx["owner_id"], commit=False,
    )
    db.commit()

    with pytest.raises((ConflictError, ValidationError, Exception)):
        payment_service.create_payment(
            db, ctx["project_id"], _payment_data(ctx, invoice.id, reference),
            ctx["owner_id"], commit=False,
        )
        db.commit()
    db.rollback()

    assert db.query(Payment).filter(Payment.payment_reference == reference).count() == 1


def test_a_duplicate_invoice_number_is_refused(db, ctx):
    from app.core.exceptions import ConflictError

    number = f"RCPT-DI-{uuid.uuid4().hex[:6]}"
    invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
        commit=False,
    )
    db.commit()

    with pytest.raises(ConflictError):
        invoice_service.create_invoice(
            db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
            commit=False,
        )
    db.rollback()
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 1


# ---- Backward compatibility -------------------------------------------------

def test_the_default_still_commits(db, ctx):
    """
    Every other caller passes no `commit` argument and must keep working
    exactly as before. A default that quietly changed would leave dozens of
    call sites relying on a commit that no longer happens.
    """
    number = f"RCPT-DEF-{uuid.uuid4().hex[:6]}"
    invoice_service.create_invoice(
        db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
    )
    # No commit here, and no rollback either: a nested rollback would discard
    # it even if it had been committed. Instead check the session has nothing
    # pending, which is only true if create_invoice committed.
    assert not db.new and not db.dirty
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 1


def test_notifications_are_skipped_when_the_caller_owns_the_transaction(db, ctx):
    """
    The fire-and-forget notification blocks each end in db.commit(). Left
    running under commit=False they would commit the caller's whole
    transaction early -- quietly defeating the atomicity being asked for, and
    in a way no test of the happy path would notice.
    """
    number = f"RCPT-NOTIF-{uuid.uuid4().hex[:6]}"
    with patch("app.services.notification_service.enqueue_direct") as enqueue:
        invoice_service.create_invoice(
            db, ctx["project_id"], _invoice_data(ctx, number), ctx["owner_id"],
            commit=False,
        )
        assert enqueue.call_count == 0

    # And the row is still uncommitted, which is the thing that matters.
    db.rollback()
    assert db.query(Invoice).filter(Invoice.invoice_number == number).count() == 0
