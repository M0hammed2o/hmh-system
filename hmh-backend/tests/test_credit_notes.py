"""
Credit notes: apportionment, bounds, and what they must not touch.

The defect these are written against is finding 13 of
docs/FINANCIAL_INTEGRITY_AUDIT.md: `create_credit_note` applied no amount test
and `outstanding_on_invoice` never looked at a credit at all. So a R15 000
credit against a R11 500 invoice was accepted, leaving it net −R3 500 -- while
the payment path in the same codebase refused the arithmetically identical
case -- and an invoice part-credited and then paid in full read as part-unpaid
for ever.

The hard part was not adding a limit. It was adding one that does not reject
ordinary supplier paperwork: suppliers really do issue a single credit
covering several invoices and print the largest invoice's number on it. So the
rule under test is per-invoice, not per-credit, and the remainder has somewhere
truthful to go.
"""

import threading
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.exceptions import NotFoundError, ValidationError
from app.models.credit_note_allocation import CreditNoteAllocation
from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.schemas.invoice_item import CreditNoteCreate
from app.services import credit_note_service as credits
from app.services import invoice_service
from tests.conftest import (
    auth, login, make_project, make_site, make_supplier, make_user,
    make_user_project_access, _now,
)


@pytest.fixture()
def ctx(db, client):
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    other_project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name="Northvale Readymix")
    other_supplier = make_supplier(db, name="Lakeside Supplies")
    db.commit()
    return {
        "owner": owner, "project": project, "other_project": other_project,
        "site": site, "supplier": supplier, "other_supplier": other_supplier,
        "headers": {
            "owner": auth(login(client, owner["email"], owner["password"])),
        },
    }


def make_invoice(db, ctx, *, number, total=10000.0, supplier=None, project=None):
    invoice = Invoice(
        id=uuid.uuid4(),
        invoice_number=number,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        invoice_date=_now().date(),
        total_amount=total,
        status=RecordStatus.DRAFT,
        document_kind="TAX_INVOICE",
        captured_by=uuid.UUID(ctx["owner"]["id"]),
        captured_at=_now(),
    )
    db.add(invoice)
    db.flush()
    return invoice


def make_credit(db, ctx, *, number, total, credits_invoice_id=None,
                reason=None, stock_return=False, supplier=None, project=None):
    return invoice_service.create_credit_note(
        db,
        uuid.UUID((project or ctx["project"])["id"]),
        CreditNoteCreate(
            supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
            credit_note_number=number,
            total_amount=total,
            credits_invoice_id=credits_invoice_id,
            credit_reason=reason,
            involves_stock_return=stock_return,
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )


# ---- The defect itself -------------------------------------------------------

def test_a_credit_cannot_leave_one_invoice_net_negative(db, ctx):
    """
    Finding 13, directly. A credit larger than the invoice it is applied to
    used to be accepted with no test at all.
    """
    invoice = make_invoice(db, ctx, number="INV-NEG", total=11500.00)
    credit = make_credit(db, ctx, number="CN-NEG", total=15000.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db,
            credit_note_id=credit.id,
            allocations=[{"invoice_id": invoice.id, "amount": 15000.00}],
            actor_id=uuid.UUID(ctx["owner"]["id"]),
        )
    assert "net negative" in str(exc.value)
    assert credits.credited_on_invoice(db, invoice.id) == Decimal("0.00")


def test_a_credit_exactly_equal_to_the_invoice_is_allowed(db, ctx):
    """The boundary is inclusive: a full credit of a whole invoice is normal."""
    invoice = make_invoice(db, ctx, number="INV-FULL", total=5000.00)
    credit = make_credit(db, ctx, number="CN-FULL", total=5000.00)

    credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": 5000.00}],
    )
    assert credits.credited_on_invoice(db, invoice.id) == Decimal("5000.00")
    assert credits.net_outstanding(db, invoice) == Decimal("0.00")


