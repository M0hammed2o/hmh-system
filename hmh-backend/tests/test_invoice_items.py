"""
Supplier invoice line items, credit notes, and line-to-line reconciliation
-- migrations 0084 and 0085.

What these cover, and why each matters:

  The arithmetic. Every figure on an invoice line is money, and the
  disagreements between what a supplier printed and what the numbers
  actually come to are the whole point of capturing lines at all. These
  tests pin the rule that a printed figure is kept and the disagreement
  reported, never silently corrected.

  Backward compatibility. Every invoice captured before 0084 has no lines,
  and every allocation written by 0083 has no invoice line either. Both must
  keep working and keep meaning what they meant, so both are exercised here
  explicitly rather than assumed.

  Over-allocation on both sides. One delivered line cannot be billed twice,
  and one invoiced line cannot be satisfied by two full deliveries. The
  second direction did not exist before line items and is the easier of the
  two to get wrong.

  The two refusals that cost the most if they ever stop working: a supplier
  statement must never create a liability, and a credit note must reduce
  what is owed rather than increase it.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import PaymentStatus, PaymentType, RecordStatus
from app.models.invoice import Invoice
from app.models.invoice_delivery_link import (
    LINK_CONFIRMED, InvoiceDeliveryAllocation, InvoiceDeliveryLink,
)
from app.models.invoice_item import InvoiceItem
from app.models.payment import Payment
from app.services import invoice_delivery_link_service as links
from app.services import invoice_item_service as svc
from app.services import invoice_service, supplier_statement_service
from tests.conftest import (
    auth, login, make_project, make_site, make_supplier, make_user,
    make_user_project_access,
)

API = "/api/v1"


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
                 supplier=None, project=None, kind="TAX_INVOICE", vat_rate=None):
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=number,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        invoice_date=(_now() - timedelta(days=days_ago)).date(),
        total_amount=total, vat_rate_used=vat_rate,
        status=RecordStatus.DRAFT, document_kind=kind,
        captured_at=_now(), notes=notes, created_at=_now(), updated_at=_now(),
    )
    db.add(invoice); db.commit(); db.refresh(invoice)
    return invoice


def make_delivery(db, ctx, *, reference, days_ago=0, lines=(), unit="bag",
                  supplier=None, project=None):
    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{reference}",
        supplier_delivery_note_number=reference,
        supplier_id=uuid.UUID((supplier or ctx["supplier"])["id"]),
        project_id=uuid.UUID((project or ctx["project"])["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        received_by_user_id=uuid.UUID(ctx["owner"]["id"]),
        delivery_date=_now() - timedelta(days=days_ago),
        delivery_status=RecordStatus.RECEIVED,
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery); db.flush()
    for description, quantity in lines:
        db.add(DeliveryItem(
            id=uuid.uuid4(), delivery_id=delivery.id, description=description,
            quantity_received=quantity, unit=unit, created_at=_now(),
        ))
    db.commit(); db.refresh(delivery)
    return delivery


def confirmed_link(db, ctx, invoice, delivery):
    link = InvoiceDeliveryLink(
        id=uuid.uuid4(), project_id=invoice.project_id, invoice_id=invoice.id,
        delivery_id=delivery.id, status=LINK_CONFIRMED, confidence=None,
        method="manual", created_at=_now(), updated_at=_now(),
    )
    db.add(link); db.commit(); db.refresh(link)
    return link


# ── Line arithmetic ───────────────────────────────────────────────────────────

def test_line_totals_are_derived_from_quantity_and_rate():
    """The ordinary case, and the one every report depends on."""
    result = svc.compute_line(quantity=10, unit_price_excl_vat="862.50", vat_rate="15.00")
    assert result.line_total_excl_vat == Decimal("8625.00")
    assert result.vat_amount == Decimal("1293.75")
    assert result.line_total_incl_vat == Decimal("9918.75")
    assert "line_total_excl_vat" in result.derived


def test_four_decimal_rate_is_not_rounded_before_multiplying():
    """
    A real Build It line: fractions of a cent per unit at a five-figure
    quantity. Rounding the rate to two decimals first would move the line
    total by rands, which is why the column is NUMERIC(14,4).
    """
    result = svc.compute_line(quantity=100000, unit_price_excl_vat="0.0525", vat_rate="15")
    assert result.line_total_excl_vat == Decimal("5250.00")


def test_vat_inclusive_only_line_is_worked_backwards():
    """A till-slip-style line that states only the gross figure."""
    result = svc.compute_line(line_total_incl_vat="1150.00", vat_rate="15.00")
    assert result.line_total_excl_vat == Decimal("1000.00")
    assert result.vat_amount == Decimal("150.00")


def test_vat_amount_without_a_rate_yields_the_rate():
    """The shape of an older scanned invoice: an amount and no percentage."""
    result = svc.compute_line(
        quantity=1, unit_price_excl_vat="2000.00", vat_amount="280.00",
    )
    assert result.vat_rate == Decimal("14.00")


def test_percentage_discount_becomes_an_amount():
    result = svc.compute_line(
        quantity=3, unit_price_excl_vat="100", discount_percent="10", vat_rate="15",
    )
    assert result.discount_amount == Decimal("30.00")
    assert result.line_total_excl_vat == Decimal("270.00")
    assert result.line_total_incl_vat == Decimal("310.50")


def test_a_printed_total_that_does_not_add_up_is_kept_and_reported():
    """
    The rule the whole module turns on. The supplier printed 999.00 for a
    line that comes to 100.00. Overwriting their figure would make the
    record stop matching the paper, and the paper is the evidence.
    """
    result = svc.compute_line(
        quantity=2, unit_price_excl_vat="50", line_total_excl_vat="999.00", vat_rate="15",
    )
    assert result.line_total_excl_vat == Decimal("999.00")
    assert any("does not equal" in w for w in result.warnings)


def test_zero_rated_line_cannot_carry_vat():
    """
    A rate printed beside a zero-rated line is a transcription error.
    Storing it is how a zero-rated line adds 15% to a VAT return, so the
    figure is dropped and the drop is reported.
    """
    result = svc.compute_line(
        quantity=5, unit_price_excl_vat="100", vat_treatment="ZERO_RATED",
        vat_rate="15", vat_amount="75",
    )
    assert result.vat_amount == Decimal("0.00")
    assert result.vat_rate is None
    assert any("cannot carry VAT" in w for w in result.warnings)


def test_historical_invoice_is_rated_at_its_own_vat_rate(db, ctx):
    """
    A 2017 invoice was issued at 14%. Defaulting it to today's 15% would
    restate a historical financial record by an amount nobody authorised.
    """
    invoice = make_invoice(db, ctx, number="OLD-14", total=1140.0, vat_rate=14.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Sand", "quantity": 1, "unit_price_excl_vat": 1000},
    ], uuid.UUID(ctx["owner"]["id"]))
    line = svc.list_items(db, invoice.id)[0]
    assert float(line.vat_rate) == 14.0
    assert float(line.vat_amount) == 140.0


# ── The header stays authoritative ────────────────────────────────────────────

def test_capturing_lines_does_not_change_the_invoice_total(db, ctx):
    """
    The single most important guarantee here. Every existing consumer of
    what a supplier is owed sums invoices.total_amount; if capturing line
    detail could move that figure, adding lines to an old invoice would
    silently shift project spend and supplier balances.
    """
    invoice = make_invoice(db, ctx, number="HDR-1", total=1150.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 500},
    ], uuid.UUID(ctx["owner"]["id"]))
    db.refresh(invoice)
    assert float(invoice.total_amount) == 1150.0
    assert invoice.subtotal_amount is None


def test_lines_that_disagree_with_the_header_are_reported_not_resolved(db, ctx):
    invoice = make_invoice(db, ctx, number="HDR-2", total=1150.0)
    report = svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 500,
         "vat_rate": 15},
    ], uuid.UUID(ctx["owner"]["id"]))
    assert report["state"] == "DISCREPANCY"
    assert report["header_total"] == 1150.0
    assert report["line_total"] == 5750.0
    assert report["difference"] == 4600.0
    db.refresh(invoice)
    assert float(invoice.total_amount) == 1150.0


def test_balanced_lines_report_balanced(db, ctx):
    invoice = make_invoice(db, ctx, number="HDR-3", total=5750.0)
    report = svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 500,
         "vat_rate": 15},
    ], uuid.UUID(ctx["owner"]["id"]))
    assert report["state"] == "BALANCED"
    assert report["difference"] == 0.0


def test_header_only_invoice_reports_no_lines_rather_than_an_error(db, ctx):
    """
    Every invoice captured before migration 0084 is in this state, and it is
    a normal state, not a defect.
    """
    invoice = make_invoice(db, ctx, number="LEGACY-1", total=4000.0)
    report = svc.reconcile_against_header(db, invoice.id)
    assert report["state"] == "NO_LINES"
    assert report["line_count"] == 0
    assert report["difference"] is None


def test_lines_without_amounts_cannot_be_compared_with_the_header(db, ctx):
    """
    A half-captured invoice. Summing only the lines that have figures and
    comparing that with the header would report a discrepancy that is really
    an incomplete capture, and somebody would "fix" the header.
    """
    invoice = make_invoice(db, ctx, number="PART-1", total=5000.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 500,
         "vat_rate": 15},
        {"description": "Note: delivered to gate 3", "line_type": "OTHER"},
    ], uuid.UUID(ctx["owner"]["id"]))
    report = svc.reconcile_against_header(db, invoice.id)
    assert report["state"] == "PARTIAL_LINES"
    assert report["lines_without_amount"] == 1
    assert report["difference"] is None


def test_mixed_vat_treatments_are_reported_separately(db, ctx):
    """
    A single VAT figure cannot show that the zero-rated portion was treated
    as zero-rated, which is exactly what a VAT return turns on.
    """
    invoice = make_invoice(db, ctx, number="VAT-MIX", total=2000.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 1, "unit_price_excl_vat": 1000,
         "vat_rate": 15},
        {"description": "Exported fittings", "quantity": 1,
         "unit_price_excl_vat": 500, "vat_treatment": "ZERO_RATED"},
        {"description": "Transport", "line_total_excl_vat": 450,
         "line_type": "TRANSPORT", "vat_rate": 15},
    ], uuid.UUID(ctx["owner"]["id"]))
    totals = svc.line_totals(db, invoice.id)
    assert totals["by_vat_treatment"]["STANDARD"]["vat"] == 217.5
    assert totals["by_vat_treatment"]["ZERO_RATED"]["vat"] == 0.0
    assert totals["by_line_type"]["TRANSPORT"] == 450.0


# ── Capture mechanics ─────────────────────────────────────────────────────────

def test_lines_are_renumbered_densely_on_capture(db, ctx):
    """
    A supplier's own numbering repeats and skips. The unique index does not,
    so renumbering on capture is what keeps a document with two lines
    labelled "3" from being rejected outright.
    """
    invoice = make_invoice(db, ctx, number="NUM-1", total=100.0)
    svc.replace_items(db, invoice.id, [
        {"description": "A", "line_total_excl_vat": 10},
        {"description": "B", "line_total_excl_vat": 20},
        {"description": "C", "line_total_excl_vat": 30},
    ], uuid.UUID(ctx["owner"]["id"]))
    assert [i.line_number for i in svc.list_items(db, invoice.id)] == [1, 2, 3]


def test_deleting_a_line_renumbers_the_rest(db, ctx):
    invoice = make_invoice(db, ctx, number="NUM-2", total=100.0)
    svc.replace_items(db, invoice.id, [
        {"description": "A", "line_total_excl_vat": 10},
        {"description": "B", "line_total_excl_vat": 20},
        {"description": "C", "line_total_excl_vat": 30},
    ], uuid.UUID(ctx["owner"]["id"]))
    middle = svc.list_items(db, invoice.id)[1]
    svc.delete_item(db, middle.id, uuid.UUID(ctx["owner"]["id"]))
    remaining = svc.list_items(db, invoice.id)
    assert [i.line_number for i in remaining] == [1, 2]
    assert [i.description for i in remaining] == ["A", "C"]


def test_updating_a_quantity_recomputes_the_totals(db, ctx):
    """
    Patching one field in isolation is how a line ends up with a new
    quantity beside a stale total. The service rebuilds the whole line.
    """
    invoice = make_invoice(db, ctx, number="UPD-1", total=100.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 100,
         "vat_rate": 15},
    ], uuid.UUID(ctx["owner"]["id"]))
    line = svc.list_items(db, invoice.id)[0]
    assert float(line.line_total_excl_vat) == 1000.0
    updated = svc.update_item(db, line.id, {"quantity": 5}, uuid.UUID(ctx["owner"]["id"]))
    assert float(updated.line_total_excl_vat) == 500.0
    assert float(updated.vat_amount) == 75.0
    assert float(updated.line_total_incl_vat) == 575.0


def test_a_corrected_line_is_no_longer_marked_as_ai_extracted(db, ctx):
    """
    A reviewer approving a payment needs to see which figures a model read
    and which a person typed. A corrected line is the latter.
    """
    invoice = make_invoice(db, ctx, number="UPD-2", total=100.0)
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 10, "unit_price_excl_vat": 100,
         "source": "AI_EXTRACTED", "extraction_confidence": 0.42},
    ], uuid.UUID(ctx["owner"]["id"]))
    line = svc.list_items(db, invoice.id)[0]
    assert line.source == "AI_EXTRACTED"
    updated = svc.update_item(db, line.id, {"quantity": 9}, uuid.UUID(ctx["owner"]["id"]))
    assert updated.source == "MANUAL"


def test_a_material_line_needs_a_quantity_or_an_amount(db, ctx):
    from app.schemas.invoice_item import InvoiceItemWrite
    with pytest.raises(Exception):
        InvoiceItemWrite(description="Cement", line_type="MATERIAL")
    # The same text as an OTHER line is a heading, which is fine.
    assert InvoiceItemWrite(description="Cement", line_type="OTHER").description == "Cement"


def test_a_blank_description_is_refused(db, ctx):
    invoice = make_invoice(db, ctx, number="DESC-1", total=100.0)
    with pytest.raises(ValidationError, match="description"):
        svc.replace_items(db, invoice.id, [
            {"description": "   ", "line_total_excl_vat": 10},
        ], uuid.UUID(ctx["owner"]["id"]))


def test_a_line_cannot_be_allocated_to_a_project_in_another_company(db, ctx):
    """
    An invoice is scoped to a project; without this check the line would
    not be, which makes a line item a route around project isolation.
    """
    from app.models.company import Company
    from app.models.project import Project

    ours = db.get(Project, uuid.UUID(ctx["project"]["id"]))
    our_company = Company(id=uuid.uuid4(), name=f"Ours {uuid.uuid4().hex[:6]}",
                          created_at=_now(), updated_at=_now())
    their_company = Company(id=uuid.uuid4(), name=f"Theirs {uuid.uuid4().hex[:6]}",
                            created_at=_now(), updated_at=_now())
    db.add_all([our_company, their_company])
    db.flush()
    ours.company_id = our_company.id

    other_owner = make_user(db, role="OWNER")
    foreign_project = make_project(db, other_owner["id"])
    db.get(Project, uuid.UUID(foreign_project["id"])).company_id = their_company.id
    db.commit()

    invoice = make_invoice(db, ctx, number="ISO-1", total=100.0)
    with pytest.raises(ValidationError, match="same company"):
        svc.replace_items(db, invoice.id, [
            {"description": "Cement", "line_total_excl_vat": 10,
             "project_id": uuid.UUID(foreign_project["id"])},
        ], uuid.UUID(ctx["owner"]["id"]))


def test_a_line_split_to_an_unknown_company_is_refused(db, ctx):
    """
    projects.company_id is nullable, and two NULLs compare equal. Allowing
    that would make every project with no company recorded allocatable from
    every other, so an unknown boundary is refused rather than assumed.
    """
    other_owner = make_user(db, role="OWNER")
    foreign_project = make_project(db, other_owner["id"])
    db.commit()
    invoice = make_invoice(db, ctx, number="ISO-2", total=100.0)
    with pytest.raises(ValidationError, match="company recorded"):
        svc.replace_items(db, invoice.id, [
            {"description": "Cement", "line_total_excl_vat": 10,
             "project_id": uuid.UUID(foreign_project["id"])},
        ], uuid.UUID(ctx["owner"]["id"]))


def test_replacing_lines_reports_the_allocations_it_discarded(db, ctx):
    """
    Deleting a line cascades its reconciliation away. Discarding somebody's
    decision silently is worse than the deletion itself.
    """
    invoice = make_invoice(db, ctx, number="DISC-1", total=1000.0)
    delivery = make_delivery(db, ctx, reference="DN-1", lines=[("Cement", 40)])
    svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ], uuid.UUID(ctx["owner"]["id"]))
    line = svc.list_items(db, invoice.id)[0]
    link = confirmed_link(db, ctx, invoice, delivery)
    links.set_allocations(db, link.id, [{
        "delivery_item_id": delivery.items[0].id,
        "invoice_item_id": line.id,
        "allocated_quantity": 40,
    }], uuid.UUID(ctx["owner"]["id"]))

    report = svc.replace_items(db, invoice.id, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ], uuid.UUID(ctx["owner"]["id"]))
    assert report["allocations_discarded"] == 1


# ── Extraction capture ────────────────────────────────────────────────────────

class _Line:
    def __init__(self, **kw):
        for key, value in kw.items():
            setattr(self, key, value)


class _Payload:
    def __init__(self, line_items):
        self.line_items = line_items


def test_non_stock_lines_are_classified_and_cannot_be_delivered(db, ctx):
    """
    Nobody delivers a fuel levy. Matching one against delivered stock would
    count a charge as goods received, so these lines are typed on capture
    and the allocation path refuses them.
    """
    payload = _Payload([
        _Line(description="Cement 42,5N 50kg", quantity=40, unit="bag",
              unit_price=85.0, line_total=3400.0, confidence=0.91, stock_code="CEM425"),
        _Line(description="Transport to site", quantity=None, unit=None,
              unit_price=None, line_total=450.0, confidence=0.80, stock_code=None),
        _Line(description="Fuel levy", quantity=None, unit=None,
              unit_price=None, line_total=38.20, confidence=0.6, stock_code=None),
        _Line(description="Settlement discount", quantity=None, unit=None,
              unit_price=None, line_total=-112.0, confidence=0.5, stock_code=None),
    ])
    rows = svc.rows_from_extraction(payload, source_document_id=None)
    assert [r["line_type"] for r in rows] == [
        "MATERIAL", "TRANSPORT", "FUEL_LEVY", "DISCOUNT",
    ]
    assert rows[0]["extraction_confidence"] == 0.91
    assert all(r["source"] == "AI_EXTRACTED" for r in rows)


def test_a_line_with_no_description_is_dropped_not_invented(db, ctx):
    payload = _Payload([
        _Line(description="  ", quantity=1, unit=None, unit_price=5,
              line_total=5, confidence=0.3, stock_code=None),
    ])
    assert svc.rows_from_extraction(payload) == []


def test_a_second_extraction_does_not_overwrite_checked_lines(db, ctx):
    """
    A re-scan, a retried job or a duplicate upload must not silently replace
    lines a person has since corrected.
    """
    invoice = make_invoice(db, ctx, number="EXT-1", total=3400.0)
    payload = _Payload([
        _Line(description="Cement", quantity=40, unit="bag", unit_price=85,
              line_total=3400, confidence=0.9, stock_code=None),
    ])
    svc.capture_from_extraction(db, invoice.id, payload, uuid.UUID(ctx["owner"]["id"]))
    with pytest.raises(ConflictError, match="already has"):
        svc.capture_from_extraction(db, invoice.id, payload, uuid.UUID(ctx["owner"]["id"]))


def test_an_extraction_with_no_readable_lines_leaves_the_invoice_alone(db, ctx):
    invoice = make_invoice(db, ctx, number="EXT-2", total=3400.0)
    report = svc.capture_from_extraction(
        db, invoice.id, _Payload([]), uuid.UUID(ctx["owner"]["id"]),
    )
    assert report["state"] == "NO_LINES"
    assert svc.list_items(db, invoice.id) == []


# ── Database-level refusals ───────────────────────────────────────────────────

def test_database_refuses_vat_on_a_zero_rated_line(db, ctx):
    """
    The CHECK, not the Python. A code path that bypassed compute_line would
    otherwise be able to put 15% onto a zero-rated line.
    """
    invoice = make_invoice(db, ctx, number="CK-1", total=100.0)
    db.add(InvoiceItem(
        id=uuid.uuid4(), invoice_id=invoice.id, line_number=1,
        description="Exported goods", vat_treatment="ZERO_RATED",
        vat_rate=Decimal("15.00"), vat_amount=Decimal("150.00"),
        line_type="MATERIAL", source="MANUAL",
        created_at=_now(), updated_at=_now(),
    ))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_database_refuses_a_positive_credit_note(db, ctx):
    """
    A credit note with a positive total would increase what is owed instead
    of reducing it, in every sum that already reads invoices.total_amount.
    """
    db.add(Invoice(
        id=uuid.uuid4(), invoice_number="BAD-CREDIT",
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        total_amount=500.0, status=RecordStatus.DRAFT,
        document_kind="CREDIT_NOTE", captured_at=_now(),
        created_at=_now(), updated_at=_now(),
    ))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_database_refuses_two_lines_with_the_same_number(db, ctx):
    invoice = make_invoice(db, ctx, number="CK-3", total=100.0)
    for _ in range(2):
        db.add(InvoiceItem(
            id=uuid.uuid4(), invoice_id=invoice.id, line_number=1,
            description="Cement", line_type="MATERIAL", source="MANUAL",
            created_at=_now(), updated_at=_now(),
        ))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ── Line-to-line reconciliation ───────────────────────────────────────────────

def _invoice_with_lines(db, ctx, number, total, rows):
    invoice = make_invoice(db, ctx, number=number, total=total)
    svc.replace_items(db, invoice.id, rows, uuid.UUID(ctx["owner"]["id"]))
    return invoice, svc.list_items(db, invoice.id)


def test_one_invoice_line_against_one_delivered_line(db, ctx):
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-1", 1000.0, [
        {"description": "Cement 42,5N 50kg", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-L1", lines=[("Cement 42,5N 50kg", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    links.set_allocations(db, link.id, [{
        "delivery_item_id": delivery.items[0].id,
        "invoice_item_id": lines[0].id,
        "allocated_quantity": 40,
    }], uuid.UUID(ctx["owner"]["id"]))

    state = links.invoice_reconciliation(db, invoice.id)
    assert state["state"] == "FULLY_DELIVERED"
    assert state["invoice_lines"][0]["quantity_delivered"] == 40.0
    assert state["invoice_lines"][0]["outstanding_quantity"] == 0.0


def test_one_invoice_line_split_across_two_deliveries(db, ctx):
    """
    A partial delivery: 50 bags invoiced, 30 on Monday and 20 on Friday.
    Neither delivery satisfies the line alone and together they do.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-2", 1250.0, [
        {"description": "Cement", "quantity": 50, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    first = make_delivery(db, ctx, reference="DN-A", days_ago=5, lines=[("Cement", 30)])
    second = make_delivery(db, ctx, reference="DN-B", days_ago=1, lines=[("Cement", 20)])

    link_a = confirmed_link(db, ctx, invoice, first)
    links.set_allocations(db, link_a.id, [{
        "delivery_item_id": first.items[0].id, "invoice_item_id": lines[0].id,
        "allocated_quantity": 30,
    }], uuid.UUID(ctx["owner"]["id"]))
    state = links.invoice_reconciliation(db, invoice.id)
    assert state["invoice_lines"][0]["state"] == "PARTIALLY_DELIVERED"
    assert state["invoice_lines"][0]["outstanding_quantity"] == 20.0

    link_b = confirmed_link(db, ctx, invoice, second)
    links.set_allocations(db, link_b.id, [{
        "delivery_item_id": second.items[0].id, "invoice_item_id": lines[0].id,
        "allocated_quantity": 20,
    }], uuid.UUID(ctx["owner"]["id"]))
    state = links.invoice_reconciliation(db, invoice.id)
    assert state["invoice_lines"][0]["state"] == "FULLY_DELIVERED"
    assert state["state"] == "FULLY_DELIVERED"


def test_two_invoice_lines_against_one_delivered_line(db, ctx):
    """
    One bulk delivered line split between two billed lines. 0083's unique
    index was (link_id, delivery_item_id) and would have refused the second
    row; 0084 widened it to include the invoice line for exactly this.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-3", 1000.0, [
        {"description": "Cement", "quantity": 25, "unit": "bag",
         "unit_price_excl_vat": 25},
        {"description": "Cement", "quantity": 15, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-C", lines=[("Cement", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    links.set_allocations(db, link.id, [
        {"delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[0].id,
         "allocated_quantity": 25},
        {"delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[1].id,
         "allocated_quantity": 15},
    ], uuid.UUID(ctx["owner"]["id"]))
    assert links.delivery_reconciliation(db, delivery.id)["lines"][0]["state"] == "FULLY_INVOICED"


def test_over_allocating_one_invoice_line_is_refused(db, ctx):
    """
    The invoice-side check, which did not exist before line items. Without
    it a line invoiced for 50 could be satisfied by three deliveries of 50
    and the system would report 150 reconciled against a bill for 50.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-4", 1250.0, [
        {"description": "Cement", "quantity": 50, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    first = make_delivery(db, ctx, reference="DN-D", lines=[("Cement", 50)])
    second = make_delivery(db, ctx, reference="DN-E", lines=[("Cement", 50)])

    link_a = confirmed_link(db, ctx, invoice, first)
    links.set_allocations(db, link_a.id, [{
        "delivery_item_id": first.items[0].id, "invoice_item_id": lines[0].id,
        "allocated_quantity": 50,
    }], uuid.UUID(ctx["owner"]["id"]))

    link_b = confirmed_link(db, ctx, invoice, second)
    with pytest.raises(ValidationError, match="more than was invoiced"):
        links.set_allocations(db, link_b.id, [{
            "delivery_item_id": second.items[0].id, "invoice_item_id": lines[0].id,
            "allocated_quantity": 50,
        }], uuid.UUID(ctx["owner"]["id"]))


def test_over_allocating_one_delivered_line_is_still_refused(db, ctx):
    """0083's delivery-side check, unbroken by the line-level addition."""
    first_invoice, first_lines = _invoice_with_lines(db, ctx, "L2L-5a", 500.0, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    second_invoice, second_lines = _invoice_with_lines(db, ctx, "L2L-5b", 500.0, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-F", lines=[("Cement", 40)])

    link_a = confirmed_link(db, ctx, first_invoice, delivery)
    links.set_allocations(db, link_a.id, [{
        "delivery_item_id": delivery.items[0].id, "invoice_item_id": first_lines[0].id,
        "allocated_quantity": 40,
    }], uuid.UUID(ctx["owner"]["id"]))

    link_b = confirmed_link(db, ctx, second_invoice, delivery)
    with pytest.raises(ValidationError, match="more than was ever received"):
        links.set_allocations(db, link_b.id, [{
            "delivery_item_id": delivery.items[0].id,
            "invoice_item_id": second_lines[0].id, "allocated_quantity": 40,
        }], uuid.UUID(ctx["owner"]["id"]))


def test_a_single_request_cannot_split_its_way_past_the_delivery_check(db, ctx):
    """
    Two rows of 30 against a delivered line of 50. Each row passes the
    per-row check on its own, because that check compares against what is
    already committed. The request total is what closes the gap.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-6", 1500.0, [
        {"description": "Cement", "quantity": 30, "unit": "bag",
         "unit_price_excl_vat": 25},
        {"description": "Cement", "quantity": 30, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-G", lines=[("Cement", 50)])
    link = confirmed_link(db, ctx, invoice, delivery)
    with pytest.raises(ValidationError, match="across"):
        links.set_allocations(db, link.id, [
            {"delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[0].id,
             "allocated_quantity": 30},
            {"delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[1].id,
             "allocated_quantity": 30},
        ], uuid.UUID(ctx["owner"]["id"]))


def test_a_transport_charge_cannot_be_reconciled_against_a_delivery(db, ctx):
    invoice, lines = _invoice_with_lines(db, ctx, "L2L-7", 450.0, [
        {"description": "Transport to site", "line_total_excl_vat": 450,
         "line_type": "TRANSPORT"},
    ])
    delivery = make_delivery(db, ctx, reference="DN-H", lines=[("Cement", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    with pytest.raises(ValidationError, match="not material"):
        links.set_allocations(db, link.id, [{
            "delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[0].id,
            "allocated_quantity": 1,
        }], uuid.UUID(ctx["owner"]["id"]))


def test_an_invoice_line_from_another_invoice_is_refused(db, ctx):
    _, foreign_lines = _invoice_with_lines(db, ctx, "L2L-8a", 100.0, [
        {"description": "Cement", "quantity": 1, "unit_price_excl_vat": 100},
    ])
    invoice = make_invoice(db, ctx, number="L2L-8b", total=100.0)
    delivery = make_delivery(db, ctx, reference="DN-I", lines=[("Cement", 1)])
    link = confirmed_link(db, ctx, invoice, delivery)
    with pytest.raises(ValidationError, match="not on this invoice"):
        links.set_allocations(db, link.id, [{
            "delivery_item_id": delivery.items[0].id,
            "invoice_item_id": foreign_lines[0].id, "allocated_quantity": 1,
        }], uuid.UUID(ctx["owner"]["id"]))


def test_header_level_allocation_still_works_for_an_invoice_with_no_lines(db, ctx):
    """
    Backward compatibility with migration 0083. A historical invoice has no
    lines and must still be reconcilable at document level.
    """
    invoice = make_invoice(db, ctx, number="LEGACY-2", total=1000.0)
    delivery = make_delivery(db, ctx, reference="DN-J", lines=[("Cement", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    links.set_allocations(db, link.id, [{
        "delivery_item_id": delivery.items[0].id, "allocated_quantity": 40,
    }], uuid.UUID(ctx["owner"]["id"]))
    allocation = db.query(InvoiceDeliveryAllocation).filter_by(link_id=link.id).one()
    assert allocation.invoice_item_id is None
    assert links.delivery_reconciliation(db, delivery.id)["lines"][0]["state"] == "FULLY_INVOICED"
    assert links.invoice_reconciliation(db, invoice.id)["state"] == "FULLY_DELIVERED"


# ── Units ─────────────────────────────────────────────────────────────────────

def test_tonnes_are_converted_to_kilograms(db, ctx):
    assert links.convert_quantity(1.5, "t", "kg") == (1500.0, "converted tonne to kg")


def test_bags_are_never_converted_to_kilograms(db, ctx):
    """
    A bag of cement is 50kg and a bag of lime is 25kg. Converting would
    silently restate a delivered quantity, so the pair is reported as
    incomparable instead.
    """
    value, basis = links.convert_quantity(50, "bag", "kg")
    assert value is None
    assert "not comparable" in basis


def test_incomparable_units_refuse_a_quantity_allocation(db, ctx):
    invoice, lines = _invoice_with_lines(db, ctx, "UNIT-1", 1000.0, [
        {"description": "Cement", "quantity": 2, "unit": "pallet",
         "unit_price_excl_vat": 500},
    ])
    delivery = make_delivery(db, ctx, reference="DN-K", lines=[("Cement", 100)], unit="kg")
    link = confirmed_link(db, ctx, invoice, delivery)
    with pytest.raises(ValidationError, match="not comparable"):
        links.set_allocations(db, link.id, [{
            "delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[0].id,
            "allocated_quantity": 100,
        }], uuid.UUID(ctx["owner"]["id"]))


def test_one_side_without_a_unit_is_assumed_comparable_and_says_so(db, ctx):
    value, basis = links.convert_quantity(10, "ea", None)
    assert value == 10
    assert "assumed comparable" in basis


# ── Line suggestion ───────────────────────────────────────────────────────────

def test_lines_are_suggested_by_description(db, ctx):
    invoice, lines = _invoice_with_lines(db, ctx, "SUG-1", 2000.0, [
        {"description": "CEMENT 42,5N 50KG BAG", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
        {"description": "RIVER SAND", "quantity": 6, "unit": "m3",
         "unit_price_excl_vat": 180},
    ])
    delivery = make_delivery(db, ctx, reference="DN-L", lines=[
        ("River sand", 6), ("Cement 42.5N 50kg bag", 40),
    ])
    result = links.suggest_line_allocations(
        db, confirmed_link(db, ctx, invoice, delivery).id)
    pairs = {
        (s["invoice_description"], s["delivery_description"])
        for s in result["suggestions"]
    }
    assert ("CEMENT 42,5N 50KG BAG", "Cement 42.5N 50kg bag") in pairs
    assert ("RIVER SAND", "River sand") in pairs


def test_a_suggestion_never_exceeds_what_was_delivered(db, ctx):
    """
    A reviewer who accepts a suggestion as-is must not be able to create an
    over-allocation, so the suggested quantity is already capped.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "SUG-2", 2000.0, [
        {"description": "Cement", "quantity": 100, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-M", lines=[("Cement", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    suggestion = links.suggest_line_allocations(db, link.id)["suggestions"][0]
    assert suggestion["suggested_quantity"] == 40.0
    assert "Invoiced 100 against 40 delivered" in suggestion["notes"]
    # And it saves.
    links.set_allocations(db, link.id, [{
        "delivery_item_id": delivery.items[0].id, "invoice_item_id": lines[0].id,
        "allocated_quantity": suggestion["suggested_quantity"],
    }], uuid.UUID(ctx["owner"]["id"]))


def test_unrelated_lines_are_not_suggested(db, ctx):
    invoice, _ = _invoice_with_lines(db, ctx, "SUG-3", 1000.0, [
        {"description": "Reinforcing mesh Ref 193", "quantity": 10, "unit": "sheet",
         "unit_price_excl_vat": 100},
    ])
    delivery = make_delivery(db, ctx, reference="DN-N", lines=[("Diesel 50ppm", 500)])
    result = links.suggest_line_allocations(
        db, confirmed_link(db, ctx, invoice, delivery).id)
    assert result["suggestions"] == []
    assert len(result["unmatched_invoice_lines"]) == 1
    assert len(result["unmatched_delivery_lines"]) == 1


def test_an_invoice_with_no_lines_says_so_rather_than_suggesting_nothing(db, ctx):
    invoice = make_invoice(db, ctx, number="SUG-4", total=100.0)
    delivery = make_delivery(db, ctx, reference="DN-O", lines=[("Cement", 1)])
    result = links.suggest_line_allocations(
        db, confirmed_link(db, ctx, invoice, delivery).id)
    assert "no material line items" in result["message"]


# ── Credit notes ──────────────────────────────────────────────────────────────

def test_a_credit_note_is_stored_negative(db, ctx):
    from app.schemas.invoice_item import CreditNoteCreate
    credit = invoice_service.create_credit_note(
        db, uuid.UUID(ctx["project"]["id"]),
        CreditNoteCreate(
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            credit_note_number="CN-001", total_amount=500.0,
            reason="12 bags returned, damaged",
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    assert float(credit.total_amount) == -500.0
    assert credit.document_kind == "CREDIT_NOTE"
    assert credit.is_credit_note


def test_a_credit_note_nets_against_the_supplier_balance(db, ctx):
    """
    The reason a credit note is a negative invoice rather than its own
    table: every sum of what is owed already reads invoices.total_amount,
    so one negative row nets through all of them at once.
    """
    from sqlalchemy import func
    from app.schemas.invoice_item import CreditNoteCreate

    make_invoice(db, ctx, number="NET-1", total=2000.0)
    invoice_service.create_credit_note(
        db, uuid.UUID(ctx["project"]["id"]),
        CreditNoteCreate(
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            credit_note_number="CN-002", total_amount=500.0,
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    owed = db.query(func.coalesce(func.sum(Invoice.total_amount), 0)).filter(
        Invoice.project_id == uuid.UUID(ctx["project"]["id"]),
        Invoice.supplier_id == uuid.UUID(ctx["supplier"]["id"]),
    ).scalar()
    assert float(owed) == 1500.0


def test_a_credit_note_cannot_credit_another_suppliers_invoice(db, ctx):
    from app.schemas.invoice_item import CreditNoteCreate
    foreign = make_invoice(db, ctx, number="FGN-1", total=1000.0,
                           supplier=ctx["other_supplier"])
    with pytest.raises(ValidationError, match="same supplier"):
        invoice_service.create_credit_note(
            db, uuid.UUID(ctx["project"]["id"]),
            CreditNoteCreate(
                supplier_id=uuid.UUID(ctx["supplier"]["id"]),
                credit_note_number="CN-003", total_amount=100.0,
                credits_invoice_id=foreign.id,
            ),
            uuid.UUID(ctx["owner"]["id"]),
        )


def test_a_duplicate_credit_note_number_is_refused(db, ctx):
    from app.schemas.invoice_item import CreditNoteCreate
    data = CreditNoteCreate(
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        credit_note_number="CN-004", total_amount=100.0,
    )
    invoice_service.create_credit_note(
        db, uuid.UUID(ctx["project"]["id"]), data, uuid.UUID(ctx["owner"]["id"]))
    with pytest.raises(ConflictError, match="already exists"):
        invoice_service.create_credit_note(
            db, uuid.UUID(ctx["project"]["id"]), data, uuid.UUID(ctx["owner"]["id"]))


def test_returned_material_shows_in_the_material_position(db, ctx):
    from app.schemas.invoice_item import CreditNoteCreate
    invoice, _ = _invoice_with_lines(db, ctx, "RET-1", 1000.0, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    credit = invoice_service.create_credit_note(
        db, uuid.UUID(ctx["project"]["id"]),
        CreditNoteCreate(
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            credit_note_number="CN-005", total_amount=300.0,
            items=[{"description": "Cement", "quantity": 12, "unit": "bag",
                    "unit_price_excl_vat": 25}],
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    position = links.material_position(db, uuid.UUID(ctx["project"]["id"]))
    cement = next(m for m in position["materials"] if "cement" in m["description"].lower())
    assert cement["returned_quantity"] == 12.0
    # Returned material is no longer invoiced to us.
    assert cement["invoiced_quantity"] == 28.0


def test_a_credit_note_is_not_matched_to_a_delivery_note(db, ctx):
    """
    A credit note reverses a purchase; it does not bill for one. Matching it
    against a delivery note would show the same material as paid for twice.
    """
    from app.schemas.invoice_item import CreditNoteCreate
    make_delivery(db, ctx, reference="DN-P", days_ago=1, lines=[("Cement", 40)])
    invoice_service.create_credit_note(
        db, uuid.UUID(ctx["project"]["id"]),
        CreditNoteCreate(
            supplier_id=uuid.UUID(ctx["supplier"]["id"]),
            credit_note_number="CN-006", total_amount=300.0,
        ),
        uuid.UUID(ctx["owner"]["id"]),
    )
    result = links.rematch_project(
        db, uuid.UUID(ctx["project"]["id"]), uuid.UUID(ctx["owner"]["id"]))
    credit = db.query(Invoice).filter_by(invoice_number="CN-006").one()
    assert db.query(InvoiceDeliveryLink).filter_by(invoice_id=credit.id).count() == 0


# ── Material position ─────────────────────────────────────────────────────────

def test_material_position_reports_both_outstanding_sides(db, ctx):
    """
    Invoiced but not delivered is material we have paid for and not
    received; delivered but not invoiced is cost the project does not yet
    know it has. They are different exposures and are reported separately.
    """
    _invoice_with_lines(db, ctx, "POS-1", 1000.0, [
        {"description": "Cement", "quantity": 100, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    make_delivery(db, ctx, reference="DN-Q", lines=[("Cement", 60), ("River sand", 8)])
    position = links.material_position(db, uuid.UUID(ctx["project"]["id"]))
    by_description = {m["description"].lower(): m for m in position["materials"]}

    cement = by_description["cement"]
    assert cement["invoiced_quantity"] == 100.0
    assert cement["delivered_quantity"] == 60.0
    assert cement["outstanding_delivery_quantity"] == 40.0
    assert cement["outstanding_invoicing_quantity"] == 0.0

    sand = by_description["river sand"]
    assert sand["outstanding_invoicing_quantity"] == 8.0
    assert sand["outstanding_delivery_quantity"] == 0.0


def test_material_position_does_not_sum_incompatible_units(db, ctx):
    """
    A material billed in tonnes and delivered in bags is two rows with their
    units stated, not one row whose number means nothing.
    """
    _invoice_with_lines(db, ctx, "POS-2", 1000.0, [
        {"description": "Cement", "quantity": 2, "unit": "tonne",
         "unit_price_excl_vat": 2000},
    ])
    make_delivery(db, ctx, reference="DN-R", lines=[("Cement", 40)], unit="bag")
    position = links.material_position(db, uuid.UUID(ctx["project"]["id"]))
    cement_rows = [m for m in position["materials"] if "cement" in m["description"].lower()]
    assert len(cement_rows) == 2
    assert {r["unit"] for r in cement_rows} == {"tonne", "bag"}


def test_material_position_ignores_non_material_lines(db, ctx):
    _invoice_with_lines(db, ctx, "POS-3", 450.0, [
        {"description": "Transport", "line_total_excl_vat": 450,
         "line_type": "TRANSPORT"},
    ])
    position = links.material_position(db, uuid.UUID(ctx["project"]["id"]))
    assert position["materials"] == []


def test_material_position_is_scoped_to_one_project(db, ctx):
    _invoice_with_lines(db, ctx, "POS-4", 1000.0, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    other = make_invoice(db, ctx, number="POS-5", total=1000.0,
                         project=ctx["other_project"])
    svc.replace_items(db, other.id, [
        {"description": "Imported marble", "quantity": 5, "unit": "m2",
         "unit_price_excl_vat": 200},
    ], uuid.UUID(ctx["owner"]["id"]))
    position = links.material_position(db, uuid.UUID(ctx["project"]["id"]))
    assert all("marble" not in m["description"].lower() for m in position["materials"])


# ── Rematching ────────────────────────────────────────────────────────────────

def test_rematch_is_idempotent(db, ctx):
    """
    Called on every import, so a second run must produce no new rows. The
    unique index is the backstop; this asserts the behaviour above it.
    """
    make_invoice(db, ctx, number="RM-1", notes="Ref delivery note RM-DN-1")
    make_delivery(db, ctx, reference="RM-DN-1", days_ago=1, lines=[("Cement", 40)])
    project_id = uuid.UUID(ctx["project"]["id"])
    actor = uuid.UUID(ctx["owner"]["id"])

    first = links.rematch_project(db, project_id, actor)
    count_after_first = db.query(InvoiceDeliveryLink).filter_by(project_id=project_id).count()
    links.rematch_project(db, project_id, actor)
    assert db.query(InvoiceDeliveryLink).filter_by(
        project_id=project_id).count() == count_after_first
    assert first["links_proposed"] >= 1


def test_rematch_does_not_revive_a_rejected_pair(db, ctx):
    invoice = make_invoice(db, ctx, number="RM-2", notes="Ref delivery note RM-DN-2")
    make_delivery(db, ctx, reference="RM-DN-2", days_ago=1, lines=[("Cement", 40)])
    project_id = uuid.UUID(ctx["project"]["id"])
    actor = uuid.UUID(ctx["owner"]["id"])

    links.rematch_project(db, project_id, actor, auto_confirm_explicit=False)
    link = db.query(InvoiceDeliveryLink).filter_by(invoice_id=invoice.id).first()
    links.reject_link(db, link.id, actor, "Different site")

    links.rematch_project(db, project_id, actor)
    db.refresh(link)
    assert link.status == "REJECTED"
    assert db.query(InvoiceDeliveryLink).filter_by(invoice_id=invoice.id).count() == 1


# ── Supplier statements ───────────────────────────────────────────────────────

def test_statement_reconciliation_creates_no_liability(db, ctx):
    """
    The largest double-count this pipeline could produce from one document.
    A statement lists invoices that are already recorded; posting it would
    create a second liability for every line.
    """
    make_invoice(db, ctx, number="40156", total=4512.30)
    before = db.query(Invoice).count()
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["supplier"]["id"]),
        [{"reference": "INV 40156", "amount": 4512.30},
         {"reference": "40157", "amount": 1208.00}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    assert db.query(Invoice).count() == before
    assert result["liability_created"] is False
    assert result["counts"]["RECORDED"] == 1
    assert result["counts"]["NOT_RECORDED"] == 1


def test_statement_matches_references_the_way_a_person_does(db, ctx):
    """"INV 40156", "inv-40156" and "40156" are one document to everybody
    except a string comparison, and a statement prints whichever form the
    supplier's own system uses."""
    make_invoice(db, ctx, number="40156", total=100.0)
    for reference in ("INV 40156", "inv-40156", "Invoice No. 40156", "40156"):
        result = supplier_statement_service.reconcile(
            db, uuid.UUID(ctx["supplier"]["id"]),
            [{"reference": reference, "amount": 100.0}],
            project_id=uuid.UUID(ctx["project"]["id"]),
        )
        assert result["counts"]["RECORDED"] == 1, reference


def test_statement_reports_an_amount_disagreement(db, ctx):
    make_invoice(db, ctx, number="90001", total=1000.0)
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["supplier"]["id"]),
        [{"reference": "90001", "amount": 1150.0}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    finding = result["findings"][0]
    assert finding["status"] == "AMOUNT_DIFFERS"
    assert finding["difference"] == 150.0


def test_statement_says_when_we_have_already_paid(db, ctx):
    """
    An invoice we hold and have settled, still showing as outstanding on the
    supplier's account. That is their account being behind, and it is not
    evidence that a payment is owed.
    """
    invoice = make_invoice(db, ctx, number="90002", total=1000.0)
    db.add(Payment(
        id=uuid.uuid4(), invoice_id=invoice.id,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        payment_type=PaymentType.SUPPLIER, amount_paid=1000.0, amount=1000.0,
        # NOT NULL in the schema since 0001; the model used to disagree.
        payment_date=_now().date(),
        status=PaymentStatus.PAID, created_at=_now(), updated_at=_now(),
    ))
    db.commit()
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["supplier"]["id"]),
        [{"reference": "90002", "amount": 1000.0}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    assert result["findings"][0]["status"] == "SETTLED_HERE"


def test_a_pending_payment_does_not_count_as_settled(db, ctx):
    """
    A pending payment is a request, not a settlement. Counting one reports
    an invoice as paid before the money moved -- the same mistake as
    trusting a PAID stamp.
    """
    invoice = make_invoice(db, ctx, number="90003", total=1000.0)
    db.add(Payment(
        id=uuid.uuid4(), invoice_id=invoice.id,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        payment_type=PaymentType.SUPPLIER, amount_paid=1000.0, amount=1000.0,
        # NOT NULL in the schema since 0001; the model used to disagree.
        payment_date=_now().date(),
        status=PaymentStatus.PENDING, created_at=_now(), updated_at=_now(),
    ))
    db.commit()
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["supplier"]["id"]),
        [{"reference": "90003", "amount": 1000.0}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    assert result["findings"][0]["status"] == "RECORDED"


def test_statement_reports_what_we_hold_that_it_does_not_mention(db, ctx):
    """How a duplicate capture on our side surfaces."""
    make_invoice(db, ctx, number="90004", total=500.0)
    make_invoice(db, ctx, number="90005", total=700.0)
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["supplier"]["id"]),
        [{"reference": "90004", "amount": 500.0}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    assert [r["invoice_number"] for r in result["not_on_statement"]] == ["90005"]


def test_statement_ageing_rows_are_not_read_as_invoices(db, ctx):
    """
    A statement prints headings, subtotals and ageing buckets. Treating
    "120 DAYS" as an outstanding document would invent a liability.
    """
    class _L:
        def __init__(self, description, line_total):
            self.description, self.line_total = description, line_total

    payload = _Payload([
        _L("Tax Invoice 40156", 4512.30),
        _L("Current", 4512.30),
        _L("30 Days", 0.0),
        _L("120 Days", 0.0),
        _L("TOTAL DUE", 4512.30),
        _L("Balance brought forward", 0.0),
    ])
    rows = supplier_statement_service.statement_lines_from_payload(payload)
    assert [r["reference"] for r in rows] == ["Tax Invoice 40156"]


def test_statement_with_no_lines_is_refused(db, ctx):
    with pytest.raises(ValidationError, match="nothing to reconcile"):
        supplier_statement_service.reconcile(
            db, uuid.UUID(ctx["supplier"]["id"]), [],
            project_id=uuid.UUID(ctx["project"]["id"]),
        )


# ── Document types ────────────────────────────────────────────────────────────

def test_receipt_and_statement_have_their_own_destinations():
    from app.models.enums import AIImportDocumentType
    from app.services import ai_import_routing_service as routing
    assert routing.destination_for(AIImportDocumentType.RECEIPT).key == "expense_and_settled"
    assert routing.destination_for(
        AIImportDocumentType.SUPPLIER_STATEMENT).key == "supplier_reconciliation"


def test_a_statement_is_classified_before_the_invoices_it_lists():
    """
    A statement carries invoice numbers, dates and totals, so almost every
    invoice marker appears on one. Read as an invoice it doubles every line
    it names.
    """
    from app.models.enums import AIImportDocumentType
    from app.services.ai_import_extraction_service import _classify_from_text
    statement = (
        "ACME BUILDING SUPPLIES\n"
        "STATEMENT OF ACCOUNT\n"
        "Date: 31 October 2026\n"
        "Tax Invoice 40156      12 Oct      4 512.30\n"
        "Current   30 Days   60 Days   90 Days\n"
    )
    doc_type, confidence = _classify_from_text(statement)
    assert doc_type == AIImportDocumentType.SUPPLIER_STATEMENT
    assert confidence >= 0.8


def test_a_till_slip_is_not_classified_as_a_tax_invoice():
    """
    A cash sale posted as an invoice becomes an unpaid liability for money
    that has already left the account, and somebody pays it again.
    """
    from app.models.enums import AIImportDocumentType
    from app.services.ai_import_extraction_service import _classify_from_text
    slip = (
        "HARDWARE DEPOT\n"
        "CASH SALE\n"
        "2 x Cement 50kg      R 220.00\n"
        "CASH TENDERED        R 250.00\n"
        "CHANGE DUE           R 30.00\n"
    )
    assert _classify_from_text(slip)[0] == AIImportDocumentType.RECEIPT


def test_a_statement_is_never_postable():
    from app.models.enums import AIImportDocumentType
    from app.services.ai_import_posting_service import _UNSUPPORTED
    message = _UNSUPPORTED[AIImportDocumentType.SUPPLIER_STATEMENT]
    assert "never posted" in message
    assert "second liability" in message


def test_a_credit_note_is_now_postable():
    """It was refused before 0084 because there was nowhere to put it."""
    from app.models.enums import AIImportDocumentType
    from app.services.ai_import_posting_service import _UNSUPPORTED
    assert AIImportDocumentType.SUPPLIER_CREDIT_NOTE not in _UNSUPPORTED


# ── API surface and permissions ───────────────────────────────────────────────

def test_external_invoice_is_captured_without_a_purchase_order(client, db, ctx):
    """
    The primary requirement: no purchase order, quotation, material request
    or requisition has to exist first, and none is created to satisfy a
    workflow.
    """
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={
            "supplier_id": ctx["supplier"]["id"],
            "invoice_number": "EXT-9001",
            "invoice_date": "2026-11-20",
            "total_amount": 5750.0,
            "subtotal_amount": 5000.0,
            "vat_amount": 750.0,
            "payment_terms": "30 days from statement",
            "items": [
                {"description": "Cement 42,5N 50kg", "quantity": 100, "unit": "bag",
                 "unit_price_excl_vat": 50, "vat_rate": 15},
            ],
        },
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["invoice"]["purchase_order_id"] is None
    assert data["line_reconciliation"]["state"] == "BALANCED"

    from app.models.purchase_order import PurchaseOrder
    assert db.query(PurchaseOrder).count() == 0


def test_external_invoice_refuses_an_unknown_supplier_name(client, db, ctx):
    """
    A typed string is how a second "Buildit" appears beside "Build It",
    after which the supplier balance is split across two accounts and
    neither is right.
    """
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={"supplier_name": "Totally New Supplies",
              "invoice_number": "EXT-9002", "total_amount": 100.0},
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 404
    assert "Create the supplier first" in response.json()["message"]


def test_external_invoice_resolves_a_known_supplier_name(client, db, ctx):
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={"supplier_name": "  killarney readymix ",
              "invoice_number": "EXT-9003", "total_amount": 100.0},
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["invoice"]["supplier_id"] == ctx["supplier"]["id"]


def test_capturing_an_external_invoice_searches_for_its_delivery_note(client, db, ctx):
    """
    The matching happens on capture, not on a screen the user has to find
    afterwards.
    """
    make_delivery(db, ctx, reference="40258", days_ago=1, lines=[("32MPa concrete", 6)])
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={"supplier_id": ctx["supplier"]["id"], "invoice_number": "40156",
              "total_amount": 5000.0, "notes": "Ref delivery note 40258"},
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 201, response.text
    proposals = response.json()["data"]["proposed_links"]
    assert len(proposals) == 1
    assert proposals[0]["status"] == "CONFIRMED"
    assert proposals[0]["method"] == "explicit_reference"


def test_invoice_items_endpoints_round_trip(client, db, ctx):
    invoice = make_invoice(db, ctx, number="API-1", total=1150.0)
    put = client.put(
        f"{API}/invoices/{invoice.id}/items",
        json={"items": [
            {"description": "Cement", "quantity": 10, "unit": "bag",
             "unit_price_excl_vat": 100, "vat_rate": 15},
        ]},
        headers=ctx["headers"]["owner"],
    )
    assert put.status_code == 200, put.text

    listed = client.get(f"{API}/invoices/{invoice.id}/items",
                        headers=ctx["headers"]["owner"])
    assert listed.status_code == 200
    item = listed.json()["data"][0]
    assert item["line_total_incl_vat"] == 1150.0
    assert item["delivered_quantity"] == 0.0
    assert item["outstanding_quantity"] == 10.0

    patched = client.patch(f"{API}/invoice-items/{item['id']}",
                           json={"quantity": 5}, headers=ctx["headers"]["owner"])
    assert patched.status_code == 200
    assert patched.json()["data"]["line_total_excl_vat"] == 500.0

    deleted = client.delete(f"{API}/invoice-items/{item['id']}",
                            headers=ctx["headers"]["owner"])
    assert deleted.status_code == 200
    assert deleted.json()["data"]["remaining_lines"] == 0


def test_a_site_user_cannot_change_invoice_lines(client, db, ctx):
    invoice = make_invoice(db, ctx, number="PERM-1", total=100.0)
    response = client.put(
        f"{API}/invoices/{invoice.id}/items",
        json={"items": [{"description": "Cement", "quantity": 1,
                         "unit_price_excl_vat": 100}]},
        headers=ctx["headers"]["site"],
    )
    assert response.status_code == 403


# The isolation boundary these three assert is the one the system actually
# has: check_project_access gives office-level roles (OWNER, OFFICE_ADMIN,
# OFFICE_USER, PROCUREMENT_LEAD, READ_ONLY) access to every project, and
# requires a site-level role to hold an explicit UserProjectAccess row.
# users have no company_id at all, so there is no company dimension to test
# for an office role — see the security findings in CHANGELOG. These routes
# are therefore tested against the boundary that exists, with a site-level
# role that has no access to the project in question.

@pytest.fixture()
def outsider(db, client, ctx):
    """A site-level user with access to no project at all."""
    user = make_user(db, role="SITE_STAFF")
    db.commit()
    return auth(login(client, user["email"], user["password"]))


def test_a_line_from_a_project_the_user_cannot_see_is_refused(client, db, ctx, outsider):
    """
    A line is reachable by its own uuid, so checking the project only on the
    invoice-scoped routes would leave this as a way around project
    isolation.
    """
    invoice, lines = _invoice_with_lines(db, ctx, "PERM-2", 100.0, [
        {"description": "Cement", "quantity": 1, "unit_price_excl_vat": 100},
    ])
    response = client.patch(f"{API}/invoice-items/{lines[0].id}",
                            json={"quantity": 2}, headers=outsider)
    assert response.status_code in (403, 404)


def test_a_line_is_not_readable_from_a_project_the_user_cannot_see(client, db, ctx, outsider):
    invoice, _ = _invoice_with_lines(db, ctx, "PERM-3", 100.0, [
        {"description": "Cement", "quantity": 1, "unit_price_excl_vat": 100},
    ])
    response = client.get(f"{API}/invoices/{invoice.id}/items", headers=outsider)
    assert response.status_code in (403, 404)


def test_material_position_endpoint_is_scoped_by_project_access(client, db, ctx, outsider):
    response = client.get(
        f"{API}/projects/{ctx['project']['id']}/procurement/invoice-delivery/material-position",
        headers=outsider,
    )
    assert response.status_code in (403, 404)


def test_statement_endpoint_is_scoped_by_project_access(client, db, ctx, outsider):
    """
    The statement route is scoped by the project in its body, which is what
    makes its access check meaningful: an unscoped reconciliation would show
    the caller invoices from projects they cannot see.
    """
    response = client.post(
        f"{API}/suppliers/{ctx['supplier']['id']}/statement-reconciliation",
        json={"project_id": ctx["project"]["id"],
              "lines": [{"reference": "1", "amount": 1.0}]},
        headers=outsider,
    )
    assert response.status_code in (403, 404)


def test_rematch_endpoint_is_scoped_by_project_access(client, db, ctx, outsider):
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/invoice-delivery/rematch",
        headers=outsider,
    )
    assert response.status_code in (403, 404)


def test_external_invoice_capture_is_scoped_by_project_access(client, db, ctx, outsider):
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/external-invoices",
        json={"supplier_id": ctx["supplier"]["id"], "invoice_number": "ISO-EXT",
              "total_amount": 100.0},
        headers=outsider,
    )
    assert response.status_code in (403, 404)
    assert db.query(Invoice).filter_by(invoice_number="ISO-EXT").count() == 0


def test_statement_reconciliation_survives_a_supplier_with_no_invoices(db, ctx):
    """
    sum() over an empty sequence returns the int 0, and 0.quantize() raises.
    A supplier whose first statement arrives before any of their invoices are
    captured is exactly the case this feature exists to catch, so it must not
    be the case that breaks.
    """
    result = supplier_statement_service.reconcile(
        db, uuid.UUID(ctx["other_supplier"]["id"]),
        [{"reference": "NEVER-SEEN-1", "amount": 1234.56}],
        project_id=uuid.UUID(ctx["project"]["id"]),
    )
    assert result["our_outstanding_total"] == 0.0
    assert result["counts"]["NOT_RECORDED"] == 1
    assert result["balance_difference"] == 1234.56


def test_credit_note_endpoint_records_a_negative_invoice(client, db, ctx):
    response = client.post(
        f"{API}/projects/{ctx['project']['id']}/procurement/credit-notes",
        json={"supplier_id": ctx["supplier"]["id"], "credit_note_number": "CN-API-1",
              "total_amount": 420.0, "reason": "Short delivery"},
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["total_amount"] == -420.0
    assert response.json()["data"]["document_kind"] == "CREDIT_NOTE"


def test_suggested_lines_endpoint_writes_nothing(client, db, ctx):
    invoice, _ = _invoice_with_lines(db, ctx, "API-SUG", 1000.0, [
        {"description": "Cement", "quantity": 40, "unit": "bag",
         "unit_price_excl_vat": 25},
    ])
    delivery = make_delivery(db, ctx, reference="DN-API", lines=[("Cement", 40)])
    link = confirmed_link(db, ctx, invoice, delivery)
    before = db.query(InvoiceDeliveryAllocation).count()
    response = client.get(
        f"{API}/procurement/invoice-delivery/links/{link.id}/suggested-lines",
        headers=ctx["headers"]["owner"],
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["data"]["suggestions"]) == 1
    assert db.query(InvoiceDeliveryAllocation).count() == before


def test_invoice_proof_pack_includes_its_lines(client, db, ctx):
    """
    The proof pack is what accounting reads before approving a payment. Its
    invoice side was a single total, so it could never show what the money
    was for.
    """
    invoice, _ = _invoice_with_lines(db, ctx, "DET-1", 1150.0, [
        {"description": "Cement", "quantity": 10, "unit": "bag",
         "unit_price_excl_vat": 100, "vat_rate": 15},
    ])
    response = client.get(f"{API}/invoices/{invoice.id}/proof",
                          headers=ctx["headers"]["owner"])
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["document_kind"] == "TAX_INVOICE"
    assert len(data["invoice_items"]) == 1
    assert data["invoice_items"][0]["line_total_incl_vat"] == 1150.0
