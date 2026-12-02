"""
BOQ lifecycle reporting, and the safeguards around posting a receipt.

Two features, one file, because they share the thing they are both defending:
**not counting the same money twice.** The BOQ report does it across lifecycle
stages; the receipt safeguards do it across documents for one purchase.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.enums import RecordStatus
from app.models.invoice import Invoice
from app.models.invoice_item import LINE_MATERIAL, LINE_TRANSPORT, InvoiceItem
from app.services import boq_financial_service as boq_fin
from app.services import receipt_evidence_service as evidence
from tests.conftest import (
    auth,
    login,
    make_boq_item,
    make_item,
    make_lot,
    make_project,
    make_site,
    make_supplier,
    make_user,
)


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def ctx(db, client):
    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    site = make_site(db, project["id"])
    lot = make_lot(db, project["id"], site["id"])
    item = make_item(db, name=f"Cement {uuid.uuid4().hex[:6]}")
    boq_item = make_boq_item(db, project["id"], lot["id"], item["id"])
    supplier = make_supplier(db, name=f"BOQ Supplies {uuid.uuid4().hex[:6]}")
    db.commit()
    return {
        "owner": owner,
        "project": project,
        "site": site,
        "lot": lot,
        "item": item,
        "boq_item": boq_item,
        "supplier": supplier,
        "headers": auth(login(client, owner["email"], owner["password"])),
    }


def _invoice(db, ctx, *, number, total, kind="TAX_INVOICE"):
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=number,
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        project_id=uuid.UUID(ctx["project"]["id"]),
        site_id=uuid.UUID(ctx["site"]["id"]),
        invoice_date=_now().date(), total_amount=total,
        status=RecordStatus.DRAFT, document_kind=kind,
        captured_at=_now(), created_at=_now(), updated_at=_now(),
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


def _line(db, invoice, *, number, excl, incl=None, boq_item_id=None,
          line_type=LINE_MATERIAL, description="Cement"):
    line = InvoiceItem(
        invoice_id=invoice.id, line_number=number, description=description,
        line_total_excl_vat=excl, line_total_incl_vat=incl if incl is not None else excl,
        line_type=line_type, boq_item_id=boq_item_id,
    )
    db.add(line)
    db.commit()
    return line


# ── The non-additive contract ────────────────────────────────────────────────

def test_the_report_names_the_keys_that_must_not_be_added(db, ctx):
    """
    The single most important thing this endpoint returns. A rand that has been
    committed, invoiced and paid exists in three stages at once; a dashboard
    summing them reports three times the spend.
    """
    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    assert "do_not_sum" in report
    assert set(report["do_not_sum"]) >= {"committed_excl_vat", "invoiced_excl_vat", "paid_incl_vat"}
    assert "three times" in report["do_not_sum_note"]
    # And there is no single "total expenditure" key for anyone to grab.
    assert "total_expenditure" not in report
    assert "total_spend" not in report


def test_vat_basis_is_stated_on_every_figure(db, ctx):
    """
    Mixing a VAT-exclusive commitment with a VAT-inclusive payment understates
    cost by about 13%. Each key carries its basis in its name.
    """
    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    assert "vat_note" in report
    for key in report["committed"]:
        if key in ("label", "source"):
            continue
        assert key.endswith("_excl_vat") or key.endswith("_incl_vat"), key


# ── Invoice lines are authoritative for allocated BOQ cost ───────────────────

def test_an_allocated_invoice_line_lands_on_its_boq_item(db, ctx):
    invoice = _invoice(db, ctx, number="INV-B1", total=1150)
    _line(db, invoice, number=1, excl=1000, incl=1150,
          boq_item_id=uuid.UUID(ctx["boq_item"]["boq_item_id"]))

    positions = boq_fin.boq_item_positions(db, uuid.UUID(ctx["project"]["id"]))
    mine = [p for p in positions if str(p.boq_item_id) == ctx["boq_item"]["boq_item_id"]]
    assert mine, "the BOQ item should appear in the report"
    assert float(mine[0].invoiced_excl_vat) == 1000.0
    assert float(mine[0].invoiced_incl_vat) == 1150.0


def test_an_unallocated_line_is_reported_separately_not_dropped(db, ctx):
    """
    A line with no BOQ item is real money. It is reported on its own rather than
    being spread across items by guesswork.
    """
    invoice = _invoice(db, ctx, number="INV-B2", total=1150)
    _line(db, invoice, number=1, excl=1000, incl=1150, boq_item_id=None)

    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    assert report["invoiced"]["unallocated_excl_vat"] == 1000.0
    assert report["invoiced"]["allocated_to_boq_excl_vat"] == 0.0


def test_a_header_only_invoice_keeps_its_total_and_gets_no_invented_allocation(db, ctx):
    """
    Every invoice captured before migration 0084 is header-only. Its value is
    counted in the header total and belongs to no BOQ item — and none is
    invented, which would move real money onto a line nobody chose.
    """
    _invoice(db, ctx, number="INV-HISTORIC", total=5000)

    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    header_only = report["invoiced"]["header_only_invoices"]
    assert header_only["count"] == 1
    assert header_only["total_incl_vat"] == 5000.0
    assert report["invoiced"]["allocated_to_boq_excl_vat"] == 0.0
    assert report["invoiced"]["header_total_incl_vat"] == 5000.0


def test_a_credit_note_reduces_the_boq_item_rather_than_adding_to_it(db, ctx):
    boq_item_id = uuid.UUID(ctx["boq_item"]["boq_item_id"])
    invoice = _invoice(db, ctx, number="INV-B3", total=1150)
    _line(db, invoice, number=1, excl=1000, incl=1150, boq_item_id=boq_item_id)

    credit = _invoice(db, ctx, number="CN-B3", total=-230, kind="CREDIT_NOTE")
    _line(db, credit, number=1, excl=200, incl=230, boq_item_id=boq_item_id)

    positions = boq_fin.boq_item_positions(db, uuid.UUID(ctx["project"]["id"]))
    mine = [p for p in positions if p.boq_item_id == boq_item_id][0]
    assert float(mine.invoiced_excl_vat) == 1000.0
    assert float(mine.credited_excl_vat) == 200.0
    assert float(mine.net_invoiced_excl_vat) == 800.0, "net is what a cost report uses"


def test_a_credit_note_nets_through_the_header_total(db, ctx):
    """
    A credit note is stored with a negative total precisely so that every sum of
    what is owed nets it without a special case.
    """
    _invoice(db, ctx, number="INV-B4", total=1150)
    _invoice(db, ctx, number="CN-B4", total=-230, kind="CREDIT_NOTE")

    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    assert report["invoiced"]["header_total_incl_vat"] == 920.0
    assert report["invoiced"]["credit_notes_incl_vat"] == 230.0


def test_non_stock_charges_are_flagged_on_the_boq_item(db, ctx):
    """
    Transport allocated to a BOQ item is a legitimate project cost but it is not
    material. Showing it inside the material cost without saying so makes a rate
    comparison wrong.
    """
    boq_item_id = uuid.UUID(ctx["boq_item"]["boq_item_id"])
    invoice = _invoice(db, ctx, number="INV-B5", total=1667.50)
    _line(db, invoice, number=1, excl=1000, incl=1150, boq_item_id=boq_item_id)
    _line(db, invoice, number=2, excl=450, incl=517.50, boq_item_id=boq_item_id,
          line_type=LINE_TRANSPORT, description="Transport ZONE 2")

    positions = boq_fin.boq_item_positions(db, uuid.UUID(ctx["project"]["id"]))
    mine = [p for p in positions if p.boq_item_id == boq_item_id][0]
    assert float(mine.non_stock_excl_vat) == 450.0
    assert mine.warnings, "a non-stock charge inside a BOQ item must be called out"


def test_outstanding_liability_is_invoiced_less_payments(db, ctx):
    _invoice(db, ctx, number="INV-B6", total=1150)
    report = boq_fin.project_boq_report(db, uuid.UUID(ctx["project"]["id"]))
    # No payments recorded, so the whole invoice is outstanding.
    assert report["outstanding_liability_incl_vat"] == 1150.0


def test_the_endpoint_checks_project_access(db, client, ctx):
    outsider = make_user(db, role="SITE_STAFF")
    db.commit()
    token = login(client, outsider["email"], outsider["password"])
    r = client.get(
        f"/api/v1/projects/{ctx['project']['id']}/boq-financial-position",
        headers=auth(token),
    )
    assert r.status_code == 403, r.text


def test_the_endpoint_returns_the_report(db, client, ctx):
    r = client.get(
        f"/api/v1/projects/{ctx['project']['id']}/boq-financial-position",
        headers=ctx["headers"],
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert "do_not_sum" in data and "boq_items" in data


# ── Receipt: does the document evidence a payment? ───────────────────────────

class _Payload:
    def __init__(self, raw_text="", **values):
        self.raw_text = raw_text
        self.line_items = []
        self._values = values

    def value(self, name):
        return self._values.get(name)


def test_a_till_slip_establishes_payment():
    payload = _Payload(
        raw_text="CASH SALE  TILL 04  TOTAL 494.32  CASH TENDERED 500.00  CHANGE DUE 5.68",
        total_amount=494.32,
    )
    result = evidence.assess_payment_evidence(payload, document_type="RECEIPT")
    assert result.establishes_payment is True
    assert result.confidence >= 0.8
    assert result.method == "CASH"


def test_a_paid_stamp_alone_does_not_establish_payment():
    """
    The brief is explicit, and the client's batch contains three of these — one
    of them stamped on their own purchase order, which is self-certification.
    """
    payload = _Payload(
        raw_text="PURCHASE ORDER PO-013  Total 10500.00  PAID STAMP 14/8/26",
        total_amount=10500.0,
    )
    result = evidence.assess_payment_evidence(payload)
    assert result.establishes_payment is False
    assert "claim that money moved" in result.reason


def test_a_proforma_requesting_payment_does_not_establish_payment():
    """
    A pro-forma contains the word "payment" and evidences nothing. One in the
    client's batch says "Payment of R3 407.77 is required in advance of delivery".
    """
    payload = _Payload(
        raw_text=(
            "PROFORMA INVOICE  Payment of R3 407.77 is required in advance of delivery. "
            "Proof of payment can be emailed to accounts."
        ),
        total_amount=3407.77,
    )
    result = evidence.assess_payment_evidence(payload)
    assert result.establishes_payment is False
    assert "asks for payment" in result.reason


def test_a_document_with_no_amount_cannot_establish_payment():
    payload = _Payload(raw_text="CASH SALE  CHANGE DUE", total_amount=None)
    result = evidence.assess_payment_evidence(payload)
    assert result.establishes_payment is False


def test_being_classified_a_receipt_is_not_by_itself_evidence():
    """
    The classifier reads layout. It cannot see whether money moved, and treating
    its guess as proof is how an unpaid invoice becomes settled.
    """
    payload = _Payload(raw_text="RECEIPT  Total 100.00", total_amount=100.0)
    result = evidence.assess_payment_evidence(payload, document_type="RECEIPT")
    assert result.establishes_payment is False


@pytest.mark.parametrize(
    "marker",
    ["cash tendered 500.00", "change due 5.68", "auth code 123456", "terminal id 0092"],
)
def test_each_settlement_marker_is_recognised(marker):
    payload = _Payload(raw_text=f"SALE {marker} TOTAL 100.00", total_amount=100.0)
    assert evidence.assess_payment_evidence(payload).establishes_payment is True


# ── Receipt: have we already got this? ───────────────────────────────────────

def test_a_receipt_matching_an_invoice_by_number_is_detected(db, ctx):
    from decimal import Decimal

    invoice = _invoice(db, ctx, number="40118", total=494.32)
    found, basis = evidence.find_matching_invoice(
        db,
        project_id=uuid.UUID(ctx["project"]["id"]),
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        reference="INV 40118",
        total=Decimal("494.32"),
    )
    assert found is not None and found.id == invoice.id
    assert "same document number" in basis


def test_matching_on_amount_alone_needs_a_date_within_the_window(db, ctx):
    """
    Two genuine documents can agree to the cent — the client's batch has two
    pro-formas eleven days apart with identical totals. Amount alone is never
    enough.
    """
    from decimal import Decimal

    _invoice(db, ctx, number="DIFFERENT-1", total=17444.89)
    found, _ = evidence.find_matching_invoice(
        db,
        project_id=uuid.UUID(ctx["project"]["id"]),
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        reference="SOMETHING-ELSE",
        total=Decimal("17444.89"),
        issue_date=(_now() + timedelta(days=11)).date(),
    )
    assert found is None, "11 days apart is outside the window; both documents are real"


def test_an_amount_match_inside_the_window_is_found(db, ctx):
    from decimal import Decimal

    invoice = _invoice(db, ctx, number="SAME-DAY", total=494.32)
    found, basis = evidence.find_matching_invoice(
        db,
        project_id=uuid.UUID(ctx["project"]["id"]),
        supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        reference="NO-NUMBER",
        total=Decimal("494.32"),
        issue_date=_now().date(),
    )
    assert found is not None and found.id == invoice.id
    assert "same amount" in basis


def test_outstanding_counts_only_approved_payments(db, ctx):
    """
    A payment awaiting approval is a request, not money gone. Counting it would
    understate what the business still owes.
    """
    from decimal import Decimal

    from app.models.payment import Payment

    invoice = _invoice(db, ctx, number="INV-PAY", total=1000)
    db.add(Payment(
        id=uuid.uuid4(), project_id=uuid.UUID(ctx["project"]["id"]),
        invoice_id=invoice.id, supplier_id=uuid.UUID(ctx["supplier"]["id"]),
        amount_paid=400, payment_date=_now().date(), status="PENDING",
        payment_type="SUPPLIER", created_at=_now(), updated_at=_now(),
    ))
    db.commit()
    assert evidence.outstanding_on_invoice(db, invoice) == Decimal("1000.00")


def test_a_reference_is_normalised_before_comparison():
    """Suppliers decorate document numbers differently on every reprint."""
    assert evidence._normalise_reference("INV 40118") == evidence._normalise_reference("40118")
    assert evidence._normalise_reference("Tax Invoice No. 040118") == "40118"
    assert evidence._normalise_reference("RECEIPT-#00123") == "123"
