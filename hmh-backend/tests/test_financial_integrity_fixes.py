"""
Regression tests for the defects an independent financial-integrity audit of
commits 53cf450 and c137523 turned up.

Each test is named for the defect and fails without its fix. Two of the five
were introduced by that work; three were pre-existing and are fixed here
because they move real money.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app.core.exceptions import ValidationError
from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.services import invoice_item_service
from tests.conftest import (
    make_project,
    make_site,
    make_supplier,
    make_user,
)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def ctx(db):
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    supplier = make_supplier(db, name=f"Audit Fix Supplies {uuid.uuid4().hex[:6]}")
    db.commit()
    return {"owner": owner, "project": project, "site": site, "supplier": supplier}


def _invoice(db, ctx, *, number, total, kind="TAX_INVOICE", vat_rate=None):
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=number,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        invoice_date=_now().date(), total_amount=total,
        status=RecordStatus.DRAFT, document_kind=kind, vat_rate_used=vat_rate,
        captured_at=_now(), created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


# ── Finding 1: _release called with two required arguments missing ──────────

def test_release_is_callable_with_the_arguments_the_settlement_path_passes():
    """
    `_release` declares `project_id` and `count_before` keyword-only with no
    defaults. The receipt-settlement error path passed only `entity_type`, so
    the handler for a failed payment raised TypeError instead of the intended
    refusal — turning a recoverable error into a 500 and leaving the claim in
    place, which made the document permanently unpostable.

    Checked by signature rather than by forcing a failure, because the point is
    that every call site agrees with the declaration.
    """
    import ast
    import inspect

    from app.services import ai_import_posting_service as posting

    required = {"entity_type", "project_id", "count_before"}
    signature = inspect.signature(posting._release)
    keyword_only = {
        name for name, p in signature.parameters.items()
        if p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is inspect.Parameter.empty
    }
    assert keyword_only == required, "the declaration changed; update this test"

    source = inspect.getsource(posting)
    tree = ast.parse(source)
    offenders = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_release"
        ):
            passed = {kw.arg for kw in node.keywords if kw.arg}
            if not required.issubset(passed):
                offenders.append((node.lineno, sorted(passed)))
    assert not offenders, f"_release call sites missing required arguments: {offenders}"


# ── Finding 2: the receipt savepoint could not roll back the invoice ────────

def test_the_receipt_path_does_not_claim_a_savepoint_it_cannot_honour():
    """
    `create_invoice` commits before the payment is attempted, and
    `create_payment` commits straight through any enclosing `begin_nested()`.
    A savepoint around the pair rolls back nothing, so the original code's
    promise that "nothing was saved" was false.

    The fix replaces it with explicit compensation. This test pins that the
    savepoint is gone and the compensating path exists, because a future edit
    reintroducing `begin_nested()` here would silently restore the lie.
    """
    import inspect

    from app.services import ai_import_posting_service as posting

    source = inspect.getsource(posting.post_receipt)
    assert "with db.begin_nested()" not in source, (
        "a savepoint cannot make this atomic — create_invoice has already committed"
    )
    assert "_undo_receipt_invoice" in source
    assert hasattr(posting, "_undo_receipt_invoice")


def test_the_compensation_message_names_the_invoice_when_it_cannot_undo():
    """
    If the compensating delete also fails, a committed liability exists for
    money already spent. The number is what somebody needs to find it, so it
    has to be in the message rather than only in the log.
    """
    import inspect

    from app.services import ai_import_posting_service as posting

    source = inspect.getsource(posting._undo_receipt_invoice)
    assert "invoice_number" in source
    assert "second time" in source


# ── Finding 3: over-allocation unchecked while a link is only proposed ──────

def test_confirming_a_link_rechecks_allocations_made_while_it_was_proposed(db, ctx):
    """
    The over-allocation guards only bite once a link is CONFIRMED, which is
    correct while it is a proposal — but nothing re-checked when the status
    moved. So the ordinary path (propose, allocate, confirm) could commit an
    allocation of 200 against 50 delivered.

    Two consequences, both silent: the delivery reports OVER_INVOICED after the
    fact, and a legitimate second invoice for the remaining quantity is refused
    because the 200 is already claimed.
    """
    from app.models.delivery import Delivery, DeliveryItem
    from app.models.invoice_delivery_link import LINK_PROPOSED, InvoiceDeliveryLink
    from app.services import invoice_delivery_link_service as svc

    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{uuid.uuid4().hex[:6]}",
        supplier_delivery_note_number=f"DN-{uuid.uuid4().hex[:6]}",
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        delivery_date=_now(), delivery_status=RecordStatus.APPROVED,
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery)
    db.commit()
    line = DeliveryItem(
        id=uuid.uuid4(), delivery_id=delivery.id, description="Cement",
        quantity_received=50, unit="bag", created_at=_now(),
    )
    db.add(line)
    db.commit()

    invoice = _invoice(db, ctx, number="INV-PROP", total=9000)
    link = InvoiceDeliveryLink(
        id=uuid.uuid4(), project_id=uuid.UUID(ctx["project"]["id"]),
        invoice_id=invoice.id, delivery_id=delivery.id,
        status=LINK_PROPOSED, method="manual", created_at=_now(), updated_at=_now(),
    )
    db.add(link)
    db.commit()

    # Allowed while it is only a proposal — that part is deliberate.
    svc.set_allocations(
        db, link.id,
        [{"delivery_item_id": line.id, "allocated_quantity": 200}],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    # Confirming it is the moment it would become real, and must be refused.
    with pytest.raises(ValidationError) as exc:
        svc.confirm_link(db, link.id, uuid.UUID(ctx["owner"]["id"]))
    assert "50" in str(exc.value) and "200" in str(exc.value)
    db.rollback()


def test_confirming_a_link_with_a_sound_allocation_still_works(db, ctx):
    """The re-check must not refuse the ordinary case."""
    from app.models.delivery import Delivery, DeliveryItem
    from app.models.invoice_delivery_link import (
        LINK_CONFIRMED,
        LINK_PROPOSED,
        InvoiceDeliveryLink,
    )
    from app.services import invoice_delivery_link_service as svc

    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{uuid.uuid4().hex[:6]}",
        supplier_delivery_note_number=f"DN-{uuid.uuid4().hex[:6]}",
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        delivery_date=_now(), delivery_status=RecordStatus.APPROVED,
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery)
    db.commit()
    line = DeliveryItem(
        id=uuid.uuid4(), delivery_id=delivery.id, description="Cement",
        quantity_received=50, unit="bag", created_at=_now(),
    )
    db.add(line)
    db.commit()

    invoice = _invoice(db, ctx, number="INV-PROP-OK", total=1800)
    link = InvoiceDeliveryLink(
        id=uuid.uuid4(), project_id=uuid.UUID(ctx["project"]["id"]),
        invoice_id=invoice.id, delivery_id=delivery.id,
        status=LINK_PROPOSED, method="manual", created_at=_now(), updated_at=_now(),
    )
    db.add(link)
    db.commit()

    svc.set_allocations(
        db, link.id,
        [{"delivery_item_id": line.id, "allocated_quantity": 40}],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    confirmed = svc.confirm_link(db, link.id, uuid.UUID(ctx["owner"]["id"]))
    assert confirmed.status == LINK_CONFIRMED


# ── Finding 4: credit-note lines compared against a negative header ─────────

def test_a_credit_note_with_lines_reconciles_instead_of_reporting_a_false_discrepancy(
    db, ctx
):
    """
    A credit note's header is negative by convention so that every existing
    `sum(total_amount)` nets it. Its lines are positive and cannot be otherwise
    — the schema constrains quantity to gt=0 and the database enforces it.

    Comparing the two directly reported a DISCREPANCY of exactly twice the
    value on every credit note with lines, permanently, in the one state this
    function documents as never auto-resolvable.
    """
    credit = _invoice(db, ctx, number="CN-AUDIT", total=-1150, kind="CREDIT_NOTE")
    invoice_item_service.replace_items(
        db, credit.id,
        [{
            "description": "10 bags returned",
            "quantity": 10,
            "unit_price_excl_vat": 100,
            "vat_rate": 15,
        }],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    result = invoice_item_service.reconcile_against_header(db, credit.id)
    assert result["state"] == "BALANCED", result["message"]
    assert result["difference"] == 0.0


def test_a_tax_invoice_still_reports_a_real_discrepancy(db, ctx):
    """The credit-note fix must not blunt the check for an ordinary invoice."""
    invoice = _invoice(db, ctx, number="INV-REAL-DIFF", total=5000)
    invoice_item_service.replace_items(
        db, invoice.id,
        [{
            "description": "Cement",
            "quantity": 10,
            "unit_price_excl_vat": 100,
            "vat_rate": 15,
        }],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    result = invoice_item_service.reconcile_against_header(db, invoice.id)
    assert result["state"] == "DISCREPANCY"


# ── Finding 5: vat_rate_used accepted everywhere and written nowhere ────────

def test_the_invoice_vat_rate_is_actually_stored(db, ctx):
    """
    `InvoiceCreate` has carried `vat_rate_used` all along and the constructor
    never passed it, so the column fell to its server default of 15.00.

    That default is load-bearing in the other direction: `_build` passes
    `default_vat_rate=invoice.vat_rate_used` specifically so a 14%-era
    historical document is not re-rated at today's rate. The defence never
    engaged, and a 14% invoice would be re-rated at 15% — R10 of input VAT on a
    R1 000 line that nobody was ever charged.
    """
    from app.schemas.invoice import InvoiceCreate
    from app.services import invoice_service

    invoice = invoice_service.create_invoice(
        db, uuid.UUID(ctx["project"]["id"]),
        InvoiceCreate(
            invoice_number=f"INV-VAT14-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            site_id=uuid.UUID(ctx["site"]["id"]),
            invoice_date=_now().date(),
            total_amount=1140.00,
            vat_rate_used=14.00,
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    db.refresh(invoice)
    assert float(invoice.vat_rate_used) == 14.00, (
        "a 14%-era invoice must keep its own rate, not acquire today's default"
    )


def test_a_line_on_a_fourteen_percent_invoice_is_rated_at_fourteen(db, ctx):
    """The consequence of the fix, which is what actually matters."""
    from app.schemas.invoice import InvoiceCreate
    from app.services import invoice_service

    invoice = invoice_service.create_invoice(
        db, uuid.UUID(ctx["project"]["id"]),
        InvoiceCreate(
            invoice_number=f"INV-VAT14B-{uuid.uuid4().hex[:6]}",
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            site_id=uuid.UUID(ctx["site"]["id"]),
            invoice_date=_now().date(),
            total_amount=1140.00,
            vat_rate_used=14.00,
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    invoice_item_service.replace_items(
        db, invoice.id,
        [{"description": "Cement", "quantity": 10, "unit_price_excl_vat": 100}],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()

    items = invoice_item_service.list_items(db, invoice.id)
    assert float(items[0].vat_amount) == 140.00, "derived at 14%, not 15%"
    assert float(items[0].line_total_incl_vat) == 1140.00


# ── Finding 8: a failed line capture leaving an orphaned header ─────────────

def test_a_failed_line_capture_removes_the_header_it_created(db, ctx):
    """
    `create_invoice` commits before the lines are written, so a line that fails
    validation left a committed liability with no lines — while the caller, who
    saw a 400, believed nothing was saved. The corrected retry then collided
    with the invoice number and the document could never be captured properly.
    """
    from app.schemas.invoice_item import ExternalInvoiceCreate
    from app.services import invoice_service

    number = f"INV-ORPHAN-{uuid.uuid4().hex[:6]}"
    other_project = make_project(db, ctx["owner"]["id"])
    db.commit()

    with pytest.raises(Exception):
        invoice_service.create_external_invoice(
            db, uuid.UUID(ctx["project"]["id"]),
            ExternalInvoiceCreate(
                invoice_number=number,
                supplier_id=uuid.UUID(ctx["supplier"]["id"]),
                total_amount=34500.00,
                auto_match=False,
                items=[{
                    "description": "Cement",
                    "quantity": 10,
                    "unit_price_excl_vat": 100,
                    # A project in another company — refused by _build.
                    "project_id": str(other_project["id"]),
                }],
            ),
            uuid.UUID(ctx["owner"]["id"]),
        )
    db.rollback()

    leftover = (
        db.query(Invoice)
        .filter(Invoice.invoice_number == number)
        .first()
    )
    assert leftover is None, (
        "the header must not survive a failed line capture, or the document can "
        "never be captured under its own number"
    )


# ── Finding 6: a zero-rated line left internally inconsistent ──────────────

def test_a_rejected_vat_figure_takes_the_inclusive_total_with_it():
    """
    A zero-rated line printed with a VAT rate had the VAT zeroed — correctly —
    but kept the printed VAT-inclusive total, leaving the row not adding up:
    excl 1 000.00, VAT 0.00, incl 1 150.00.

    `line_totals` then reported R150.00 of VAT inside the inclusive total with
    R0.00 recorded against it, so a VAT return built off the per-treatment
    breakdown was wrong by that much on every such line. The inclusive figure
    was computed from VAT the same document says cannot exist, so it goes too.
    """
    from decimal import Decimal

    from app.models.invoice_item import VAT_ZERO_RATED

    line = invoice_item_service.compute_line(
        quantity=Decimal("10"),
        unit_price_excl_vat=Decimal("100"),
        line_total_excl_vat=Decimal("1000.00"),
        line_total_incl_vat=Decimal("1150.00"),
        vat_treatment=VAT_ZERO_RATED,
        vat_rate=Decimal("15.00"),
        vat_amount=Decimal("150.00"),
    )
    assert line.vat_amount == Decimal("0.00")
    assert line.line_total_excl_vat == Decimal("1000.00")
    assert line.line_total_incl_vat == Decimal("1000.00"), (
        "the row has to add up; a zero-rated line's inclusive total is its exclusive total"
    )
    assert any("replaced" in w for w in line.warnings)


def test_a_zero_rated_line_with_no_printed_vat_is_left_alone():
    """The ordinary case must not acquire a spurious warning."""
    from decimal import Decimal

    from app.models.invoice_item import VAT_ZERO_RATED

    line = invoice_item_service.compute_line(
        quantity=Decimal("9"),
        unit_price_excl_vat=Decimal("54.00"),
        vat_treatment=VAT_ZERO_RATED,
    )
    assert line.vat_amount == Decimal("0.00")
    assert line.line_total_excl_vat == Decimal("486.00")
    assert line.line_total_incl_vat == Decimal("486.00")
    assert not any("replaced" in w for w in line.warnings)


# ── Finding 7: the reverse matching pass re-admitted credit notes ──────────

def test_reverse_matching_does_not_offer_a_credit_note_for_a_delivery(db, ctx):
    """
    The forward pass excludes credit notes — "matching it against a delivery
    note as though it were an invoice would show the material as paid for
    twice" — and the reverse pass did not. A credit note whose notes quoted the
    delivery number scored as an explicit reference, and because rematching
    confirms explicit matches automatically it was linked with nobody looking.
    """
    from app.models.delivery import Delivery
    from app.services import invoice_delivery_link_service as svc

    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{uuid.uuid4().hex[:6]}",
        supplier_delivery_note_number="DN-77",
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        delivery_date=_now(), delivery_status=RecordStatus.APPROVED,
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery)
    db.commit()

    credit = _invoice(db, ctx, number="CN-77", total=-1150, kind="CREDIT_NOTE")
    credit.notes = "10 bags returned, ref DN-77"
    db.commit()

    proposals = svc.propose_for_delivery(
        db, delivery.id, actor_id=uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    linked_invoice_ids = {p.invoice_id for p in proposals}
    assert credit.id not in linked_invoice_ids, (
        "a credit note must never be matched to a delivery note"
    )


# ── Finding 9: boq_item_id accepted without a parent check ─────────────────

def test_a_boq_item_from_another_project_is_refused(db, ctx):
    """
    `boq_item_id` routes money to a cost line and was taken straight from the
    request. A line on project A pointing at project B's BOQ item is counted in
    A's allocated total — the report scopes by the invoice's project — but
    dropped from A's per-item listing, which walks only A's own BOQ items. The
    total and the rows under it then disagree with nothing explaining why.
    """
    from tests.conftest import make_boq_item, make_item, make_lot, make_site as _mk_site

    other_project = make_project(db, ctx["owner"]["id"])
    other_site = _mk_site(db, other_project["id"])
    other_lot = make_lot(db, other_project["id"], other_site["id"])
    item = make_item(db, name=f"Foreign Cement {uuid.uuid4().hex[:6]}")
    foreign_boq = make_boq_item(db, other_project["id"], other_lot["id"], item["id"])
    db.commit()

    invoice = _invoice(db, ctx, number=f"INV-BOQ-{uuid.uuid4().hex[:6]}", total=48000)
    with pytest.raises(ValidationError) as exc:
        invoice_item_service.replace_items(
            db, invoice.id,
            [{
                "description": "Cement",
                "quantity": 10,
                "unit_price_excl_vat": 100,
                "boq_item_id": foreign_boq["boq_item_id"],
            }],
            uuid.UUID(ctx["owner"]["id"]),
        )
    assert "different project" in str(exc.value)
    db.rollback()


def test_a_boq_item_on_the_same_project_is_accepted(db, ctx):
    """The check must not block the ordinary allocation."""
    from tests.conftest import make_boq_item, make_item, make_lot

    lot = make_lot(db, ctx["project"]["id"], ctx["site"]["id"])
    item = make_item(db, name=f"Local Cement {uuid.uuid4().hex[:6]}")
    own_boq = make_boq_item(db, ctx["project"]["id"], lot["id"], item["id"])
    db.commit()

    invoice = _invoice(db, ctx, number=f"INV-BOQ-OK-{uuid.uuid4().hex[:6]}", total=1150)
    invoice_item_service.replace_items(
        db, invoice.id,
        [{
            "description": "Cement",
            "quantity": 10,
            "unit_price_excl_vat": 100,
            "boq_item_id": own_boq["boq_item_id"],
        }],
        uuid.UUID(ctx["owner"]["id"]),
    )
    db.commit()
    items = invoice_item_service.list_items(db, invoice.id)
    assert str(items[0].boq_item_id) == own_boq["boq_item_id"]


# ── Self-review: a stringified enum status matched nothing ────────────────

def _payment(db, ctx, invoice, *, amount, status):
    from app.models.payment import Payment

    row = Payment(
        id=uuid.uuid4(),
        project_id=uuid.UUID(ctx["project"]["id"]),
        invoice_id=invoice.id,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        amount_paid=amount,
        payment_date=_now().date(),
        status=status,
        payment_type="SUPPLIER",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(row)
    db.commit()
    return row


def test_an_approved_payment_reduces_the_outstanding_balance(db, ctx):
    """
    `str(PaymentStatus.APPROVED)` is "PaymentStatus.APPROVED", not "APPROVED",
    so comparing a stringified status against ("APPROVED", "PAID") matched
    nothing and **no payment ever reduced the balance**.

    The consequence is the double payment the receipt safeguards exist to
    prevent: an invoice already settled in full still reported its whole value
    outstanding, so a duplicate receipt was accepted as a partial payment
    rather than refused.

    The original test for this only exercised PENDING, which passes either way.
    That is why it was missed.
    """
    from decimal import Decimal

    from app.models.enums import PaymentStatus
    from app.services import receipt_evidence_service as evidence

    invoice = _invoice(db, ctx, number=f"INV-APPR-{uuid.uuid4().hex[:6]}", total=1000)
    _payment(db, ctx, invoice, amount=400, status=PaymentStatus.APPROVED)

    assert evidence.outstanding_on_invoice(db, invoice) == Decimal("600.00")


def test_a_fully_settled_invoice_shows_nothing_outstanding(db, ctx):
    from decimal import Decimal

    from app.models.enums import PaymentStatus
    from app.services import receipt_evidence_service as evidence

    invoice = _invoice(db, ctx, number=f"INV-PAID-{uuid.uuid4().hex[:6]}", total=1000)
    _payment(db, ctx, invoice, amount=1000, status=PaymentStatus.PAID)

    assert evidence.outstanding_on_invoice(db, invoice) == Decimal("0.00")


def test_a_pending_payment_still_does_not_reduce_the_balance(db, ctx):
    """The other half: a payment awaiting approval is a request, not an outflow."""
    from decimal import Decimal

    from app.models.enums import PaymentStatus
    from app.services import receipt_evidence_service as evidence

    invoice = _invoice(db, ctx, number=f"INV-PEND-{uuid.uuid4().hex[:6]}", total=1000)
    _payment(db, ctx, invoice, amount=400, status=PaymentStatus.PENDING)

    assert evidence.outstanding_on_invoice(db, invoice) == Decimal("1000.00")


def test_the_lifecycle_report_counts_an_approved_payment_as_paid(db, ctx):
    """
    The same bug in the BOQ report showed `paid` as zero and the whole invoiced
    total as still owing, on every project.
    """
    from app.models.enums import PaymentStatus
    from app.services import boq_financial_service as boq_fin

    invoice = _invoice(db, ctx, number=f"INV-LIFE-{uuid.uuid4().hex[:6]}", total=1000)
    _payment(db, ctx, invoice, amount=600, status=PaymentStatus.APPROVED)
    _payment(db, ctx, invoice, amount=150, status=PaymentStatus.PENDING)

    report = boq_fin.project_lifecycle_position(db, uuid.UUID(ctx["project"]["id"]))
    assert report["paid"]["total_incl_vat"] == 600.0
    assert report["paid"]["awaiting_approval_incl_vat"] == 150.0
    assert report["outstanding_liability_incl_vat"] == 400.0
