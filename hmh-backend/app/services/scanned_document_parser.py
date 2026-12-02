"""
Read financial fields off OCR text from a scanned supplier document.

Why a separate module
---------------------
``document_ai_service`` already has deterministic parsers, and they are fine
at what they were written for: PDFs with an embedded text layer, where a
label and its value sit on one tidy line. Handed OCR output from a
photographed page they do not merely come up empty -- they come up *wrong*,
which is worse. Measured against the client's own twenty documents on
2026-12-02, ``extract_document_data`` returned, for the Readymix pro forma:

    po_number     = "Box"          <- matched "PO Box 15245" in a postal address
    supplier_name = "CRET\\n\\nMIXED CONCRETE\\n\\nBanking Details"
    vat_amount    = 14.0           <- the real VAT on that document is 1988.01
    total_amount  = None           <- the real total is 15709.41
    items         = []

A VAT amount of R14 where the document says R1 988.01 is not a near miss; it
is a number that would go into a ledger. So this module's governing rule is
that a value it cannot corroborate is not returned at all. Routing a document
to a human is cheap. Posting a confident wrong number is not.

What corroboration means here
-----------------------------
The three totals have to agree with each other before any of them is
trusted: ``subtotal + vat ~= total``. That check is not theoretical.
Document batch document 10 in the client's batch OCRs as::

    Sub Total        12,800.00
    Amount Excl Tax  12,800.00
    Total            72,800.00

The 7 is a misread 1. A parser that takes the figure beside the word "Total"
records a liability seven times the real one. This one notices the three
numbers cannot all be right, returns none of them, and says why.

Layouts are not hardcoded
-------------------------
Nothing here keys on a supplier's name or a particular document design --
there are eight different layouts in the batch and the next document will be
a ninth. The rules are about the shape of South African commercial
paperwork: money looks like money, a VAT registration number is not a VAT
amount, a label owns the value to its right, and the buyer's own company is
never the supplier. The buyer's names are passed in by the caller (from the
companies table), not written into this file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

# South African standard rate. Used only to sanity-check an extracted VAT
# figure against an extracted subtotal -- never to compute a VAT amount we
# did not read off the document. Inventing VAT is the behaviour this module
# exists to prevent.
VAT_RATE = Decimal("0.15")

# How far the three totals may disagree and still be believed. Two cents
# absorbs honest rounding on a multi-line invoice; a wrong digit never lands
# this close.
RECONCILE_TOLERANCE = Decimal("0.02")

# A VAT figure outside this band, measured against the subtotal, is not a VAT
# amount even if it sat beside the word "VAT". The floor is generous because
# zero-rated and exempt lines -- a fuel levy, for instance -- legitimately
# pull the effective rate below 15%.
VAT_RATE_FLOOR = Decimal("0.03")
VAT_RATE_CEILING = Decimal("0.22")


@dataclass
class Found:
    """One extracted value, with the line it came from so a human can check."""

    value: object
    confidence: float
    evidence: str


@dataclass
class ScannedFields:
    document_type: Optional[str] = None
    type_confidence: float = 0.0
    document_number: Optional[Found] = None
    document_date: Optional[Found] = None
    supplier_name: Optional[Found] = None
    subtotal: Optional[Found] = None
    vat_amount: Optional[Found] = None
    total_amount: Optional[Found] = None
    # A zero-rated or VAT-exempt component of the total -- a fuel levy, a
    # transport charge -- held separately so it is never mistaken for VAT and
    # never silently folded into the VAT-bearing subtotal.
    zero_rated_amount: Optional[Decimal] = None
    # The ids of the project and site this document names, matched against
    # records the system already holds. Never a string read out of the text:
    # the purpose of reading them is to route the document to an existing
    # record, and a name that matches no record is worse than none.
    project_id: Optional[Found] = None
    site_id: Optional[Found] = None
    line_items: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    review_reasons: list[str] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        """
        True when a person must look before anything is posted.

        Reading nothing counts. A document we extracted no total from is not
        a document that needs no attention -- it is the one that needs the
        most.
        """
        return bool(self.review_reasons) or self.total_amount is None

    def as_dict(self) -> dict:
        def v(f: Optional[Found]):
            return None if f is None else f.value

        return {
            "document_type": self.document_type,
            "type_confidence": self.type_confidence,
            "document_number": v(self.document_number),
            "document_date": v(self.document_date),
            "supplier_name": v(self.supplier_name),
            "subtotal": v(self.subtotal),
            "vat_amount": v(self.vat_amount),
            "total_amount": v(self.total_amount),
            "zero_rated_amount": self.zero_rated_amount,
            "project_id": v(self.project_id),
            "site_id": v(self.site_id),
            "line_items": self.line_items,
            "needs_review": self.needs_review,
            "review_reasons": self.review_reasons,
            "warnings": self.warnings,
        }


# ---- Money -------------------------------------------------------------------

# A money-looking run of digits. Deliberately permissive about separators,
# because OCR produces "13 253.40", "11,342.75", "15. 709.41", "1988.01" and
# "R59.12" in one corpus. Anchored on a digit at both ends so it cannot
# capture a trailing period or a leading currency symbol.
# Bounded on both sides so a digit inside a product code is not an amount.
# Concrete is specified as "N25mpa19mm" and a stone size as "13mm"; without
# the boundaries those read as R25 and R19, which both pollutes the figures
# on a row and -- because the first figure marks where the description ends
# -- truncated every line item's description to one letter.
_MONEY = re.compile(
    r"(?<![A-Za-z0-9.,])\d[\d   .,]*\d(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9.,])\d(?![A-Za-z0-9])"
)

# The rand marker, dropped before the boundary rule is applied so that
# "R13. 253.40" is still seen as a figure. A word boundary is required, so
# the R of "OR" between two figures is left alone.
_RAND_MARKER = re.compile(r"\bR(?=\s*\d)")

# An identifier label together with the value that follows it. These spans
# are *masked out* of a line rather than used to discard the whole line --
# which matters, because these layouts crowd unrelated things onto one row.
# The Lakeside quotation prints its total as
#
#     Account Number 9900112233 QUOTE VALID FOR 1 DAY ONLY TOTAL: 24,698.02
#
# Discarding that line loses the only total on the page; masking
# "Account Number 9900112233" leaves the total readable. Likewise the
# Northvale invoice carries "Vat No.: 4000000002 Document No 40156", where
# one identifier must be ignored and the other is the field being looked for.
#
# Getting this wrong in the other direction is what made the old parser
# report "VAT REG NO: 4000000001" as R4 000 000 001 of VAT, and "PO Box
# 15245" as a purchase order number of "Box".
_IDENTIFIER_SPAN = re.compile(
    r"\b(?:"
    r"vat\s*(?:reg(?:istration)?\.?\s*)?(?:n[o0u]|h[o0]|number|nr)\.?"
    r"|reg(?:istration)?\.?\s*no\.?"
    r"|co\.?\s*reg(?:\.?\s*no\.?)?"
    # "Account" on its own, followed by a colon, is as much an identifier
    # label as "Account No" is: the Readymix pro formas print
    # "Account: 100 200 300", which unmasked reads as a subtotal of
    # R100 200 300.
    r"|acc(?:ount)?\.?\s*(?:n[o0u]|h[o0]|number|name)?\.?"
    r"|branch\s*code"
    r"|tel(?:ephone)?|fax|phone|cell"
    r"|p\.?\s*o\.?\s*box|postnet|private\s+bag"
    r"|barcode|odometer"
    r"|page"
    # The value is one token, plus any further groups that are *purely*
    # digits -- which is how a spaced account number ("100 200 300") is
    # written. Allowing arbitrary space-separated words here instead made the
    # mask greedy enough to swallow a neighbouring field: on one of the
    # purchase orders, "ACC NO : MINOO2 Document No po044" lost its document
    # number to the account-number mask, and a stray "Quote - QTE 9148"
    # further down was reported as the order's reference instead.
    r")\s*[:.\-]?\s*[\w()/\-]*\d[\w()/\-]*(?:\s+\d{3,4})*",
    re.I,
)

# A bare label with no value after it still must not lend its digits to a
# neighbouring amount, so the label alone is masked as well.
_IDENTIFIER_LABEL = re.compile(
    r"\b(?:"
    r"vat\s*(?:reg(?:istration)?\.?\s*)?(?:n[o0u]|h[o0]|number|nr)\.?"
    r"|reg(?:istration)?\.?\s*no\.?"
    r"|acc(?:ount)?\.?\s*(?:n[o0u]|h[o0]|number|name)\.?"
    r"|branch\s*code|p\.?\s*o\.?\s*box|postnet|private\s+bag"
    r")",
    re.I,
)


def mask_identifiers(line: str) -> str:
    """
    Blank out identifier labels and their values, preserving line length.

    Length is preserved so that offsets into the masked line still line up
    with the original, which keeps the evidence string reportable as the
    operator saw it.
    """
    def blank(match: re.Match) -> str:
        return " " * len(match.group(0))

    return _IDENTIFIER_LABEL.sub(blank, _IDENTIFIER_SPAN.sub(blank, line))

# A percentage sign immediately after a number: a rate, never the amount.
_RATE_TOKEN = re.compile(r"(\d[\d.,]*)\s*%")


def parse_money(raw: Optional[str]) -> Optional[Decimal]:
    """
    Turn an OCR money token into a Decimal, or None.

    The hard part is that OCR emits both South African conventions and its
    own damage in the same corpus: "13 253.40" (space thousands, point
    decimal), "15 709,41" (space thousands, comma decimal), "11,342.75"
    (comma thousands) and "15. 709.41" -- which is "15 709.41" with the space
    misread as a period. Each needs a different reading, and guessing wrong
    moves the decimal point.
    """
    if raw is None:
        return None
    token = raw.strip().replace(" ", " ").replace(" ", " ")
    if not token or not any(ch.isdigit() for ch in token):
        return None

    # "15. 709.41" -- a period directly followed by a space, inside a number,
    # is a misread space. A real decimal point is never followed by a space.
    token = re.sub(r"\.\s+(?=\d)", " ", token)

    has_comma = "," in token
    has_point = "." in token

    if has_comma and has_point:
        # Whichever appears last is the decimal separator and the other groups
        # thousands, which makes "1.234,56" and "1,234.56" both unambiguous.
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(" ", "").replace(",", ".")
        else:
            token = token.replace(",", "").replace(" ", "")
    elif has_comma:
        # A comma with one or two digits after it is a decimal comma;
        # otherwise it groups thousands. "709,41" against "10,655".
        if re.search(r",\d{1,2}$", token):
            token = re.sub(r",(\d{1,2})$", r".\1", token).replace(",", "")
        else:
            token = token.replace(",", "")
        token = token.replace(" ", "")
    else:
        token = token.replace(" ", "")

    try:
        return Decimal(token)
    except (InvalidOperation, ValueError):
        return None


# A token that can only be a thousands group: exactly three digits, possibly
# carrying the decimal tail if it is the last group.
_THOUSANDS_GROUP = re.compile(r"^\d{3}(?:[.,]\d{1,2})?$")
# A token that could start a figure.
_FIGURE_START = re.compile(r"^\(?\d[\d.,]*\)?\.?$")


def _money_on_line(line: str) -> list[Decimal]:
    """
    Every money-looking value on a line, left to right, rates excluded.

    Numbers are assembled token by token rather than by one regex, because a
    space inside a figure ("13 253.40") and a space between two columns
    ("25  9  m3") look identical to a regex that permits internal spaces. The
    first attempt here read the quantity columns "25 9" as a single 259, and
    lost the rest of the row.

    The rule that separates them: a following token joins the figure only
    when it is exactly three digits, which is what a thousands group is. "9"
    is one digit, so it stays a figure of its own; "746.86" is three digits
    plus a decimal tail, so it belongs to the "14" before it.

    A rate is blanked by position rather than by value, so an amount that
    happens to equal 15 is still found elsewhere on the line.
    """
    masked = mask_identifiers(line)
    masked = _RATE_TOKEN.sub(lambda m: " " * len(m.group(0)), masked)
    masked = _RAND_MARKER.sub(" ", masked)

    tokens = masked.split()
    out: list[Decimal] = []
    index = 0
    while index < len(tokens):
        token = tokens[index].strip("|[]()<>")
        if not _FIGURE_START.match(token) or not any(c.isdigit() for c in token):
            index += 1
            continue
        parts = [token]
        index += 1
        # Absorb further thousands groups. Stop once a decimal tail has been
        # taken: nothing follows the cents.
        while index < len(tokens) and not re.search(r"[.,]\d{1,2}$", parts[-1]):
            nxt = tokens[index].strip("|[]()<>")
            if not _THOUSANDS_GROUP.match(nxt):
                break
            parts.append(nxt)
            index += 1
        value = parse_money(" ".join(parts))
        if value is not None:
            out.append(value)
    return out


# ---- Labelled amounts --------------------------------------------------------

# Most specific label first. A line reading "Total Excluding VAT" is a
# subtotal and has to be claimed before the bare "Total" pattern takes it.
_SUBTOTAL_LABELS: list[tuple[re.Pattern, float]] = [
    (re.compile(r"\btotal\s+ex(cl(uding)?)?\.?\s*(vat|tax)\b", re.I), 0.90),
    (re.compile(r"\bamount\s+ex(cl(uding)?)?\.?\s*(vat|tax)\b", re.I), 0.90),
    (re.compile(r"\bsubtotal\s*\(\s*exclusive\s*\)", re.I), 0.90),
    (re.compile(r"\bsub[\s\-_]*total\b", re.I), 0.85),
    (re.compile(r"\bnett?\s+(total|amount)\b", re.I), 0.70),
]

_VAT_LABELS: list[tuple[re.Pattern, float]] = [
    (re.compile(r"\bvat\s+amount\b", re.I), 0.90),
    (re.compile(r"\b(vat|tax)\s*@?\s*1[45]\s*%", re.I), 0.85),
    (re.compile(r"^\s*\W{0,3}vat\s*[:\-]", re.I), 0.85),
    (re.compile(r"\bvat\b", re.I), 0.60),
]

_TOTAL_LABELS: list[tuple[re.Pattern, float]] = [
    (re.compile(r"\btotal\s+amount\s+to\s+pay\b", re.I), 0.95),
    (re.compile(r"\btotal\s+inc(l(usive|uding)?)?\.?\s*(vat|tax)?\b", re.I), 0.93),
    (re.compile(r"\bamount\s+due\b", re.I), 0.90),
    (re.compile(r"\bgrand\s+total\b", re.I), 0.90),
    (re.compile(r"^\s*\W{0,3}total\s*[:\-]", re.I), 0.80),
    (re.compile(r"\btotal\b", re.I), 0.55),
]

# Lines that must never be read as the document total. "Total Ex Vat" is a
# subtotal, and so is "Sub Total" -- which the bare `\btotal\b` pattern
# happily matched until this existed. On purchase order batch document 10 that
# accident produced the right answer for the wrong reason: the real total
# line OCRs as "Total 72,800.00" (a misread 12,800.00), and the parser was
# quietly reporting the Sub Total line instead of noticing the contradiction.
# Excluding subtotal lines here lets the reconciliation see the 70,500 and
# refuse it, which is the behaviour that protects the ledger.
_EXCLUSIVE_HINT = re.compile(
    r"\bex(cl(uding)?)?\.?\s*(vat|tax)\b"
    r"|\(exclusive\)"
    r"|\bsub[\s\-_]*total\b"
    r"|\bnett?\s+price\b",
    re.I,
)


def _find_labelled(
    lines: Iterable[str],
    labels: list[tuple[re.Pattern, float]],
    *,
    reject: Optional[re.Pattern] = None,
) -> Optional[Found]:
    """
    The best labelled amount in the document.

    The value is the **last** money token on its line, because a label line
    routinely carries a rate before the amount -- "Vat Amount 15% R 1988.01"
    -- and also because these documents right-align their figures. Lines that
    look like they carry an identifier are skipped outright.
    """
    best: Optional[Found] = None
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if reject is not None and reject.search(stripped):
            continue
        # The label is looked for in the masked line too, so that an
        # "Account Number" cannot satisfy a "number" label.
        searchable = mask_identifiers(stripped)
        for pattern, confidence in labels:
            if not pattern.search(searchable):
                continue
            amounts = _money_on_line(stripped)
            if not amounts:
                break
            candidate = Found(amounts[-1], confidence, stripped)
            if best is None or candidate.confidence > best.confidence:
                best = candidate
            break
    return best


# ---- Document type -----------------------------------------------------------

# Checked in order: a page headed "PRO-FORMA INVOICE" is not a tax invoice,
# and "NOT A VAT INVOICE" printed on a quotation must not make it one.
_TYPE_PATTERNS: list[tuple[str, re.Pattern, float]] = [
    ("CREDIT_NOTE", re.compile(r"\bcredit\s+note\b", re.I), 0.95),
    ("PRO_FORMA_INVOICE", re.compile(r"\bpro[\s\-]?forma\b", re.I), 0.95),
    ("DELIVERY_NOTE", re.compile(r"\bdelivery\s+note\b", re.I), 0.95),
    ("PURCHASE_ORDER", re.compile(r"\bpurchase\s+order\b", re.I), 0.95),
    ("QUOTATION", re.compile(r"\bquotation\b|\bquote\s+to\b", re.I), 0.85),
    ("RECEIPT", re.compile(r"\b(receipt|proof\s+of\s+payment)\b", re.I), 0.80),
    ("STATEMENT", re.compile(r"\b(statement\s+of\s+account|account\s+statement)\b", re.I), 0.85),
    ("SUPPLIER_INVOICE", re.compile(r"\btax\s+invoice\b", re.I), 0.95),
    ("SUPPLIER_INVOICE", re.compile(r"\binvoice\b", re.I), 0.65),
]

# Disclaimers that mention a document type without being one.
_TYPE_NEGATION = re.compile(
    r"not\s+a\s+(vat\s+)?(tax\s+)?invoice"
    r"|no\s+goods\s+to\s+be\s+supplied"
    r"|this\s+is\s+not\s+an?\s+",
    re.I,
)


def classify(text: str) -> tuple[Optional[str], float]:
    """
    Which kind of document this is, and how sure.

    Earlier lines count for more: these layouts put the document's own name
    at the top, while the body and the small print mention other kinds. The
    Buildmart quotation carries "PLEASE NOTE THIS IS NOT A VAT INVOICE" in its
    footer -- read without regard to position or negation, that makes a
    quotation into a tax invoice and a quotation into a liability.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    best: tuple[Optional[str], float] = (None, 0.0)
    for index, line in enumerate(lines):
        if _TYPE_NEGATION.search(line):
            continue
        # A document names itself near the top. Past the first quarter of the
        # page the mention is probably about something else.
        position_weight = 1.0 if index < 12 else 0.6
        for name, pattern, confidence in _TYPE_PATTERNS:
            if pattern.search(line):
                scored = confidence * position_weight
                if scored > best[1]:
                    best = (name, round(scored, 3))
                break
    return best


