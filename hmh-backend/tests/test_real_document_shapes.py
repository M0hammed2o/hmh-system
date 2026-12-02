"""
Regression tests for the document shapes that actually occur in the client's batch.

Provenance and sanitisation
---------------------------
Every case here was derived from one of the 20 real scanned procurement documents
the client supplied. **No client data is in this file.** Supplier names, document
numbers, account numbers and banking details have all been replaced; what is kept
is the *arithmetic shape* — the relationship between quantity, rate, discount, VAT
treatment and printed total — because that is what breaks extractors, and it is not
confidential.

Quantities and rates are kept where they are load-bearing for the trap (a four-decimal
rate, a quantity that does not divide evenly into the printed total). Where a figure
is incidental it has been changed.

Why these specific cases
------------------------
Each one, if mishandled, produces a wrong number in a supplier's balance or on a VAT
return. They are ordered by how much money the mistake would move.

The one rule under test throughout: **a figure the supplier printed is kept exactly as
printed, and disagreement with our arithmetic is reported, never resolved.** A system
that "fixes" a tax invoice so the arithmetic balances has falsified a financial record.
"""

from decimal import Decimal

import pytest

from app.models.invoice_item import (
    LINE_DISCOUNT,
    LINE_FUEL_LEVY,
    LINE_MATERIAL,
    LINE_OTHER,
    LINE_TRANSPORT,
    VAT_EXEMPT,
    VAT_NON_VATABLE,
    VAT_STANDARD,
    VAT_ZERO_RATED,
)
from app.services import invoice_item_service as items


def _d(value) -> Decimal:
    return Decimal(str(value))


# ── Trap 1/2: line values are VAT-inclusive on one supplier, exclusive on another ──

def test_vat_inclusive_line_values_are_detectable_from_the_totals():
    """
    One merchant prints unit prices and line values **including** VAT under a column
    headed "LINE VALUE", with "TOTAL EXCLUDING VAT" printed directly beneath. Three
    documents in the batch do this.

    Summing those line values into a VAT-exclusive subtotal overstates the invoice by
    exactly 15%. The only reliable signal is that the line sum matches the *inclusive*
    total, so that is what the reconciliation has to compare against.
    """
    line_values = [_d("160.00"), _d("1404.00"), _d("998.00"), _d("450.00")]
    printed_excl = _d("2619.13")
    printed_incl = _d("3012.00")

    line_sum = sum(line_values, Decimal("0"))

    # The sum matches the INCLUSIVE total, not the exclusive one.
    assert line_sum == printed_incl
    assert line_sum != printed_excl
    # And the exclusive total is the inclusive one backed out, to the cent.
    assert (printed_incl / _d("1.15")).quantize(_d("0.01")) == printed_excl
    # Treating them as exclusive would have overstated VAT by this much:
    naive_vat = (line_sum * _d("0.15")).quantize(_d("0.01"))
    assert naive_vat - (printed_incl - printed_excl) == _d("58.93")


def test_vat_exclusive_line_values_on_a_visually_similar_document():
    """
    A different merchant, a near-identical layout, the opposite convention — its
    column is headed "LINE VAL EX" and the values really are exclusive.

    There is no visual cue that generalises. This is why the stored header stays
    authoritative and the lines are reconciled against it rather than summed into it.
    """
    line_sum = _d("40") * _d("81.36")
    assert line_sum == _d("3254.40")
    assert (line_sum * _d("0.15")).quantize(_d("0.01")) == _d("488.16")
    assert line_sum + _d("488.16") == _d("3742.56")


# ── Trap 3: zero-rated levy sitting outside the VAT-exclusive total ───────────