def test_several_credits_against_one_invoice_are_bounded_in_aggregate(db, ctx):
    """
    Two credits that are each within the invoice must still not exceed it
    together. Checking only the one being added is how the balance goes
    negative by instalments.
    """
    invoice = make_invoice(db, ctx, number="INV-AGG", total=1000.00)
    first = make_credit(db, ctx, number="CN-AGG-1", total=600.00)
    second = make_credit(db, ctx, number="CN-AGG-2", total=600.00)

    credits.allocate_credit(
        db, credit_note_id=first.id,
        allocations=[{"invoice_id": invoice.id, "amount": 600.00}],
    )
    with pytest.raises(ValidationError):
        credits.allocate_credit(
            db, credit_note_id=second.id,
            allocations=[{"invoice_id": invoice.id, "amount": 600.00}],
        )
    assert credits.credited_on_invoice(db, invoice.id) == Decimal("600.00")


def test_two_allocations_in_one_request_cannot_together_over_credit(db, ctx):
    """
    Both halves are inside the invoice; together they are not. They are only
    visible to each other once flushed, which is why allocate_credit flushes
    inside its loop.
    """
    invoice = make_invoice(db, ctx, number="INV-PAIR", total=1000.00)
    item_a = _make_item(db, invoice, 1, 800.00)
    item_b = _make_item(db, invoice, 2, 800.00)
    credit = make_credit(db, ctx, number="CN-PAIR", total=1600.00)

    with pytest.raises(ValidationError):
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[
                {"invoice_id": invoice.id, "invoice_item_id": item_a.id, "amount": 800.00},
                {"invoice_id": invoice.id, "invoice_item_id": item_b.id, "amount": 800.00},
            ],
        )


def _make_item(db, invoice, line_number, total):
    from app.models.invoice_item import InvoiceItem

    item = InvoiceItem(
        id=uuid.uuid4(),
        invoice_id=invoice.id,
        line_number=line_number,
        description=f"Line {line_number}",
        quantity=1,
        unit_price_excl_vat=total,
        line_total_excl_vat=total,
        line_total_incl_vat=total,
    )
    db.add(item)
    db.flush()
    return item


# ---- What over-crediting is allowed to mean ---------------------------------

def test_a_credit_spanning_several_invoices_is_apportioned_not_refused(db, ctx):
    """
    The case the audit said made a blanket ban wrong: one credit covering two
    invoices. Each invoice takes what belongs to it, and nothing is refused.
    """
    first = make_invoice(db, ctx, number="INV-SPAN-1", total=6000.00)
    second = make_invoice(db, ctx, number="INV-SPAN-2", total=4000.00)
    credit = make_credit(db, ctx, number="CN-SPAN", total=10000.00)

    position = credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[
            {"invoice_id": first.id, "amount": 6000.00},
            {"invoice_id": second.id, "amount": 4000.00},
        ],
    )
    assert position["allocated"] == 10000.00
    assert position["unallocated_account_credit"] == 0.00
    assert credits.credited_on_invoice(db, first.id) == Decimal("6000.00")
    assert credits.credited_on_invoice(db, second.id) == Decimal("4000.00")


def test_the_unapportioned_remainder_is_a_supplier_account_credit(db, ctx):
    """
    Not an error state. Real money owed back, not yet attached to a document
    -- which is what lets a credit be captured before every invoice it covers
    has been identified.
    """
    invoice = make_invoice(db, ctx, number="INV-REM", total=3000.00)
    credit = make_credit(db, ctx, number="CN-REM", total=8000.00)

    position = credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[{"invoice_id": invoice.id, "amount": 3000.00}],
    )
    assert position["allocated"] == 3000.00
    assert position["unallocated_account_credit"] == 5000.00