# ---- Document number ---------------------------------------------------------

_NUMBER_LABELS = [
    re.compile(r"document\s*n[o0]\s*[:.\-]?\s*(?P<v>[A-Z0-9][A-Z0-9/\-\s]{2,20})", re.I),
    re.compile(r"invoice\s*(number|n[o0])\s*[:.\-]?\s*(?P<v>[A-Z0-9][A-Z0-9/\-\s]{2,20})", re.I),
    re.compile(r"quotation\s*(number|n[o0])?\s*[:.\-]?\s*(?P<v>[A-Z]{2,4}[0-9/\-]{3,18})", re.I),
    re.compile(r"\b(?P<v>(?:PO|P\.O\.|QTE|QU|INV|CN)\s*[\-/]?\s*\d{2,10})\b", re.I),
    re.compile(r"pro[\s\-]?forma\s+invoice\s*=?\s*(?P<v>P\s?\d{4,8})", re.I),
    re.compile(r"document\s*number\s*[:.\-]?\s*$", re.I),   # value on the next line
]

_NUMBER_NOISE = re.compile(r"^(no|none|n/?a|date|page|tel|fax|vat)$", re.I)


def extract_document_number(text: str) -> Optional[Found]:
    """
    The document's own reference.

    Only label-anchored matches are accepted. Picking "the most
    document-number-shaped token on the page" is how a VAT registration
    number, a bank account or a postal code ends up as an invoice number, and
    a wrong reference silently attaches paperwork to the wrong order.
    """
    lines = [l.strip() for l in text.splitlines()]
    for index, line in enumerate(lines):
        if not line:
            continue
        # Mask first, then match. The Northvale invoice prints
        # "Vat No.: 4000000002  Document No 40156" on one line: the VAT
        # registration must be invisible here while the document number -- the
        # field actually being looked for -- stays readable.
        searchable = mask_identifiers(line)
        for pattern in _NUMBER_LABELS:
            match = pattern.search(searchable)
            if not match:
                continue
            if "v" not in (match.groupdict() or {}):
                # "Document Number" alone on its line: the value is below it.
                nxt = lines[index + 1].strip() if index + 1 < len(lines) else ""
                token = _clean_number(mask_identifiers(nxt))
                if token:
                    return Found(token, 0.75, f"{line} / {nxt}")
                continue
            token = _clean_number(match.group("v"))
            if token:
                return Found(token, 0.85, line)
    return None


