"""
Reading financial fields off a scanned document.

Every string in these tests is OCR output from the client's own twenty
documents, taken verbatim -- including the damage. Tesseract turns a space
inside a figure into a period, reads "No" as "Ho", and loses a leading 1 off
a five-figure total. Synthetic fixtures written by hand do not contain those,
which is why the previous parser passed its own tests and still returned a
purchase order number of "Box" and a VAT amount of R14 on a document whose
VAT was R1 988.01.

The property under test throughout is not coverage but restraint: a figure
this parser cannot corroborate must not come back at all.
"""

from decimal import Decimal

import pytest

from app.services import pdf_render_service as render
from app.services import scanned_document_parser as parser


# ---- Money ------------------------------------------------------------------

@pytest.mark.parametrize(
    "token,expected",
    [
        # Space-grouped thousands with a point decimal: the common SA form.
        ("13 253.40", Decimal("13253.40")),
        ("11 342.75", Decimal("11342.75")),
        # Comma-grouped thousands, point decimal.
        ("21,476.55", Decimal("21476.55")),
        ("1,701.41", Decimal("1701.41")),
        # Comma decimal, space thousands -- also SA, also in this corpus.
        ("15 709,41", Decimal("15709.41")),
        ("709,41", Decimal("709.41")),
        # Point decimal, point thousands.
        ("1.234,56", Decimal("1234.56")),
        # No separators at all.
        ("1988.01", Decimal("1988.01")),
        ("468.00", Decimal("468.00")),
        # The OCR artefact that matters most: a period where a space belongs.
        # "Total Amount To Pay R15. 709.41" is R15 709.41, not R17.
        ("15. 709.41", Decimal("15709.41")),
        ("13. 253.40", Decimal("13253.40")),
    ],
)
def test_parse_money_reads_every_form_in_the_corpus(token, expected):
    assert parser.parse_money(token) == expected


def test_parse_money_rejects_what_is_not_a_number():
    for junk in ("", "   ", "R", "n/a", None, "Box", "-"):
        assert parser.parse_money(junk) is None


def test_a_period_before_a_space_is_a_misread_space_not_a_decimal():
    """
    The distinction is worth a test of its own: read "15. 709.41" as a
    decimal point and the figure becomes R17, understating a liability by
    three orders of magnitude. A real decimal point is never followed by a
    space, which is what makes this safe to assume.
    """
    assert parser.parse_money("15. 709.41") == Decimal("15709.41")
    assert parser.parse_money("17.44") == Decimal("17.44")


# ---- Identifier masking -----------------------------------------------------

def test_a_vat_registration_number_is_not_a_vat_amount():
    """
    The defect this prevents, measured on the Readymix pro forma: the old
    parser reported vat_amount = 14.0 where the document said R1 988.01.
    A registration number is a long digit string sitting next to the word
    "VAT", and nothing but context tells them apart.
    """
    line = "VAT REG NO: 4000000001"
    assert parser._money_on_line(line) == []


def test_an_account_number_does_not_become_a_subtotal():
    assert parser._money_on_line("Account: 100 200 300") == []
    assert parser._money_on_line("Branch Code: 012 345") == []


def test_po_box_in_an_address_is_not_a_purchase_order_number():
    """
    "PO Box 15245" at the top of the RGG tax invoice is what made the old
    parser report a purchase order number of "Box" -- a reference that
    matches nothing, attached to a real invoice.
    """
    text = "PO Box 15245\n4006 Seatown South Africa\n"
    assert parser._money_on_line("PO Box 15245") == []
    found = parser.extract_document_number(text)
    assert found is None or "BOX" not in str(found.value).upper()


def test_masking_removes_the_identifier_and_keeps_the_amount():
    """
    The Lakeside quotation prints its only total on a line that also
    carries a bank account number. Discarding the whole line loses the
    total; masking the account number keeps it.
    """
    line = "Account Number 9900112233 QUOTE VALID FOR 1 DAY ONLY TOTAL: 24,698.02"
    amounts = parser._money_on_line(line)
    assert Decimal("24698.02") in amounts
    assert Decimal("9900112233") not in amounts