def test_apportioning_more_than_the_credit_is_worth_is_refused(db, ctx):
    """The other bound: a credit cannot be spread beyond its own face value."""
    first = make_invoice(db, ctx, number="INV-OVER-1", total=9000.00)
    second = make_invoice(db, ctx, number="INV-OVER-2", total=9000.00)
    credit = make_credit(db, ctx, number="CN-OVER", total=5000.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[
                {"invoice_id": first.id, "amount": 4000.00},
                {"invoice_id": second.id, "amount": 4000.00},
            ],
        )
    assert "more of the credit than the supplier issued" in str(exc.value)


def test_capturing_a_credit_larger_than_the_invoice_it_names_still_succeeds(db, ctx):
    """
    A supplier prints the largest invoice's number on a credit covering
    several. Capture applies as much as that invoice can take and holds the
    rest on the account, rather than refusing the document.
    """
    invoice = make_invoice(db, ctx, number="INV-NAMED", total=4000.00)
    credit = make_credit(
        db, ctx, number="CN-NAMED", total=9000.00, credits_invoice_id=invoice.id
    )

    position = credits.credit_position(db, credit.id)
    assert position["allocated"] == 4000.00
    assert position["unallocated_account_credit"] == 5000.00
    assert credits.net_outstanding(db, invoice) == Decimal("0.00")


def test_capture_applies_the_whole_credit_when_the_invoice_can_absorb_it(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-ABS", total=9000.00)
    credit = make_credit(
        db, ctx, number="CN-ABS", total=2500.00, credits_invoice_id=invoice.id
    )
    assert credits.allocated_from_credit(db, credit.id) == Decimal("2500.00")
    assert credits.net_outstanding(db, invoice) == Decimal("6500.00")


# ---- Isolation --------------------------------------------------------------

def test_a_credit_cannot_be_applied_across_suppliers(db, ctx):
    """Applying it would move cost from one supplier's balance to another's."""
    invoice = make_invoice(
        db, ctx, number="INV-SUP", total=5000.00, supplier=ctx["other_supplier"]
    )
    credit = make_credit(db, ctx, number="CN-SUP", total=1000.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{"invoice_id": invoice.id, "amount": 1000.00}],
        )
    assert "different supplier" in str(exc.value)


def test_a_credit_cannot_be_applied_across_projects(db, ctx):
    """Applying it would move cost between jobs, which no report would catch."""
    invoice = make_invoice(
        db, ctx, number="INV-PROJ", total=5000.00, project=ctx["other_project"]
    )
    credit = make_credit(db, ctx, number="CN-PROJ", total=1000.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{"invoice_id": invoice.id, "amount": 1000.00}],
        )
    assert "different project" in str(exc.value)


def test_a_credit_cannot_be_applied_to_itself(db, ctx):
    credit = make_credit(db, ctx, number="CN-SELF", total=1000.00)
    with pytest.raises(ValidationError):
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{"invoice_id": credit.id, "amount": 100.00}],
        )


def test_a_credit_cannot_be_applied_to_another_credit(db, ctx):
    first = make_credit(db, ctx, number="CN-A", total=1000.00)
    second = make_credit(db, ctx, number="CN-B", total=500.00)
    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=second.id,
            allocations=[{"invoice_id": first.id, "amount": 500.00}],
        )
    assert "itself a credit note" in str(exc.value)


def test_a_tax_invoice_cannot_be_apportioned(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-NOTCN", total=1000.00)
    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=invoice.id,
            allocations=[{"invoice_id": invoice.id, "amount": 100.00}],
        )
    assert "Only a credit note" in str(exc.value)


# ---- Line-level allocation --------------------------------------------------

def test_a_credit_can_be_allocated_to_one_invoice_line(db, ctx):
    """
    Line-level allocation is what makes a credit traceable to the material it
    concerns, rather than to a document total.
    """
    invoice = make_invoice(db, ctx, number="INV-LINE", total=1000.00)
    item = _make_item(db, invoice, 1, 600.00)
    credit = make_credit(db, ctx, number="CN-LINE", total=200.00)

    credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[{
            "invoice_id": invoice.id,
            "invoice_item_id": item.id,
            "amount": 200.00,
        }],
    )
    assert credits.credited_on_invoice_item(db, item.id) == Decimal("200.00")
    assert credits.credited_on_invoice(db, invoice.id) == Decimal("200.00")