def _clean_number(raw: str) -> Optional[str]:
    token = re.sub(r"\s+", " ", (raw or "").strip(" :.-|[]"))
    # Collapse the spaces OCR inserts inside a reference: "PO - 022" and
    # "P 70002" are one token on the page.
    token = re.sub(r"(?<=[A-Za-z])\s*[\-]?\s*(?=\d)", "-", token, count=1)
    token = token.replace(" ", "")
    if not token or len(token) < 3 or len(token) > 24:
        return None
    if _NUMBER_NOISE.match(token):
        return None
    if not any(ch.isdigit() for ch in token):
        return None
    return token.upper()


# ---- Date --------------------------------------------------------------------

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_DATE_PATTERNS = [
    # 24/Aug/2026, 23-09-2026, 01.09.2026, 07.09.26, 20.08.26
    re.compile(r"\b(\d{1,2})[/\-.\s]([A-Za-z]{3,9})[/\-.\s](\d{2,4})\b"),
    re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b"),
]

_DATE_LABEL = re.compile(r"\b(date|dated|issued|invoice\s+date|date\s+sent)\b", re.I)


def extract_date(text: str) -> Optional[Found]:
    """
    The document's date, as an ISO string.

    Label-anchored lines are preferred and scanned first; an unanchored date
    anywhere on the page is accepted only as a fallback, at lower confidence,
    because these pages also carry delivery dates, quote expiry dates and
    bank-clearance wording.
    """
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for anchored in (True, False):
        for line in lines:
            if anchored != bool(_DATE_LABEL.search(line)):
                continue
            for pattern in _DATE_PATTERNS:
                for match in pattern.finditer(line):
                    iso = _to_iso(*match.groups())
                    if iso:
                        return Found(iso, 0.85 if anchored else 0.55, line)
    return None