def test_masking_keeps_a_document_number_beside_a_vat_number():
    """
    "Vat No.: 4000000002 Document No 40156" -- one identifier must be
    ignored and the other is the field being looked for.
    """
    found = parser.extract_document_number("Vat No.: 4000000002 Document No 40156")
    assert found is not None
    assert found.value == "40156"


def test_ocr_misreading_no_as_ho_still_masks_the_registration_number():
    """
    The ABC purchase order prints "Vat Ho 4000000003": tesseract read the N
    as an H. Unmasked, that offered a registration number up as a VAT
    amount; reconcile() caught it, but it should not get that far.
    """
    assert parser._money_on_line("Vat Ho 4000000003") == []


# ---- Figures in a table row -------------------------------------------------

def test_two_quantity_columns_are_not_one_number():
    """
    A space inside a figure and a space between two columns look identical.
    The row below has quantity columns "25" and "9"; read as "259" the row
    stops multiplying out and the line item is lost.
    """
    row = "N25mpa19mm 90mm 25 9 m3 1550.11 5 % OR 1472.60 R13. 253.40"
    amounts = parser._money_on_line(row)
    assert Decimal("259") not in amounts
    assert Decimal("25") in amounts and Decimal("9") in amounts
    assert Decimal("13253.40") in amounts


def test_a_digit_inside_a_product_code_is_not_an_amount():
    """Concrete is specified as "N25mpa19mm"; that is not R25 and R19."""
    amounts = parser._money_on_line("N25mpa19mm 90mm 9 m3 1472.60 13253.40")
    assert Decimal("25") not in amounts
    assert Decimal("19") not in amounts


def test_a_rate_is_not_an_amount():
    """"Vat Amount 15% R 1988.01" -- the 15 is a rate."""
    amounts = parser._money_on_line("Vat Amount 15% R 1988.01")
    assert amounts == [Decimal("1988.01")]


# ---- Line items -------------------------------------------------------------

def test_a_line_item_is_kept_only_when_its_own_figures_multiply_out():
    row = "N25mpa19mm 90mm 25 9 m3 1550.11 5 % OR 1472.60 R13. 253.40"
    items, warnings = parser.extract_line_items([row])
    assert len(items) == 1
    item = items[0]
    assert item["quantity"] == Decimal("9")
    assert item["unit_price"] == Decimal("1472.60")
    assert item["line_total"] == Decimal("13253.40")
    assert item["quantity"] * item["unit_price"] == item["line_total"]
    assert "N25mpa19mm" in item["description"]
    assert warnings == []


def test_a_row_that_does_not_multiply_out_is_reported_not_recorded():
    """
    A wrong digit in a quantity is a wrong quantity of cement received.
    Rows that fail their own arithmetic are surfaced as warnings so an
    operator knows the table was read, and dropped so nothing posts.
    """
    items, warnings = parser.extract_line_items(
        ["Cement 42.5N 50kg bags 12 ea 98.00 7777.00"]
    )
    assert items == []
    assert warnings and "do not multiply out" in warnings[0]


def test_a_table_header_is_not_a_line_item():
    header = "Code Description ary Unit Price Disc% Tax Nett Price"
    items, _ = parser.extract_line_items([header])
    assert items == []


# ---- Totals reconciliation --------------------------------------------------

def _fields(sub=None, vat=None, total=None):
    f = parser.ScannedFields()
    if sub is not None:
        f.subtotal = parser.Found(Decimal(sub), 0.8, "sub")
    if vat is not None:
        f.vat_amount = parser.Found(Decimal(vat), 0.8, "vat")
    if total is not None:
        f.total_amount = parser.Found(Decimal(total), 0.8, "total")
    return f