def test_a_line_cannot_be_credited_beyond_its_own_value(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-LINEOVER", total=5000.00)
    item = _make_item(db, invoice, 1, 300.00)
    credit = make_credit(db, ctx, number="CN-LINEOVER", total=1000.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{
                "invoice_id": invoice.id,
                "invoice_item_id": item.id,
                "amount": 400.00,
            }],
        )
    assert "more than the line is worth" in str(exc.value)


def test_a_line_from_another_invoice_is_refused(db, ctx):
    first = make_invoice(db, ctx, number="INV-X1", total=1000.00)
    second = make_invoice(db, ctx, number="INV-X2", total=1000.00)
    stray = _make_item(db, second, 1, 500.00)
    credit = make_credit(db, ctx, number="CN-X", total=500.00)

    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{
                "invoice_id": first.id,
                "invoice_item_id": stray.id,
                "amount": 500.00,
            }],
        )
    assert "does not belong to" in str(exc.value)


# ---- Interaction with payments ----------------------------------------------

def test_a_credit_reduces_the_balance_receipt_matching_works_from(db, ctx):
    """
    The second half of finding 13. A credit is money no longer owed, so an
    invoice part-credited and then paid in full used to read as part-unpaid
    indefinitely -- and a receipt settling the credited balance looked like an
    underpayment.
    """
    from app.services.receipt_evidence_service import outstanding_on_invoice

    invoice = make_invoice(db, ctx, number="INV-RECEIPT", total=1150.00)
    assert outstanding_on_invoice(db, invoice) == Decimal("1150.00")

    credit = make_credit(
        db, ctx, number="CN-RECEIPT", total=150.00, credits_invoice_id=invoice.id
    )
    assert credits.allocated_from_credit(db, credit.id) == Decimal("150.00")
    assert outstanding_on_invoice(db, invoice) == Decimal("1000.00")


def test_a_credit_notes_own_balance_is_not_reduced_by_credits(db, ctx):
    """A credit note is not a thing that gets credited; it is the credit."""
    from app.services.receipt_evidence_service import outstanding_on_invoice

    credit = make_credit(db, ctx, number="CN-OWN", total=400.00)
    assert outstanding_on_invoice(db, credit) == Decimal("-400.00")


def test_a_fully_credited_invoice_needs_no_payment(db, ctx):
    from app.services.receipt_evidence_service import outstanding_on_invoice

    invoice = make_invoice(db, ctx, number="INV-ZERO", total=2000.00)
    make_credit(
        db, ctx, number="CN-ZERO", total=2000.00, credits_invoice_id=invoice.id
    )
    assert outstanding_on_invoice(db, invoice) == Decimal("0.00")


# ---- Stock and the original invoice ----------------------------------------

def test_recording_a_credit_note_moves_no_stock(db, ctx):
    """
    A credit note is a financial document. Most are issued for a price
    adjustment or an overcharge, where nothing moved -- and reversing a stock
    movement because a PDF arrived would take material off a site that still
    has it.
    """
    from app.models.stock import StockLedger, UsageLog

    ledger_before = db.query(StockLedger).count()
    usage_before = db.query(UsageLog).count()
    invoice = make_invoice(db, ctx, number="INV-STOCK", total=1000.00)
    make_credit(
        db, ctx, number="CN-STOCK", total=500.00, credits_invoice_id=invoice.id,
        reason="RETURN", stock_return=True,
    )
    # Neither the running balance nor a usage record moved.
    assert db.query(StockLedger).count() == ledger_before
    assert db.query(UsageLog).count() == usage_before