def _to_iso(day: str, month: str, year: str) -> Optional[str]:
    try:
        d = int(day)
    except ValueError:
        return None
    if month.isdigit():
        m = int(month)
    else:
        m = _MONTHS.get(month[:3].lower(), 0)
    if not (1 <= m <= 12):
        return None
    y = int(year)
    if y < 100:
        # A two-digit year on construction paperwork is this century.
        y += 2000
    if not (2000 <= y <= 2100):
        return None
    # Day and month are ambiguous in d/m vs m/d only when both are <= 12.
    # South African paperwork is day-first, which is what these layouts use.
    if not (1 <= d <= 31):
        return None
    try:
        from datetime import date as _date
        return _date(y, m, d).isoformat()
    except ValueError:
        return None


# ---- Supplier ----------------------------------------------------------------

_ENTITY_SUFFIX = re.compile(
    r"\b(\(pty\)\s*ltd|\(pty\)|pty\s*ltd|ltd|cc|c\.c\.|t/a|inc|llp)\b", re.I
)

# Lines that are never a company name, however well-formed they look.
_NOT_A_NAME = re.compile(
    r"\b(banking\s+details|bank|account|branch|vat|reg(istration)?|tel|fax|email|e-?mail"
    r"|www\.|http|@|invoice|quotation|purchase\s+order|delivery|statement|credit\s+note"
    r"|attention|deliver\s+to|ship\s+to|sold\s+to|quote\s+to|page|date|terms"
    r"|p\.?\s*o\.?\s*box|postnet|street|road|drive|avenue|parade)\b",
    re.I,
)


# An address line, which reads a lot like a company name but is not one. A
# four-digit South African postal code, or a country, settles it.
_LOOKS_LIKE_ADDRESS = re.compile(
    r"\b\d{4}\b"                        # a South African postal code
    r"|\bsouth\s+africa\b"
    r"|\bunit\s+\d|\bno\.?\s*\d+\b"
    # A leading street number. The buyer's own purchase orders print its
    # address directly under the masthead -- "361 Mont Blanc", which OCR
    # renders as "81 Mont Blanc" -- and without this it scores as a company
    # name and is reported as the supplier.
    r"|^\s*\W?\d{1,4}\s+[A-Za-z]",
    re.I,
)

# Where the counterparty sits on a document the buyer itself issued.
_COUNTERPARTY_HEADING = re.compile(
    r"\b(deliver(ed)?\s+to|ship\s+to|supplier|vendor|to\s*:)\s*$", re.I
)


def _normalise_name(value: str) -> str:
    """Letters only, lowercased -- the comparable core of a company name."""
    return re.sub(r"[^a-z]", "", (value or "").lower())