def test_three_totals_that_agree_corroborate_each_other():
    f = _fields("11342.75", "1701.41", "13044.16")
    parser.reconcile(f)
    assert f.review_reasons == []
    assert f.subtotal.value == Decimal("11342.75")
    assert f.total_amount.value == Decimal("13044.16")
    assert f.subtotal.confidence > 0.8      # raised by agreeing


def test_a_misread_digit_withdraws_all_three_figures():
    """
    Purchase order batch document 10 reads "Sub Total 12,800.00" and "Total
    72,800.00" -- a misread leading digit. Reporting the total would record
    a liability seven times the real one, and nothing on the page says which
    of the two numbers is wrong, so neither is reported.
    """
    f = _fields("12800.00", None, "72800.00")
    parser.reconcile(f)
    assert f.subtotal is None
    assert f.total_amount is None
    assert f.needs_review
    assert any("not a VAT rate" in r for r in f.review_reasons)


def test_a_zero_rated_levy_explains_the_gap_rather_than_breaking_it():
    """
    Both Readymix pro formas carry an exempt fuel levy, so the total is
    subtotal plus VAT plus the levy. Insisting on subtotal + VAT == total
    rejects a document that is perfectly consistent -- and Readymix is the
    client's commonest supplier.
    """
    f = _fields("13253.40", "1988.01", "15709.41")
    parser.reconcile(f, [Decimal("468.00")])
    assert f.review_reasons == []
    assert f.zero_rated_amount == Decimal("468.00")
    assert f.total_amount.value == Decimal("15709.41")


def test_an_unexplained_gap_is_still_refused():
    """The levy has to be *on the document*, not inferred to make sums work."""
    f = _fields("13253.40", "1988.01", "15709.41")
    parser.reconcile(f, [])                 # nothing marked exempt on the page
    assert f.total_amount is None
    assert f.needs_review


def test_only_the_misread_vat_line_is_withheld_when_the_pair_agrees():
    """
    The Lakeside quotation reads 21,476.55 / 3,220.47 / 24,698.02. The
    subtotal grossed up at 15% is 24,698.03, so that pair is sound and the
    VAT line lost a digit. Withdrawing all three would throw away two good
    numbers to punish one bad one.
    """
    f = _fields("21476.55", "3220.47", "24698.02")
    parser.reconcile(f)
    assert f.vat_amount is None
    assert f.subtotal.value == Decimal("21476.55")
    assert f.total_amount.value == Decimal("24698.02")
    assert any("does not fit" in r for r in f.review_reasons)


def test_a_figure_that_is_not_a_vat_rate_is_not_a_vat_amount():
    f = _fields("11342.75", "4000000003", "13044.16")
    parser.reconcile(f)
    assert f.vat_amount is None
    assert any("not a VAT rate" in r for r in f.review_reasons)


def test_a_total_below_the_subtotal_is_refused():
    f = _fields("10000.00", None, "9000.00")
    parser.reconcile(f)
    assert f.subtotal is None and f.total_amount is None
    assert f.needs_review


def test_no_total_means_review_even_with_everything_else_read():
    f = _fields("1000.00", "150.00", None)
    parser.reconcile(f)
    assert f.needs_review
    assert any("No document total" in r for r in f.review_reasons)


def test_vat_is_never_computed_from_the_subtotal():
    """
    A VAT amount that was not read off the page must stay empty. Deriving
    it puts a number the supplier never wrote into the ledger.
    """
    f = _fields("1000.00", None, "1150.00")
    parser.reconcile(f)
    assert f.vat_amount is None
    assert any("left empty rather than computed" in w for w in f.warnings)


# ---- Classification ---------------------------------------------------------

def test_a_pro_forma_is_not_a_tax_invoice():
    doc_type, confidence = parser.classify("Pro-Forma Invoice P70001\nDate Sent: 24/Aug/2026")
    assert doc_type == "PRO_FORMA_INVOICE"
    assert confidence > 0.8