def test_the_credited_invoice_keeps_the_values_the_supplier_issued(db, ctx):
    """
    The adjustment is a separate row. Editing the invoice would destroy the
    pre-credit position, which is the figure the supplier's own statement
    shows.
    """
    invoice = make_invoice(db, ctx, number="INV-KEEP", total=7000.00)
    make_credit(
        db, ctx, number="CN-KEEP", total=1000.00, credits_invoice_id=invoice.id
    )
    db.refresh(invoice)
    assert float(invoice.total_amount) == 7000.00
    assert credits.net_outstanding(db, invoice) == Decimal("6000.00")


# ---- Reasons ----------------------------------------------------------------

def test_a_recorded_reason_is_stored_on_the_credit_note(db, ctx):
    credit = make_credit(
        db, ctx, number="CN-REASON", total=100.00,
        reason="PRICE_ADJUSTMENT", stock_return=False,
    )
    db.refresh(credit)
    assert credit.credit_reason == "PRICE_ADJUSTMENT"
    assert credit.involves_stock_return is False


def test_an_unknown_reason_is_refused():
    with pytest.raises(ValidationError):
        credits.validate_credit_reason("BECAUSE", False)


def test_a_stock_return_flag_with_a_financial_reason_warns_rather_than_blocks():
    """
    Advisory on purpose. A supplier can credit a damaged load that was never
    returned, and adjust a price on material that was; the odd combinations
    are worth saying out loud and not worth blocking a real document over.
    """
    warnings = credits.validate_credit_reason("OVERCHARGE", True)
    assert warnings and "really went back" in warnings[0]


def test_a_return_not_marked_as_one_says_stock_still_needs_capturing():
    warnings = credits.validate_credit_reason("RETURN", False)
    assert warnings and "recorded against the physical movement" in warnings[0]


# ---- Replacing an apportionment --------------------------------------------

def test_replacing_an_apportionment_recalculates_against_the_new_set(db, ctx):
    """
    A correction must not be able to slip past the over-credit check by being
    applied on top of the old allocation.
    """
    first = make_invoice(db, ctx, number="INV-REP-1", total=1000.00)
    second = make_invoice(db, ctx, number="INV-REP-2", total=1000.00)
    credit = make_credit(db, ctx, number="CN-REP", total=1000.00)

    credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[{"invoice_id": first.id, "amount": 1000.00}],
    )
    assert credits.credited_on_invoice(db, first.id) == Decimal("1000.00")

    credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[{"invoice_id": second.id, "amount": 1000.00}],
        replace=True,
    )
    assert credits.credited_on_invoice(db, first.id) == Decimal("0.00")
    assert credits.credited_on_invoice(db, second.id) == Decimal("1000.00")
    assert credits.allocated_from_credit(db, credit.id) == Decimal("1000.00")


def test_the_legacy_single_invoice_column_keeps_pointing_at_the_first_target(db, ctx):
    """
    invoices.credits_invoice_id is kept and keeps working, holding the first
    invoice a credit was applied to -- exactly as migration 0087 left
    invoices.purchase_order_id holding the first confirmed purchase order.
    Clearing it would silently break every existing reader.
    """
    first = make_invoice(db, ctx, number="INV-LEG-1", total=500.00)
    second = make_invoice(db, ctx, number="INV-LEG-2", total=500.00)
    credit = make_credit(db, ctx, number="CN-LEG", total=1000.00)

    credits.allocate_credit(
        db, credit_note_id=credit.id,
        allocations=[
            {"invoice_id": first.id, "amount": 500.00},
            {"invoice_id": second.id, "amount": 500.00},
        ],
    )
    db.refresh(credit)
    assert credit.credits_invoice_id == first.id


# ---- Errors -----------------------------------------------------------------

def test_a_missing_credit_note_is_a_not_found(db):
    with pytest.raises(NotFoundError):
        credits.credit_position(db, uuid.uuid4())


def test_a_missing_invoice_is_a_not_found(db, ctx):
    credit = make_credit(db, ctx, number="CN-404", total=100.00)
    with pytest.raises(NotFoundError):
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[{"invoice_id": uuid.uuid4(), "amount": 100.00}],
        )