def _is_own_company(line: str, own_normalised: list[str]) -> bool:
    """
    Whether this line names the buyer, tolerating OCR damage.

    Exact substring matching is not enough. "Norvale Construction and Civils"
    comes off these scans as "Worvale Construction And Civis", "Merl Const And
    Cis", "Nera Cansbucton And Cris" and "inerat Construct And Chis" -- four
    different manglings across four purchase orders. Every one of them was
    reported as the *supplier* while a plain substring test was used, which
    on the client's own purchase orders is both wrong and backwards.
    """
    from difflib import SequenceMatcher

    candidate = _normalise_name(line)
    if not candidate:
        return False
    for own in own_normalised:
        if not own:
            continue
        if own in candidate or candidate in own:
            return True
        # Compare against a same-length window so a short mangled name is not
        # diluted by the rest of a long line.
        window = candidate[: max(len(own) + 6, 12)]
        if SequenceMatcher(None, own, window).ratio() >= 0.62:
            return True

    # Token overlap, for the lines where the buyer's name is embedded in other
    # text rather than standing alone. The RGG tax invoice carries
    # "fee Construction & Civils Minaret" -- the buyer's name with one word
    # misread and another word of noise in front -- which no whole-string
    # comparison recognises but which matches on three tokens out of four.
    line_tokens = [t for t in re.findall(r"[A-Za-z]{4,}", line.lower())]
    if not line_tokens:
        return False
    for own in own_normalised:
        own_tokens = _OWN_TOKEN_CACHE.get(own)
        if own_tokens is None:
            continue
        hits = 0
        for own_token in own_tokens:
            for token in line_tokens:
                if token == own_token or (
                    SequenceMatcher(None, own_token, token).ratio() >= 0.75
                ):
                    hits += 1
                    break
        if own_tokens and hits >= max(2, len(own_tokens) - 1):
            return True
    return False


# Significant tokens of each buyer name, filled in by the caller's names at
# first use. Kept beside the normalised forms so token overlap and whole
# string comparison stay consistent with one another.
_OWN_TOKEN_CACHE: dict[str, tuple[str, ...]] = {}


def _register_own_names(names: Iterable[str]) -> list[str]:
    """Normalise the buyer's names and remember their significant tokens."""
    normalised: list[str] = []
    for name in names:
        if not name or not name.strip():
            continue
        key = _normalise_name(name)
        if not key:
            continue
        normalised.append(key)
        # "and", "the", "pty", "ltd" identify nobody.
        _OWN_TOKEN_CACHE[key] = tuple(
            t for t in re.findall(r"[a-z]{4,}", name.lower())
            if t not in {"and", "the", "pty", "ltd", "group", "trading"}
        )
    return normalised



# The document's own title, where it shares a line with the issuer's name.
_TRAILING_TITLE = re.compile(
    r"\s*\b(tax\s+invoice|pro[\s\-]?forma(\s+invoice)?|invoice|quotation|quote"
    r"|purchase\s+order|delivery\s+note|credit\s+note|statement)\b.*$",
    re.I,
)


def _strip_document_title(line: str) -> str:
    """
    Remove a document title that shares a line with the issuer's name.

    The RGG invoice prints "Riverbend Aggregates (Pty) Ltd Reg No
    2001/029388/07 TAX INVOICE" as one OCR line. Rejecting it for containing
    the word "invoice" throws away the only line on the page that names the
    issuing entity.
    """
    return _TRAILING_TITLE.sub("", line).strip()

def extract_supplier(
    text: str,
    own_company_names: Iterable[str] = (),
    *,
    document_type: Optional[str] = None,
) -> Optional[Found]:
    """
    Who the counterparty is.

    Three rules do the work. First, a South African trading entity almost
    always prints its legal suffix -- (Pty) Ltd, CC, T/A -- and that suffix is
    the strongest signal on a page that a line is a company name rather than
    an address or a column heading. Second, the buyer's own company is never
    the counterparty, matched tolerantly because OCR mangles it. Third, on a
    document the *buyer* issued -- a purchase order -- the masthead is the
    buyer, so the counterparty is the name under "Deliver to" instead.

    The buyer's names come from the caller, so nothing here is specific to
    one client, and no supplier or layout is named in this file.
    """
    own_normalised = _register_own_names(own_company_names)
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # On the buyer's own paperwork, look under the addressee heading first.
    if document_type == "PURCHASE_ORDER":
        found = _counterparty_after_heading(lines, own_normalised)
        if found is not None:
            return found

    # Otherwise the issuer's name is in the masthead. Lower down, a legal
    # suffix belongs to a bank or to the buyer.
    best: Optional[Found] = None
    for index, line in enumerate(lines[:18]):
        masked = _strip_document_title(mask_identifiers(line))
        if len(masked.strip()) < 4:
            continue
        if _NOT_A_NAME.search(masked) or _LOOKS_LIKE_ADDRESS.search(masked):
            continue
        if _is_own_company(masked, own_normalised):
            continue
        if sum(ch.isdigit() for ch in masked) > len(masked.strip()) / 4:
            continue
        has_suffix = bool(_ENTITY_SUFFIX.search(masked))
        score = (0.80 if has_suffix else 0.45) - index * 0.01
        if best is None or score > best.confidence:
            best = Found(_tidy_name(masked), round(score, 3), line)
    return best


def _counterparty_after_heading(
    lines: list[str], own_normalised: list[str]
) -> Optional[Found]:
    """The first plausible name on the lines following a 'Deliver to' heading."""
    for index, line in enumerate(lines):
        if not _COUNTERPARTY_HEADING.search(line.strip()):
            continue
        for offset in range(1, 4):
            if index + offset >= len(lines):
                break
            candidate = mask_identifiers(lines[index + offset]).strip()
            if len(candidate) < 3:
                continue
            if _NOT_A_NAME.search(candidate) or _LOOKS_LIKE_ADDRESS.search(candidate):
                continue
            if _is_own_company(candidate, own_normalised):
                continue
            if sum(ch.isdigit() for ch in candidate) > len(candidate) / 3:
                continue
            return Found(_tidy_name(candidate), 0.65, lines[index + offset])
    return None


def _tidy_name(line: str) -> str:
    name = re.sub(r"\s+", " ", line).strip(" .,:;|-_")
    # Drop a trailing OCR fragment that is clearly not part of the name.
    name = re.sub(r"\s+[^\w\s]{1,3}$", "", name)
    return name


# ---- Totals reconciliation ---------------------------------------------------

# Lines that announce an amount outside the VAT base: a zero-rated levy, an
# exempt charge, a separately-stated transport fee.
_ZERO_RATED_LABEL = re.compile(
    r"\b(zero[\s\-]?rated|vat\s+exempt|exempt|non[\s\-]?vat(able)?"
    r"|fuel\s+levy|add\s+vat\s+zero)\b",
    re.I,
)