def test_a_footer_disclaimer_does_not_turn_a_quotation_into_an_invoice():
    """
    The Buildmart quotation carries "PLEASE NOTE THIS IS NOT A VAT INVOICE" in
    its small print. Counted as a mention of "invoice", that files a
    quotation in accounts payable and creates a liability that does not
    exist.
    """
    text = (
        "Buildmart Central\nThe Building Company\nQUOTATION\n"
        "NO GOODS TO BE SUPPLIED ON THIS DOCUMENT\n"
        "QUOTE EXPIRES 27/08/2026\n"
        + "\n" * 20
        + "PLEASE NOTE THIS IS NOT A VAT INVOICE\n"
    )
    doc_type, _ = parser.classify(text)
    assert doc_type == "QUOTATION"


def test_a_purchase_order_is_recognised_through_ocr_damage():
    doc_type, _ = parser.classify("PURCHASE ORDER\nWorvale Construction And Cis\nDate 01.09.2026")
    assert doc_type == "PURCHASE_ORDER"


# ---- Supplier ---------------------------------------------------------------

OWN = ["Norvale Construction and Civils"]


def test_the_issuer_is_read_from_the_masthead():
    text = (
        "Pro-Forma Invoice P70001\n"
        "Readymix Concrete Supplies (Pty) Ltd\n"
        "Standard Bank Westville\n"
    )
    found = parser.extract_supplier(text, OWN)
    assert found is not None
    assert "Readymix" in found.value


@pytest.mark.parametrize(
    "mangled",
    [
        "Worvale Construction And Cis",
        "Norv Const And Cis",
        "Worvale Construction And Civis",
        "Norvale Construction and Civils",
    ],
)
def test_the_buyers_own_name_is_never_the_supplier_however_ocr_mangles_it(mangled):
    """
    Four purchase orders in the batch print the buyer's name in the
    masthead, and tesseract mangles it differently each time. A plain
    substring test recognises none of them, so all four reported the buyer
    as the supplier -- on the buyer's own paperwork.
    """
    assert parser._is_own_company(mangled, parser._register_own_names(OWN))


def test_on_a_purchase_order_the_counterparty_comes_from_deliver_to():
    """
    The buyer issues its own purchase orders, so the masthead is the buyer
    and the supplier is the addressee.
    """
    text = (
        "PURCHASE ORDER\n"
        "Worvale Construction And Cis\n"
        "Document No : PO - 022\n"
        "Deliver to\n"
        "ABC BLOCKS\n"
        "Northfield\n"
    )
    found = parser.extract_supplier(text, OWN, document_type="PURCHASE_ORDER")
    assert found is not None
    assert "ABC" in found.value


def test_a_street_address_is_not_a_company_name():
    text = "PURCHASE ORDER\n361 Mont Blanc\n51 OR Tambo Parade\n"
    found = parser.extract_supplier(text, OWN)
    assert found is None or "Mont Blanc" not in found.value


def test_a_document_title_sharing_the_line_does_not_disqualify_the_issuer():
    """
    The RGG invoice prints "Riverbend Aggregates (Pty) Ltd Reg No
    2001/029388/07 TAX INVOICE" as one OCR line. Rejecting it for
    containing "invoice" discards the only line naming the issuer.
    """
    text = (
        "VAT Registration Number: 4000000004\n"
        "Riverbend Aggregates (Pty) Ltd Reg No 2001/029388/07 TAX INVOICE\n"
    )
    found = parser.extract_supplier(text, OWN)
    assert found is not None
    assert "Riverbend" in found.value


# ---- Dates ------------------------------------------------------------------

@pytest.mark.parametrize(
    "line,expected",
    [
        ("Date Sent: 24/Aug/2026 08:55:20", "2026-08-24"),
        ("Date 01.09.2026", "2026-09-01"),
        ("Invoice Date 23-09-2026", "2026-09-23"),
        ("Date 07.09.26", "2026-09-07"),
        ("Date: 14.09.2026", "2026-09-14"),
    ],
)
def test_dates_are_read_day_first_as_south_african_paperwork_writes_them(line, expected):
    found = parser.extract_date(line)
    assert found is not None
    assert found.value == expected