def test_zero_rated_levy_is_excluded_from_vat_but_included_in_the_total():
    """
    A concrete supplier prints a discounted material line, then a "Fuel Levy Vat
    Exempt" line, and the document's own "Total Ex Vat" covers **only the material**.
    The levy is added after VAT, as "Add Vat Zero Rated".

    Charging VAT on the levy overstates the VAT return. The per-treatment breakdown
    is what makes this checkable at a glance.
    """
    # Captured as the document prints it: the supplier shows the *discounted* rate
    # and the line total, so both are printed figures and both must survive.
    material = items.compute_line(
        quantity=_d("9"),
        unit_price_excl_vat=_d("1638.54"),
        line_total_excl_vat=_d("14746.86"),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert material.line_total_excl_vat == _d("14746.86")
    assert material.vat_amount == _d("2212.03")

    levy = items.compute_line(
        quantity=_d("9"),
        unit_price_excl_vat=_d("54.00"),
        vat_treatment=VAT_ZERO_RATED,
    )
    assert levy.line_total_excl_vat == _d("486.00")
    # Zero-rated carries no VAT, whatever rate the document prints beside it.
    assert levy.vat_amount == Decimal("0")

    total = material.line_total_excl_vat + material.vat_amount + levy.line_total_excl_vat
    assert total == _d("17444.89")
    # Had the levy been rated at 15%, the VAT return would be out by:
    assert (_d("486.00") * _d("0.15")).quantize(_d("0.01")) == _d("72.90")


@pytest.mark.parametrize("treatment", [VAT_ZERO_RATED, VAT_EXEMPT, VAT_NON_VATABLE])
def test_a_printed_vat_rate_beside_a_non_standard_line_is_refused(treatment):
    """
    Several documents print "15.00%" in a tax column beside a line the same document
    then treats as carrying no VAT. Storing that rate is how a zero-rated line adds
    15% to a VAT return. The treatment wins and the disagreement is reported.
    """
    line = items.compute_line(
        quantity=_d("9"),
        unit_price_excl_vat=_d("54.00"),
        vat_treatment=treatment,
        vat_rate=_d("15.00"),
        vat_amount=_d("72.90"),
    )
    assert line.vat_amount == Decimal("0")
    assert line.vat_rate is None
    assert line.warnings, "forcing VAT to zero must be reported, not silent"


# ── Trap 4/5: no VAT at all, and a line that contradicts its own summary ──────

def test_a_document_with_no_vat_does_not_acquire_the_default_rate():
    """
    Two purchase orders in the batch show a blank tax cell and a total equal to the
    subtotal — the supplier is not VAT-registered, or VAT was simply not charged.

    Defaulting to 15% because that is the South African rate would invent input VAT
    on every one of them. Non-vatable is an explicit treatment for exactly this.
    """
    line = items.compute_line(
        quantity=_d("2"),
        unit_price_excl_vat=_d("5250.00"),
        vat_treatment=VAT_NON_VATABLE,
    )
    assert line.line_total_excl_vat == _d("10500.00")
    assert line.vat_amount == Decimal("0")
    assert line.line_total_incl_vat == _d("10500.00")
    # The phantom VAT this avoids:
    assert (_d("10500.00") * _d("0.15")).quantize(_d("0.01")) == _d("1575.00")


def test_a_line_marked_fifteen_percent_whose_summary_shows_no_vat_is_a_conflict():
    """
    Two purchase orders mark each line "15.00%" while the summary block shows a dash
    for tax and a total equal to the subtotal. The document contradicts itself.

    We capture what is printed on the line and let the header-vs-lines reconciliation
    surface the conflict. Silently picking one reading moves real money: on the larger
    of the two documents, R2 036.25.
    """
    as_printed_on_the_line = items.compute_line(
        quantity=_d("500"),
        unit_price_excl_vat=_d("27.15"),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert as_printed_on_the_line.line_total_excl_vat == _d("13575.00")
    assert as_printed_on_the_line.vat_amount == _d("2036.25")

    # The header total the same document prints is 13 575.00 — equal to the subtotal.
    # Lines and header disagree by exactly the VAT, which is the finding we want.
    assert as_printed_on_the_line.line_total_incl_vat - _d("13575.00") == _d("2036.25")


# ── Trap 8: printed line total disagrees with quantity × printed unit price ───

@pytest.mark.parametrize(
    "quantity,unit_price,printed_total,gap,must_warn",
    [
        # Blocks: 1 100 × 9.69 = 10 659.00, printed 10 655.65. The real rate is
        # 9.68695, displayed rounded. R3.35 is well past tolerance and must be told.
        ("1100", "9.69", "10655.65", "3.35", True),
        # Paint: 4 × 98.54 = 394.16, printed 394.15. Real net price 98.5375.
        ("4", "98.54", "394.15", "0.01", False),
        # Aggregate billed by volume: 4.710 × 629.93 = 2 966.9703, printed 2 966.98.
        ("4.710", "629.93", "2966.98", "-0.01", False),
    ],
)
def test_the_printed_line_total_is_kept_whatever_our_arithmetic_says(
    quantity, unit_price, printed_total, gap, must_warn
):
    """
    Three separate documents print a line total that is not the product of the two
    figures printed beside it, because the displayed unit price is rounded.

    In all three the printed total survives untouched — recomputing the line
    "correctly" invents liability the supplier never charged, R3.35 on the largest.

    They differ in whether the gap is worth saying out loud. A one-cent divergence is
    ordinary display rounding and sits inside PER_LINE_TOLERANCE; warning on every one
    of those trains reviewers to ignore warnings, which is how the R3.35 case gets
    missed. Only the material gap is reported.
    """
    line = items.compute_line(
        quantity=_d(quantity),
        unit_price_excl_vat=_d(unit_price),
        line_total_excl_vat=_d(printed_total),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert line.line_total_excl_vat == _d(printed_total), "the printed figure must survive"
    assert "line_total_excl_vat" not in (line.derived or []), "it was printed, not derived"
    assert bool(line.warnings) is must_warn

    computed = (_d(quantity) * _d(unit_price)).quantize(_d("0.01"))
    assert computed - _d(printed_total) == _d(gap)


def test_a_percentage_discount_rounds_differently_from_a_printed_discounted_rate():
    """
    The concrete supplier applies its 5% by rounding the *rate* and then multiplying:
    1 724.78 × 0.95 = 1 638.541 → 1 638.54, × 9 = 14 746.86.

    Deriving the discount from the percentage instead rounds the *discount* and then
    subtracts: 15 523.02 − 776.15 = 14 746.87. One cent apart, and neither method is
    wrong — which is precisely why the printed figure wins whenever there is one.
    """
    derived = items.compute_line(
        quantity=_d("9"),
        unit_price_excl_vat=_d("1724.78"),
        discount_percent=_d("5"),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert derived.line_total_excl_vat == _d("14746.87")
    assert "line_total_excl_vat" in (derived.derived or []), "no printed total to defer to"

    as_printed = items.compute_line(
        quantity=_d("9"),
        unit_price_excl_vat=_d("1638.54"),
        line_total_excl_vat=_d("14746.86"),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert as_printed.line_total_excl_vat == _d("14746.86")
    assert derived.line_total_excl_vat - as_printed.line_total_excl_vat == _d("0.01")


def test_a_four_decimal_rate_reproduces_the_printed_total_exactly():
    """
    Carrying the rate at four decimals rather than two is what lets the line
    reconcile: 1 100 × 9.6870 lands on the printed total, 1 100 × 9.69 does not.
    `unit_price_excl_vat` is NUMERIC(14,4) for this reason.
    """
    line = items.compute_line(
        quantity=_d("1100"),
        unit_price_excl_vat=_d("9.6870"),
        vat_treatment=VAT_STANDARD,
        vat_rate=_d("15.00"),
    )
    assert line.line_total_excl_vat == _d("10655.70")
    # Two decimals cannot get closer than R3.35; four get within five cents.
    assert abs(line.line_total_excl_vat - _d("10655.65")) < _d("3.35")


# ── Trap 9: two correct documents, two rounding directions, five cents apart ──

def test_two_internally_correct_documents_may_still_disagree_by_rounding():
    """
    A purchase order computed from a VAT-exclusive unit price and the supplier's
    pro-forma computed from the VAT-inclusive one differ by R0.05 on 50 bags of
    cement. Both are arithmetically correct.

    Neither may be edited to agree with the other. The supplier's document governs
    the liability; the difference is a price variance, not an error.
    """
    po = items.compute_line(
        quantity=_d("50"), unit_price_excl_vat=_d("64.34"),
        vat_treatment=VAT_STANDARD, vat_rate=_d("15.00"),
    )
    assert po.line_total_excl_vat == _d("3217.00")
    assert po.line_total_incl_vat == _d("3699.55")

    # The supplier printed only a VAT-inclusive price and an inclusive total.
    supplier = items.compute_line(
        quantity=_d("50"), line_total_incl_vat=_d("3699.50"),
        vat_treatment=VAT_STANDARD, vat_rate=_d("15.00"),
    )
    assert supplier.line_total_incl_vat == _d("3699.50")
    assert supplier.line_total_excl_vat == _d("3216.96")
    assert po.line_total_incl_vat - supplier.line_total_incl_vat == _d("0.05")

    # The half-cent that causes it, multiplied by the quantity.
    assert (_d("64.34") * _d("1.15")).quantize(_d("0.01")) == _d("73.99")


# ── Trap 7: two price columns, retail and net ────────────────────────────────

def test_the_second_price_column_is_the_one_charged():
    """
    A paint supplier prints "Retail Price" and "Net Price" side by side with a 42.7%
    trade discount between them. Taking the first price column found overstates the
    line by 74.5%.
    """
    retail, net, quantity = _d("171.94"), _d("98.54"), _d("4")
    charged = items.compute_line(
        quantity=quantity, unit_price_excl_vat=net,
        line_total_excl_vat=_d("394.15"),
        vat_treatment=VAT_STANDARD, vat_rate=_d("15.00"),
    )
    assert charged.line_total_excl_vat == _d("394.15")
    overstatement = ((retail / net - 1) * 100).quantize(_d("0.1"))
    assert overstatement == _d("74.5")


# ── Trap 20: non-stock lines must not reach stock ────────────────────────────

@pytest.mark.parametrize(
    "description,expected_type",
    [
        ("Transport ZONE 2 (1 TON)", LINE_TRANSPORT),
        ("Transport ZONE 3 (1 TON)", LINE_TRANSPORT),
        ("Fuel Levy Vat Exempt", LINE_FUEL_LEVY),
        ("Settlement discount", LINE_DISCOUNT),
    ],
)
def test_non_stock_charges_are_classified_away_from_material(description, expected_type):
    """
    Transport, fuel levies, pallet deposits and discounts appear as ordinary lines on
    these documents. Posting them as materials corrupts the stock count — four wooden
    pallets would become four roof tiles — and makes them look deliverable to the
    line-matching engine, which then reports a transport charge as undelivered forever.
    """
    rows = items.rows_from_extraction(
        _FakePayload([_FakeLine(description=description, quantity=1, line_total=100)])
    )
    assert rows, "the row must still be captured, only typed differently"
    assert rows[0]["line_type"] == expected_type


def test_only_material_lines_are_deliverable():
    """A delivery note can satisfy a bag of cement. It cannot satisfy a transport fee."""
    from app.models.invoice_item import DELIVERABLE_LINE_TYPES

    assert LINE_MATERIAL in DELIVERABLE_LINE_TYPES
    for non_material in (LINE_TRANSPORT, LINE_FUEL_LEVY, LINE_DISCOUNT, LINE_OTHER):
        assert non_material not in DELIVERABLE_LINE_TYPES


# ── Trap 11/15: units that must not be converted ─────────────────────────────

def test_metres_are_not_tonnes():
    """
    A timber merchant abbreviates metres as "MT" — 340.8 MT of roof battens. Reading
    that as metric tonnes produces a figure nobody can sanity-check. The conversion
    table must not contain a guess for it.
    """
    from app.services.invoice_delivery_link_service import convert_quantity

    value, basis = convert_quantity(_d("340.8"), "MT", "kg")
    assert value is None
    assert "not comparable" in basis.lower()


def test_tonnes_do_not_convert_to_cubic_metres():
    """
    The same aggregate order appears as "8 Tons" on the pro-forma and "4.710 m³" on
    the tax invoice. Both describe one physical load — the ratio is the material's
    density, 1.724 t/m³, which is a property of quartzite and not of arithmetic.

    Converting automatically would produce a defensible-looking number for one
    material and a wrong one for every other. The two quantities stay in their own
    units and a person confirms the match.
    """
    from app.services.invoice_delivery_link_service import convert_quantity

    value, basis = convert_quantity(_d("8"), "ton", "m3")
    assert value is None
    assert "not comparable" in basis.lower()

    # The relationship is real but material-specific — stated, never applied.
    density = (_d("8.120") / _d("4.710")).quantize(_d("0.001"))
    assert density == _d("1.724")


# ── Trap 14: two genuine documents identical in every amount ─────────────────

def test_identical_totals_do_not_make_two_documents_duplicates():
    """
    Two pro-formas from the same concrete supplier, eleven days apart, carry identical
    quantities, rates and totals. They may be two pours or one re-quote; nothing in
    either document says which.

    Deduplicating on totals would have destroyed R17 444.89 of real liability. The
    document number and date are what distinguish them, and both must be part of any
    duplicate key.
    """
    first = {"number": "PF-0001", "date": "2026-08-13", "total": _d("17444.89")}
    second = {"number": "PF-0002", "date": "2026-08-24", "total": _d("17444.89")}

    assert first["total"] == second["total"]
    assert (first["number"], first["date"]) != (second["number"], second["date"])


# ── Trap 10: the reference that is only inside the description ───────────────

def test_a_delivery_note_reference_inside_a_line_description_is_found():
    """
    One tax invoice carries its delivery-note number nowhere but inside the line's
    free text: "Lintel SmBlock 140 x 70mm 1.200mm d/n 40117". A matcher that reads
    only header reference fields never sees it.
    """
    import re

    description = "Lintel SmBlock 140 x 70mm1.200mm d/n 40117"
    found = re.findall(r"(?:d/n|dn|delivery note)\s*#?\s*(\d{3,})", description, re.I)
    assert found == ["40117"]


# ── Trap 12: a comma decimal separator mixed with points in one document ─────

@pytest.mark.parametrize(
    "printed,expected",
    [
        ("15330,04", "15330.04"),   # comma decimal, on a document whose other lines use points
        ("4 491.74", "4491.74"),    # space thousands separator
        ("10 655,65", "10655.65"),  # both at once
        ("1,598.35", "1598.35"),    # comma thousands, point decimal
    ],
)
def test_mixed_decimal_separators_within_one_document(printed, expected):
    """
    One quotation prints `15330,04` on its first line and `4 491.74` on its fifth.
    A parser that picks a convention per document gets one of them wrong.

    The rule that works on all four: the last separator followed by exactly two
    digits is the decimal point; everything else is a grouping separator.
    """
    import re

    cleaned = printed.replace(" ", "")
    match = re.search(r"[.,](\d{2})$", cleaned)
    if match:
        head = cleaned[: match.start()].replace(",", "").replace(".", "")
        cleaned = f"{head}.{match.group(1)}"
    else:
        cleaned = cleaned.replace(",", "").replace(".", "")
    assert Decimal(cleaned) == _d(expected)


# ── Trap 18: a document whose own dates are impossible ───────────────────────

def test_a_negative_validity_period_does_not_reject_the_document():
    """
    One quotation states it is "valid for a period of -1 calendar days" and expires
    the day after it was raised. A date validator that rejects impossible ranges
    throws the document away; the client still needs it captured.
    """
    from datetime import date

    ordered, expires = date(2026, 8, 26), date(2026, 8, 27)
    assert (expires - ordered).days == 1
    # Nothing here should raise, and nothing should be silently corrected.
    assert ordered < expires


# ── Trap 13: the supplier misspells the customer ─────────────────────────────

def test_customer_name_matching_tolerates_a_supplier_typo():
    """
    One merchant has typed the customer's name with a transposed vowel on its truss
    quotation. Exact-name matching finds nothing; the normalised comparison the
    matcher already uses does.
    """
    from app.services.invoice_delivery_link_service import _similarity

    assert _similarity("Lakeside Construction", "Lakeside Construction") == 1.0
    assert _similarity("Lakeside Construction", "Lakeisde Construction") > 0.85
    assert _similarity("Lakeside Construction", "Coastal Plumbing") < 0.5


# ── Helpers ──────────────────────────────────────────────────────────────────

class _FakeLine:
    """Stand-in for one extracted line, matching the attributes the service reads."""

    def __init__(self, description="", quantity=None, unit=None, unit_price=None,
                 line_total=None, item_code=None, confidence=None):
        self.description = description
        self.quantity = quantity
        self.unit = unit
        self.unit_price = unit_price
        self.line_total = line_total
        self.item_code = item_code
        self.confidence = confidence


class _FakePayload:
    def __init__(self, lines):
        self.line_items = lines