def zero_rated_amounts(lines: Iterable[str]) -> list[Decimal]:
    """
    Every amount the document itself marks as outside the VAT base.

    Read rather than inferred. The reconciliation below will accept a gap
    between subtotal-plus-VAT and the total only when the gap equals one of
    these -- so an unexplained gap stays unexplained, and a levy the document
    states is treated as the document states it.
    """
    out: list[Decimal] = []
    for line in lines:
        if not _ZERO_RATED_LABEL.search(line):
            continue
        out.extend(_money_on_line(line))
    return out


def _matches_zero_rated(residual: Decimal, candidates: list[Decimal]) -> bool:
    """Whether a leftover equals a stated exempt amount, or a sum of them."""
    for candidate in candidates:
        if abs(candidate - residual) <= RECONCILE_TOLERANCE:
            return True
    # Two exempt lines -- a levy and a transport charge -- can both sit
    # outside the VAT base on one document.
    for i, first in enumerate(candidates):
        for second in candidates[i + 1:]:
            if abs(first + second - residual) <= RECONCILE_TOLERANCE:
                return True
    return False


# A table row's trailing figures: ... qty unit unit_price ... line_total
_ROW_NOISE = re.compile(
    r"\b(description|quantity|qty|ary|unit\s*price|disc%?|tax|nett?\s*price|item\s*code"
    r"|line\s*total|status|vat%|code|product|amount)\b",
    re.I,
)
_UNIT_TOKEN = re.compile(
    r"\b(m3|m2|kg|ton|ltr|litres?|bags?|pcs?|units?|sheets?|rolls?|boxes|box"
    r"|packs?|lm|mm|cum|ea|each)\b",
    re.I,
)


# A run of letters long enough to be a description rather than a unit token or
# a stray OCR mark. Digits and the usual size punctuation are allowed *inside*
# the run, because a material description is full of them -- "DAMPCOURSE
# 375MMX250MICX50MT" is one description, not a word followed by figures.
_DESCRIPTION_RUN = re.compile(r"[A-Za-z][A-Za-z0-9 ./()\-\"'&+,%]{2,}")

# A figure with cents, preceded by a space: a priced column, never part of a
# material description. "375MMX250MIC" stays; " 350.00" does not.
_PRICED_COLUMN = re.compile(r"\s\d[\d ,]*\.\d{2}(?!\d)")

# A unit column sitting in front of the description.
_LEADING_UNIT = re.compile(
    r"^(?:m3|m2|kg|ton|ltr|litres?|bags?|pcs?|units?|sheets?|rolls?|boxes|box"
    r"|packs?|pk|lm|mm|cum|ea|each|mt)\s+",
    re.I,
)


def _row_description(line: str) -> str:
    """
    The description on a table row, whatever order the columns come in.

    Taking the text before the first figure is right for the layouts that put
    the description first, and wrong for every layout that leads with a stock
    code -- there the text before the first figure is empty, and rows that
    multiply out perfectly were being dropped before the arithmetic was even
    tried. Four of them on one quotation in the client's batch, including a
    transport charge.

    So: prefer the text before the first figure, and when that is too short to
    be a description, fall back to the longest run of letters on the line.
    That holds for any column order, which is the point -- the batch contains
    eight table layouts and the ninth will differ again.
    """
    probe = _RAND_MARKER.sub(" ", mask_identifiers(line))
    first = _MONEY.search(probe)
    leading = line[: first.start()].strip(" .,:;|-_") if first else ""
    if len(leading) >= 3:
        return leading

    runs = [m.group(0).strip(" .,:;|-_") for m in _DESCRIPTION_RUN.finditer(line)]
    if not runs:
        return ""
    best = max(runs, key=len)

    # The run is greedy on purpose -- a description contains digits -- so it
    # reaches into the priced columns that follow. A description does not
    # contain a figure with cents, so cut at the first one.
    priced = _PRICED_COLUMN.search(best)
    if priced:
        best = best[: priced.start()]

    # Layouts that lead with a stock code usually put the unit next, so the
    # longest run starts with it: "EA DAMPCOURSE ..." is a unit column and a
    # description, not a description beginning with the word EA.
    best = _LEADING_UNIT.sub("", best, count=1)

    best = best.strip(" .,:;|-_")
    # A unit token on its own ("EA", "m3") is a column, not a description.
    if _UNIT_TOKEN.fullmatch(best.strip()):
        return ""
    return best


# A supplier's product code: the leading token on the layouts that put the code
# first. Letters, digits and the punctuation codes actually use. Deliberately
# anchored, deliberately short, and deliberately not a general identifier
# pattern -- the point is the *first* token on a priced row, not any code-shaped
# string anywhere in it.
_LEADING_CODE = re.compile(r"^\s*([A-Z0-9][A-Z0-9/\-.]{2,13})(?=\s)")


def _row_stock_code(line: str, quantity: Decimal, total: Decimal) -> Optional[str]:
    """
    The supplier's product code for a row, where the layout leads with one.

    Validated against the 20 reference documents, where the code was never
    captured at all: 33 of 34 extracted rows returned none, even though most
    of those rows *begin* with the code. It is read verbatim off the row, so
    it is exactly as corroborated as the description -- and like the
    description it is withheld rather than guessed when the row does not
    start with one.

    Refused when the leading token is one of the row's own figures, which is
    what keeps a quantity-first layout from reporting its quantity as a
    product code.
    """
    m = _LEADING_CODE.match(line)
    if not m:
        return None
    token = m.group(1).strip(".-/")
    if len(token) < 3:
        return None
    if any(ch.isalpha() for ch in token):
        return token

    # Several layouts in the batch use a purely numeric product code, so
    # refusing all-digit tokens loses most of them. What separates a code from
    # a quantity column is length and the absence of a decimal: quantities in
    # this corpus are one to three digits, sometimes with one decimal place,
    # while the codes are five digits or more and never carry a separator.
    if not re.fullmatch(r"\d{5,}", token):
        return None
    numeric = parse_money(token)
    if numeric is not None and numeric in (quantity, total):
        return None
    return token