def test_an_impossible_date_is_not_returned():
    assert parser.extract_date("Date 45.99.2026") is None


# ---- Whole-document behaviour -----------------------------------------------

def test_a_document_with_no_readable_text_goes_to_review():
    """
    Two of the twenty are handwritten and OCR returns nothing from them.
    That must read as "a person must capture this", not as a document with
    no values worth recording.
    """
    fields = parser.parse_scanned_document("", own_company_names=OWN)
    assert fields.needs_review
    assert fields.total_amount is None
    assert any("handwritten" in r for r in fields.review_reasons)


def test_a_whole_pro_forma_with_an_exempt_levy_reads_end_to_end():
    """
    One whole document, verbatim from tesseract, including its damage:
    "R15. 709.41" for the amount due and an exempt fuel levy that makes the
    three headline figures fail a naive sum.
    """
    text = (
        "Pro-Forma Invoice P70001\n"
        "Date Sent: 24/Aug/2026 08:55:20\n"
        "Norvale Construction and Civils\n"
        "Readymix Concrete Supplies (Pty) Ltd\n"
        "Standard Bank Westville\n"
        "Account: 100 200 300\n"
        "Branch Code: 012 345\n"
        "N25mpa19mm 90mm 25 9 m3 1550.11 5 % OR 1472.60 R13. 253.40\n"
        "Fuel Levy Vat Exempt 9 m3 R52.00 0% R52.00 R 468.00\n"
        "Total Ex Vat R13 253.40\n"
        "Vat Amount 15% R 1988.01\n"
        "Add Vat Zero Rated R 468.00\n"
        "Total Inc Vat R15 709.41\n"
        "Total Amount To Pay R15. 709.41\n"
    )
    f = parser.parse_scanned_document(text, own_company_names=OWN)

    assert f.document_type == "PRO_FORMA_INVOICE"
    assert f.document_number.value == "P-70001"
    assert f.document_date.value == "2026-08-24"
    assert "Readymix" in f.supplier_name.value
    assert f.subtotal.value == Decimal("13253.40")
    assert f.vat_amount.value == Decimal("1988.01")
    assert f.total_amount.value == Decimal("15709.41")
    assert f.zero_rated_amount == Decimal("468.00")
    assert not f.needs_review
    # The priced concrete row, proven by its own arithmetic.
    assert any(i["line_total"] == Decimal("13253.40") for i in f.line_items)


def test_an_invoice_and_its_purchase_order_agree_on_the_total():
    """
    PO-044 and invoice 40156 are the pair the client asked to have checked.
    Both OCR to a subtotal of 429.84 and a total of 494.32, which is 429.84
    grossed up at 15% -- so the invoice matches the order it belongs to, and
    the parser reaches that conclusion from the documents rather than from a
    hardcoded expectation.
    """
    po = parser.parse_scanned_document(
        "PURCHASE ORDER\nDocument No : PO -044\nDate 26.08.2026\n"
        "Deliver to\nNORTHVALE\nSub Total 429.84\nTotal 494.32\n",
        own_company_names=OWN,
    )
    invoice = parser.parse_scanned_document(
        "TAX INVOICE\nNorthvale Brick & Block CC\n"
        "Vat No.: 4000000002 Document No 40156\n"
        "Date 28.08.2026\nSub Total 429.84\nTotal 494.32\n",
        own_company_names=OWN,
    )
    assert po.document_number.value == "PO-044"
    assert invoice.document_number.value == "40156"
    assert po.total_amount.value == invoice.total_amount.value == Decimal("494.32")