def test_a_zero_or_negative_allocation_is_refused(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-Z", total=100.00)
    credit = make_credit(db, ctx, number="CN-Z", total=100.00)
    for amount in (0, -50):
        with pytest.raises(ValidationError):
            credits.allocate_credit(
                db, credit_note_id=credit.id,
                allocations=[{"invoice_id": invoice.id, "amount": amount}],
            )


def test_the_same_target_twice_in_one_request_is_refused(db, ctx):
    invoice = make_invoice(db, ctx, number="INV-DUP", total=1000.00)
    credit = make_credit(db, ctx, number="CN-DUP", total=200.00)
    with pytest.raises(ValidationError) as exc:
        credits.allocate_credit(
            db, credit_note_id=credit.id,
            allocations=[
                {"invoice_id": invoice.id, "amount": 100.00},
                {"invoice_id": invoice.id, "amount": 100.00},
            ],
        )
    assert "appears twice" in str(exc.value)


# ---- API --------------------------------------------------------------------

def test_the_position_endpoint_reports_the_account_credit(client, db, ctx):
    invoice = make_invoice(db, ctx, number="INV-API", total=1000.00)
    credit = make_credit(
        db, ctx, number="CN-API", total=2500.00, credits_invoice_id=invoice.id
    )
    db.commit()

    r = client.get(
        f"/api/v1/credit-notes/{credit.id}/position", headers=ctx["headers"]["owner"]
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["allocated"] == 1000.00
    assert data["unallocated_account_credit"] == 1500.00


def test_the_allocation_endpoint_refuses_an_over_credit(client, db, ctx):
    invoice = make_invoice(db, ctx, number="INV-API2", total=400.00)
    credit = make_credit(db, ctx, number="CN-API2", total=900.00)
    db.commit()

    r = client.post(
        f"/api/v1/credit-notes/{credit.id}/allocations",
        json={"allocations": [{"invoice_id": str(invoice.id), "amount": 900.00}]},
        headers=ctx["headers"]["owner"],
    )
    assert r.status_code == 422
    assert "net negative" in r.text


def test_the_invoice_credits_endpoint_does_not_invite_adding_the_figures(
    client, db, ctx
):
    """
    Credits and payments both reduce what is owed. A screen that puts them in
    a row of equal tiles invites a reader to add them, which double-counts
    the settlement -- the same counting trap the BOQ lifecycle report avoids.
    """
    invoice = make_invoice(db, ctx, number="INV-API3", total=1000.00)
    make_credit(
        db, ctx, number="CN-API3", total=250.00, credits_invoice_id=invoice.id
    )
    db.commit()

    r = client.get(
        f"/api/v1/invoices/{invoice.id}/credits", headers=ctx["headers"]["owner"]
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["credited"] == 250.00
    assert data["net_outstanding_before_payments"] == 750.00
    assert "credited" in data["do_not_sum"]
    assert "double-count" in data["note"]


def test_a_credit_on_an_unreachable_project_is_refused(client, db, ctx):
    """
    A credit note id is a bare UUID with no project in it, so a route that
    resolved the document without checking its project would be a way around
    project isolation for anyone who could guess one.
    """
    outsider = make_user(db, role="SITE_STAFF")
    credit = make_credit(db, ctx, number="CN-ISO", total=100.00)
    db.commit()
    headers = auth(login(client, outsider["email"], outsider["password"]))

    r = client.get(f"/api/v1/credit-notes/{credit.id}/position", headers=headers)
    assert r.status_code in (403, 404)


# ---- Concurrency ------------------------------------------------------------
#
# The read-modify-write race on an invoice's credited total is proved in
# tests/test_concurrency_allocation.py, which already owns the harness for it:
# an engine separate from the test session's, and a `committed` fixture whose
# writes other connections can actually see. The ordinary `db` fixture wraps
# each test in a transaction it rolls back, so two threads racing over rows it
# wrote would race over an empty table and pass without exercising anything.