def extract_line_items(lines: Iterable[str]) -> tuple[list[dict], list[str]]:
    """
    Table rows whose own arithmetic proves them, and nothing else.

    A row is kept only when quantity times unit price equals the line total
    the document prints. That is the same corroboration rule the totals use,
    and it does the same job: OCR confuses 1 with 7 and 8 with 3, and a line
    item is where a wrong digit turns into a wrong quantity of cement
    received. Rows that do not multiply out are reported as warnings so an
    operator knows the table was seen and not silently dropped.

    No column positions, no per-supplier table shapes -- the eight layouts in
    the client's batch place these columns differently and the ninth will
    differ again. What is constant is that a priced row contains a quantity,
    a unit price and a total that agree.
    """
    items: list[dict] = []
    warnings: list[str] = []
    for raw in lines:
        line = raw.strip()
        if len(line) < 12 or _ROW_NOISE.search(line) or _is_identifier_line(line):
            continue
        amounts = _money_on_line(line)
        if len(amounts) < 3:
            continue
        description = _row_description(line)
        total = amounts[-1]
        # Try each (quantity, unit_price) pair from the remaining figures.
        matched = None
        for qi in range(len(amounts) - 1):
            for pi in range(qi + 1, len(amounts) - 1):
                qty, price = amounts[qi], amounts[pi]
                if qty <= 0 or price <= 0:
                    continue
                if abs(qty * price - total) <= Decimal("0.05"):
                    matched = (qty, price)
                    break
            if matched:
                break
        if matched is None:
            warnings.append(
                f"A table row was read but its figures do not multiply out, so "
                f"it was not recorded as a line item: {line[:70]!r}"
            )
            continue
        if len(description) < 3:
            # The arithmetic proves a priced row is here, so saying nothing
            # would be the worst outcome: the row was seen, it is real, and
            # only its text is unreadable. An operator can supply a
            # description; they cannot supply a row they were never told about.
            warnings.append(
                f"A table row multiplies out but no description could be read "
                f"off it, so it was not recorded: {line[:70]!r}"
            )
            continue
        qty, price = matched
        unit_match = _UNIT_TOKEN.search(line)
        items.append({
            "description": re.sub(r"\s+", " ", description)[:200],
            # The row exactly as printed, because the cleaned description is
            # not enough for one job that matters: the delivery-note number on
            # the client's tax invoice sits *inside* the line text, after a
            # size like "1.200mm" that the description is deliberately cut at.
            # So the reference survives here and nowhere else, and
            # invoice_delivery_link_service needs it to propose a link at all.
            "source_line": re.sub(r"\s+", " ", line.strip())[:300],
            "stock_code": _row_stock_code(line, qty, total),
            "quantity": qty,
            "unit": unit_match.group(0) if unit_match else None,
            "unit_price": price,
            "line_total": total,
            # Proven against the row's own total. The description, the product
            # code and the unit are not: they are transcribed text, and
            # measured against the reference documents the code is right 26
            # times in 29 -- the three misses are OCR reading a letter as a
            # digit. Which is why a row goes to a person, and why the figures
            # are the only part anything downstream relies on.
            "confidence": 0.75,
        })
    return items, warnings


def _is_identifier_line(line: str) -> bool:
    """Whether masking would remove most of the line's digits."""
    masked = mask_identifiers(line)
    original_digits = sum(ch.isdigit() for ch in line)
    if original_digits == 0:
        return False
    return sum(ch.isdigit() for ch in masked) < original_digits / 2


def match_known_name(
    text: str,
    candidates: Iterable[tuple[str, str]],
    *,
    threshold: float = 0.78,
) -> Optional[Found]:
    """
    Find which of `candidates` the document names. `(id, name)` pairs in, `Found` out.

    Matched against names the system already holds rather than read out of the
    text, which is the only safe direction here. A project or site name lifted
    out of prose is a new string that matches nothing, and the whole purpose of
    reading it is to route the document to a record that exists -- so a value
    that is not one of those records is worse than none.

    Fuzzy, because OCR mangles these worse than anything else on the page. One
    project name appears across the client's twenty documents as "Dassenhoek",
    "DASSENHOEK", "dassenhoek", "DASSEN", "DASENHO" and "-_Dassenhoek": a
    substring test finds three of the six.

    Returns the best match above `threshold`, with its id as the value, or None.
    """
    from difflib import SequenceMatcher

    haystack = re.sub(r"[^a-z]", " ", (text or "").lower())
    words = [w for w in haystack.split() if len(w) >= 4]
    if not words:
        return None

    # Short, mostly-numeric identifiers -- a site or lot code like "A17" --
    # are matched exactly, as a standalone token, and never fuzzily. At that
    # length fuzzy matching cannot tell "A17" from "A175" or "A1", and
    # attaching a delivery to the wrong lot puts the material on the wrong
    # cost centre. Exact matching misses an OCR-damaged code, which is the
    # right way to be wrong here.
    raw_tokens = {
        t.lower() for t in re.findall(r"[A-Za-z]{1,4}\d{1,4}|\d{1,4}[A-Za-z]{1,4}", text or "")
    }

    best: Optional[Found] = None
    for identifier, name in candidates:
        needle = _normalise_name(name)
        if len(needle) < 4:
            compact = re.sub(r"[^a-z0-9]", "", (name or "").lower())
            if compact and compact in raw_tokens:
                found = Found(identifier, 0.9, f"matched code {name!r}")
                if best is None or found.confidence > best.confidence:
                    best = found
            continue
        # Exact containment first: cheap, and the common case.
        score = 0.0
        evidence = ""
        if needle in re.sub(r"\s", "", haystack):
            score, evidence = 0.95, name
        else:
            for word in words:
                ratio = SequenceMatcher(None, needle, word).ratio()
                if ratio > score:
                    score, evidence = ratio, word
                # A truncated reading ("dassen" for "dassenhoek") scores
                # poorly as a whole-string ratio but is a clear prefix.
                if len(word) >= 5 and needle.startswith(word) and len(word) / len(needle) >= 0.6:
                    prefix_score = 0.80 + 0.1 * (len(word) / len(needle))
                    if prefix_score > score:
                        score, evidence = prefix_score, word
        if score >= threshold and (best is None or score > best.confidence):
            best = Found(identifier, round(min(score, 0.95), 3), f"matched {evidence!r}")
    return best