def test_a_withheld_total_is_not_backfilled_by_the_template_parser():
    """
    The withholding is the protection. A second parser filling the hole
    would undo it, which is what happened on purchase order
    batch document 10 until the ownership rule was added to _extract_regex.
    """
    f = parser.parse_scanned_document(
        "PURCHASE ORDER\nDocument No : PO -013\nDate 14.08.2026\n"
        "Sub Total 12,800.00\nAmount Excl Tax 12,800.00\nTotal 72,800.00\n",
        own_company_names=OWN,
    )
    assert f.total_amount is None
    assert f.subtotal is None
    assert f.needs_review


# ---- Rendering capability ---------------------------------------------------

def test_the_render_service_reports_what_it_can_actually_do():
    report = render.capability_report()
    assert set(report) >= {
        "rasterisation", "local_ocr", "local_ocr_binary", "pillow",
        "max_pages", "max_total_image_mb", "summary",
    }
    # Observed, not assumed from a config flag.
    assert isinstance(report["rasterisation"], bool)
    assert isinstance(report["local_ocr"], bool)
    if report["local_ocr"]:
        assert report["local_ocr_binary"]


def test_tesseract_availability_means_the_binary_runs_not_that_the_import_works():
    """
    pytesseract is a wrapper around a subprocess. Importing it proves
    nothing about whether the executable exists, and a check that conflates
    the two reports OCR as available on a machine where every call raises.
    """
    import importlib

    assert importlib.util.find_spec("pytesseract") is not None
    if render.tesseract_available():
        import pytesseract

        assert pytesseract.get_tesseract_version() is not None
        assert render.tesseract_cmd()


def test_an_incomplete_render_states_why_it_must_not_be_posted_from():
    result = render.RenderResult(page_count=73, truncated=True)
    result.pages = []
    assert not result.complete
    reason = result.incompleteness_reason
    assert reason and "not the document's totals" in reason


def test_a_render_that_hit_the_payload_ceiling_is_not_complete():
    result = render.RenderResult(page_count=40, budget_exhausted=True)
    assert not result.complete
    assert "ceiling" in result.incompleteness_reason


def test_a_failed_page_makes_the_render_incomplete():
    result = render.RenderResult(page_count=3, failed_pages=[2])
    assert not result.complete
    assert "page(s) 2" in result.incompleteness_reason


def test_a_fully_rendered_document_is_complete():
    page = render.RenderedPage(
        page_number=1, image_bytes=b"x", media_type="image/png",
        width=10, height=10, dpi=200,
    )
    result = render.RenderResult(pages=[page], page_count=1)
    assert result.complete
    assert result.incompleteness_reason is None


# ---- Routing a document to a project and a site -----------------------------

PROJECTS = [("proj-1", "Northfield"), ("proj-2", "Cornubia")]
SITES = [("site-1", "A17"), ("site-2", "A175")]


@pytest.mark.parametrize(
    "line",
    [
        "Project: Northfield Branch Code: 012 345",
        "Project: —_Northfield Branch Code",
        "NORTHFIELD SITE NO.A17",
        "Delivery Northfield",
        "northfield a17 a175",
    ],
)
def test_a_project_is_matched_through_ocr_damage(line):
    """
    One project name appears across the client's twenty documents as
    "Northfield", "NORTHFIELD", "northfield", "NORTHF", "NORTHFI" and
    "-_Northfield". A substring test finds half of them.
    """
    found = parser.match_known_name(line, PROJECTS)
    assert found is not None
    assert found.value == "proj-1"


@pytest.mark.parametrize("line", ["NORTHF A17 & A175", "17 AND A175-NORTHFI. 1"])
def test_a_truncated_project_name_still_matches(line):
    """A scanner that loses the end of a word should not lose the project."""
    found = parser.match_known_name(line, PROJECTS)
    assert found is not None
    assert found.value == "proj-1"