def reconcile(fields: ScannedFields, zero_rated: Optional[list[Decimal]] = None) -> None:
    """
    Decide whether the three totals may be believed, in place.

    The arithmetic is the whole point. Any two of subtotal, VAT and total
    determine the third, so three independently OCR'd numbers that do not
    satisfy ``subtotal + vat == total`` contain at least one misread digit --
    and nothing on the page says which. Keeping the two that happen to agree
    would be picking a winner on no evidence, so all three are withdrawn and
    the document goes to a person.

    Document batch document 10 is the live example: subtotal 12,800.00 against a
    total of 72,800.00, which is a misread leading digit. Believing the total
    would record a liability seven times the real one.
    """
    zero_rated_list = list(zero_rated or [])
    sub = fields.subtotal.value if fields.subtotal else None
    vat = fields.vat_amount.value if fields.vat_amount else None
    total = fields.total_amount.value if fields.total_amount else None

    # A VAT figure that is not a plausible fraction of the subtotal was not a
    # VAT amount. This catches a registration number or a rate that slipped
    # through the label rules.
    if sub is not None and vat is not None and sub > 0:
        ratio = vat / sub
        if not (VAT_RATE_FLOOR <= ratio <= VAT_RATE_CEILING) and vat != 0:
            fields.review_reasons.append(
                f"The figure read as VAT ({vat}) is {ratio:.1%} of the subtotal "
                f"({sub}), which is not a VAT rate. It is probably not a VAT "
                f"amount, so it has been withheld."
            )
            fields.vat_amount = None
            vat = None

    if sub is not None and vat is not None and total is not None:
        if abs(sub + vat - total) <= RECONCILE_TOLERANCE:
            # Three numbers that agree corroborate each other.
            for found in (fields.subtotal, fields.vat_amount, fields.total_amount):
                if found is not None:
                    found.confidence = min(0.95, found.confidence + 0.1)
            return

        residual = total - sub - vat
        # A zero-rated or VAT-exempt component explains the gap on its own.
        # The Readymix pro formas carry a fuel levy that is exempt and shown
        # separately -- "Add Vat Zero Rated R 468.00" -- so the total is
        # subtotal plus VAT plus that levy. Reading the three labelled figures
        # and declaring them irreconcilable would reject a document that is
        # perfectly consistent, and these are the client's commonest supplier.
        if residual > 0 and _matches_zero_rated(residual, zero_rated_list):
            fields.warnings.append(
                f"The total exceeds subtotal plus VAT by {residual}, which "
                f"matches a zero-rated or VAT-exempt line on the document "
                f"(a levy or transport charge). Recorded as exempt, not as VAT."
            )
            fields.zero_rated_amount = residual
            for found in (fields.subtotal, fields.vat_amount, fields.total_amount):
                if found is not None:
                    found.confidence = min(0.92, found.confidence + 0.07)
            return

        # The subtotal and total may still corroborate each other through the
        # standard rate, in which case only the VAT figure is wrong. The
        # Lakeside quotation reads 21,476.55 / 3,220.47 / 24,698.02: the
        # subtotal grossed up at 15% is 24,698.03, so the pair is sound and it
        # is the VAT line that lost a digit. Withdrawing all three there would
        # throw away two good numbers to punish one bad one.
        if sub > 0 and abs(sub * (Decimal("1") + VAT_RATE) - total) <= Decimal("0.05"):
            fields.review_reasons.append(
                f"The VAT figure read ({vat}) does not fit: the subtotal "
                f"({sub}) and the total ({total}) agree with each other at the "
                f"standard rate, which implies VAT of {total - sub}. The VAT "
                f"line was misread and has been withheld."
            )
            fields.vat_amount = None
            return

        fields.review_reasons.append(
            f"The totals do not reconcile: subtotal {sub} plus VAT {vat} is "
            f"{sub + vat}, but the document's total reads {total}. At least one "
            f"of the three digits was misread, and nothing on the page says "
            f"which, so none of the three is reported."
        )
        fields.subtotal = fields.vat_amount = fields.total_amount = None
        return

    # Two of three: the pair must still be consistent with a VAT-bearing
    # document, but a missing third is normal on a zero-rated or exempt page.
    if sub is not None and total is not None:
        if total < sub - RECONCILE_TOLERANCE:
            fields.review_reasons.append(
                f"The total ({total}) is less than the subtotal ({sub}), which "
                f"cannot be right on a document that adds VAT. Both withheld."
            )
            fields.subtotal = fields.total_amount = None
            return
        implied = total - sub
        if sub > 0 and implied > 0:
            ratio = implied / sub
            if not (VAT_RATE_FLOOR <= ratio <= VAT_RATE_CEILING):
                fields.review_reasons.append(
                    f"No VAT line was read, and the gap between the subtotal "
                    f"({sub}) and the total ({total}) is {ratio:.1%} -- not a VAT "
                    f"rate. One of the two was misread, so both are withheld."
                )
                fields.subtotal = fields.total_amount = None
                return
        fields.warnings.append(
            "No VAT amount was read; it has been left empty rather than "
            "computed from the subtotal."
        )
        return

    if total is None:
        fields.review_reasons.append(
            "No document total could be read. Nothing may be posted from this "
            "document until a person supplies one."
        )


# ---- Entry point -------------------------------------------------------------

def parse_scanned_document(
    text: str,
    *,
    own_company_names: Iterable[str] = (),
    project_candidates: Iterable[tuple[str, str]] = (),
    site_candidates: Iterable[tuple[str, str]] = (),
) -> ScannedFields:
    """
    Read what can be corroborated off OCR text, and say what could not be.

    Never raises and never guesses. A field this cannot stand behind comes
    back as None with a reason in ``review_reasons``, which is what the
    posting path checks before it is allowed to create anything.
    """
    fields = ScannedFields()
    if not text or not text.strip():
        fields.review_reasons.append(
            "No text could be read off this document. It is most likely "
            "handwritten or too faint for OCR; it needs manual capture or an "
            "AI vision provider."
        )
        return fields

    lines = text.splitlines()

    doc_type, type_conf = classify(text)
    fields.document_type = doc_type
    fields.type_confidence = type_conf
    if doc_type is None:
        fields.review_reasons.append(
            "The document type could not be established from the text."
        )

    fields.document_number = extract_document_number(text)
    fields.document_date = extract_date(text)
    fields.supplier_name = extract_supplier(
        text, own_company_names, document_type=doc_type
    )

    fields.project_id = match_known_name(text, project_candidates)
    fields.site_id = match_known_name(text, site_candidates)

    fields.subtotal = _find_labelled(lines, _SUBTOTAL_LABELS)
    fields.vat_amount = _find_labelled(lines, _VAT_LABELS, reject=_EXCLUSIVE_HINT)
    fields.total_amount = _find_labelled(lines, _TOTAL_LABELS, reject=_EXCLUSIVE_HINT)

    # A subtotal that was also claimed as the total means only one figure was
    # on the page; it is the subtotal, and the total is genuinely absent.
    if (
        fields.subtotal is not None
        and fields.total_amount is not None
        and fields.subtotal.evidence == fields.total_amount.evidence
    ):
        fields.total_amount = None

    fields.line_items, item_warnings = extract_line_items(lines)
    fields.warnings.extend(item_warnings)

    reconcile(fields, zero_rated_amounts(lines))

    if fields.document_number is None:
        fields.review_reasons.append(
            "No document reference could be read, so this cannot be matched to "
            "an existing order or invoice automatically."
        )

    return fields