def test_an_unrelated_document_matches_no_project():
    """
    The failure that matters. Routing a document to the wrong project puts
    cost on the wrong job, where no report would catch it.
    """
    assert parser.match_known_name("nothing relevant here at all", PROJECTS) is None
    assert parser.match_known_name("", PROJECTS) is None


def test_a_project_name_is_never_invented_from_the_text():
    """
    Matched against records the system holds, never read out of prose. A name
    lifted out of text is a new string that matches no record, and routing to
    a record that exists is the whole purpose of reading it.
    """
    found = parser.match_known_name("Project: Someplace Else", PROJECTS)
    assert found is None


def test_a_short_site_code_is_matched_exactly_not_fuzzily():
    """
    At three characters a fuzzy match cannot tell A17 from A175 or A1, and
    attaching a delivery to the wrong lot puts material on the wrong cost
    centre. Exact matching misses an OCR-damaged code, which is the right way
    to be wrong here.
    """
    assert parser.match_known_name("NORTHFIELD SITE NO.A17", SITES).value == "site-1"
    assert parser.match_known_name("delivered to a17", SITES).value == "site-1"
    # Neither a longer code nor a different one may match.
    assert parser.match_known_name("A1750 is a different lot", SITES) is None
    assert parser.match_known_name("lot B22", SITES) is None


def test_the_parser_reports_the_matched_ids(db=None):
    text = (
        "PURCHASE ORDER\n"
        "Document No : PO -044\n"
        "Date 26.08.2026\n"
        "Deliver to\nNORTHFIELD\nA17 A175\n"
        "Sub Total 429.84\nTotal 494.32\n"
    )
    fields = parser.parse_scanned_document(
        text,
        own_company_names=["Norvale Construction and Civils"],
        project_candidates=PROJECTS,
        site_candidates=SITES,
    )
    assert fields.project_id is not None and fields.project_id.value == "proj-1"
    assert fields.site_id is not None and fields.site_id.value == "site-1"


# ---- Table rows that lead with a stock code ---------------------------------
#
# Four priced rows on one quotation in the client's batch, and ten on another,
# were being dropped before their arithmetic was tried: the description was
# taken as the text before the first figure, and on these layouts the first
# figure is the stock code, so that text is empty. The rows did not even reach
# the "does it multiply out" check, so nothing was recorded and nothing was
# warned about either. Fixing the description changed the corroborated row
# count across the 20 reference documents from 8 to 34.

def test_a_row_that_leads_with_a_stock_code_is_still_read():
    """
    Column order varies across the batch and the next supplier's will vary
    again, so the description is found by shape, not by position.
    """
    items, warnings = parser.extract_line_items([
        "123456 2.0 EA DAMPCOURSE 375MMX250MICX50MT 86.25 EA 172.50",
    ])
    assert len(items) == 1, warnings
    item = items[0]
    assert item["quantity"] == Decimal("2.0")
    assert item["unit_price"] == Decimal("86.25")
    assert item["line_total"] == Decimal("172.50")
    # The description keeps the sizes, which are part of the material, and
    # drops the priced columns, which are not.
    assert item["description"] == "DAMPCOURSE 375MMX250MICX50MT"
    assert item["unit"] == "EA"


def test_a_transport_charge_is_a_line_item_like_any_other():
    """
    It is priced, it multiplies out, and it belongs in the cost of the
    delivery. Two of the batch's quotations carry one.
    """
    items, _ = parser.extract_line_items([
        "123457 1 EA Transport ZONE 2 (5 TON) 420.00 EA 420.00",
    ])
    assert len(items) == 1
    assert items[0]["description"] == "Transport ZONE 2 (5 TON)"
    assert items[0]["line_total"] == Decimal("420.00")


def test_a_unit_column_is_not_mistaken_for_a_description():
    """`EA` in front of the description is a column, not the first word of it."""
    items, _ = parser.extract_line_items([
        "123458 3.0 EA RHINO CORNICE 55mmx3.0M 41.50 EA 124.50",
    ])
    assert len(items) == 1
    assert items[0]["description"].startswith("RHINO CORNICE")


def test_a_row_that_multiplies_out_but_has_no_words_is_reported_not_dropped():
    """
    The arithmetic proves a priced row is there. Saying nothing would be the
    worst outcome available: the row is real and only its text is unreadable,
    and an operator can supply a description but not a row nobody mentioned.
    """
    items, warnings = parser.extract_line_items([
        "999999 3 4.50 13.50",
    ])
    assert items == []
    assert any("no description could be read" in w for w in warnings)


def test_a_row_whose_figures_disagree_is_still_refused():
    """The corroboration rule is untouched by the description change."""
    items, warnings = parser.extract_line_items([
        "123459 2.0 EA CEMENT ALPINE 32.5 50kg 86.25 EA 999.99",
    ])
    assert items == []
    assert any("do not multiply out" in w for w in warnings)


# ---- The supplier's product code ---------------------------------------------
#
# Measured over the 20 reference documents, the code was not captured at all:
# every one of the 34 extracted rows returned none, although most of those rows
# begin with it. Capturing it took one rule -- the leading token, when it is not
# one of the row's own figures -- and took the corpus from 0 codes to 29, of
# which 26 agree with the documents. The three that do not are OCR reading a
# letter as a digit, which is the same exposure the description has always had.

def test_a_leading_alphanumeric_code_is_captured():
    items, _ = parser.extract_line_items([
        "BLKLIN 6.000 each Lintel SmBlock 140x70mm 71.64 429.84",
    ])
    assert len(items) == 1
    assert items[0]["stock_code"] == "BLKLIN"


def test_a_purely_numeric_product_code_is_captured():
    """
    Several layouts use a six-digit code. Refusing all-digit tokens lost most
    of the corpus's codes, so length and the absence of a decimal are what
    separate a code from a quantity column.
    """
    items, _ = parser.extract_line_items([
        "123456 2.0 EA DAMPCOURSE 375MMX250MICX50MT 86.25 EA 172.50",
    ])
    assert len(items) == 1
    assert items[0]["stock_code"] == "123456"


def test_a_quantity_is_never_reported_as_a_product_code():
    """
    The failure mode worth guarding: a layout that leads with the quantity.
    Three digits or fewer, or anything carrying a decimal, is a column.
    """
    for row in [
        "9 m3 N25mpa19mm 90mm 1472.60 13253.40",
        "2.0 EA DAMPCOURSE 375MM 86.25 172.50",
        "25 bags Cement 32.5 50kg 86.25 2156.25",
    ]:
        items, _ = parser.extract_line_items([row])
        assert items, f"the row should still be read: {row!r}"
        assert items[0]["stock_code"] is None, (
            f"a quantity was reported as a product code in {row!r}: "
            f"{items[0]['stock_code']!r}"
        )


def test_a_row_with_no_leading_code_withholds_one():
    items, _ = parser.extract_line_items([
        "Fuel Levy Vat Exempt 9 m3 R52.00 0% R52.00 R 468.00",
    ])
    assert len(items) == 1
    assert items[0]["stock_code"] is None


def test_each_row_keeps_the_text_as_printed():
    """
    The cleaned description is cut at the first figure with cents, which on the
    client's own tax invoice falls *before* the delivery-note number buried in
    the line text. So the row as printed is kept beside the cleaned version:
    it is the only place a cross-reference inside a line survives, and the
    invoice-to-delivery matcher cannot propose a link without one.
    """
    row = ("BLKLIN Lintel SmBlock 140 x 70mm 1.200mm d/n 77041 "
           "6.000 each 71.64 429.84")
    items, _ = parser.extract_line_items([row])
    assert len(items) == 1
    item = items[0]
    # The description stops early, which is correct and is the whole problem.
    assert "d/n" not in (item["description"] or "")
    # The printed row keeps it.
    assert "d/n 77041" in item["source_line"]
    assert item["source_line"] == " ".join(row.split())
