"""
Supplier invoice line items -- capture, arithmetic, and the header variance.

Three things happen in this module and nothing else does:

  1. Lines are written, replaced and removed, transactionally, with the
     line numbers kept dense and in document order.

  2. Line arithmetic is computed in Decimal. Never float: 0.1 + 0.2 is not
     0.3 in binary floating point, and an invoice is a financial record.
     Every figure a supplier printed is kept as printed; a figure they did
     not print is derived and recorded as derived.

  3. The difference between the sum of the lines and the invoice header is
     reported, and never resolved. The header is authoritative -- it is what
     the supplier is owed and what every existing consumer of
     invoices.total_amount already sums. If the lines disagree with it, that
     disagreement is a finding for a person, not a number for this module to
     quietly adjust. A system that balances a tax invoice by editing it has
     falsified a financial record.

What this module does NOT do, deliberately:

  * It does not touch invoices.subtotal_amount, vat_amount or total_amount.
    Adding lines to an invoice must not change what the invoice says it is
    owed, or every report that already sums the header would shift the
    moment somebody captured line detail on an old invoice.

  * It does not create lines for an invoice that has none. A header-only
    invoice captured in 2024 has no recoverable line detail, and inventing
    plausible lines would put fabricated figures into BOQ expenditure.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.enums import AuditAction
from app.models.invoice import Invoice
from app.models.invoice_item import (
    DELIVERABLE_LINE_TYPES, LINE_SOURCES, LINE_TYPES, SOURCE_MANUAL,
    VAT_STANDARD, VAT_TREATMENTS, InvoiceItem,
)
from app.services import audit_service

# Two decimals for money, three for quantity, four for a unit rate. The
# scales match the columns in migration 0084 exactly, so nothing is rounded
# twice -- once here and again by the database -- which is how a line total
# ends up a cent away from the sum of its parts.
MONEY = Decimal("0.01")
QUANTITY = Decimal("0.001")
RATE = Decimal("0.0001")

# How far the sum of the lines may sit from the header before it is reported
# as a discrepancy. One cent per line is ordinary supplier rounding; beyond
# that somebody mis-captured a line or the document does not add up.
PER_LINE_TOLERANCE = Decimal("0.01")
MINIMUM_TOLERANCE = Decimal("0.02")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dec(value: Any) -> Optional[Decimal]:
    """
    Coerce to Decimal without ever going through binary float.

    str(value) rather than Decimal(value) for a float input: Decimal(0.1) is
    0.1000000000000000055511151231257827, and that tail survives into a
    rounded total often enough to matter.
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception as exc:  # noqa: BLE001 - any unparseable value is a validation error
        raise ValidationError(f"'{value}' is not a number.") from exc


def _q(value: Optional[Decimal], scale: Decimal) -> Optional[Decimal]:
    return None if value is None else value.quantize(scale, rounding=ROUND_HALF_UP)


def _f(value: Any) -> Optional[float]:
    """For JSON audit payloads, which cannot serialise Decimal."""
    return None if value is None else float(value)


# -- Line arithmetic -----------------------------------------------------------

@dataclass
class LineArithmetic:
    """
    One line's figures after derivation, plus what was derived.

    `derived` names every field this module computed rather than read off the
    document. A reviewer approving a payment is entitled to know which
    numbers came from the supplier and which came from us.
    """

    quantity: Optional[Decimal] = None
    unit_price_excl_vat: Optional[Decimal] = None
    discount_amount: Optional[Decimal] = None
    vat_rate: Optional[Decimal] = None
    vat_amount: Optional[Decimal] = None
    line_total_excl_vat: Optional[Decimal] = None
    line_total_incl_vat: Optional[Decimal] = None
    derived: list[str] = None  # type: ignore[assignment]
    warnings: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.derived is None:
            self.derived = []
        if self.warnings is None:
            self.warnings = []


def compute_line(
    *,
    quantity: Any = None,
    unit_price_excl_vat: Any = None,
    discount_amount: Any = None,
    discount_percent: Any = None,
    vat_treatment: str = VAT_STANDARD,
    vat_rate: Any = None,
    vat_amount: Any = None,
    line_total_excl_vat: Any = None,
    line_total_incl_vat: Any = None,
    default_vat_rate: Any = Decimal("15.00"),
) -> LineArithmetic:
    """
    Fill in whatever the document did not state, and only that.

    The rule throughout: a figure the supplier printed is kept exactly as
    printed, even when our own arithmetic disagrees with it. The
    disagreement is recorded as a warning. Overwriting the printed figure
    would make the record stop matching the paper, and the paper is the
    evidence.
    """
    out = LineArithmetic(
        quantity=_q(_dec(quantity), QUANTITY),
        unit_price_excl_vat=_q(_dec(unit_price_excl_vat), RATE),
        discount_amount=_q(_dec(discount_amount), MONEY),
        vat_rate=_q(_dec(vat_rate), Decimal("0.01")),
        vat_amount=_q(_dec(vat_amount), MONEY),
        line_total_excl_vat=_q(_dec(line_total_excl_vat), MONEY),
        line_total_incl_vat=_q(_dec(line_total_incl_vat), MONEY),
    )
    pct = _dec(discount_percent)

    # A percentage discount is expressed against the gross line, so it can
    # only be turned into an amount once there is a gross line to apply it
    # to. Doing it the other way round silently discounts nothing.
    gross: Optional[Decimal] = None
    if out.quantity is not None and out.unit_price_excl_vat is not None:
        gross = _q(out.quantity * out.unit_price_excl_vat, MONEY)

    if out.discount_amount is None and pct is not None and gross is not None:
        out.discount_amount = _q(gross * pct / Decimal("100"), MONEY)
        out.derived.append("discount_amount")

    # Net of VAT.
    if out.line_total_excl_vat is None and gross is not None:
        out.line_total_excl_vat = _q(gross - (out.discount_amount or Decimal("0")), MONEY)
        out.derived.append("line_total_excl_vat")
    elif out.line_total_excl_vat is not None and gross is not None:
        expected = _q(gross - (out.discount_amount or Decimal("0")), MONEY)
        if abs(expected - out.line_total_excl_vat) > PER_LINE_TOLERANCE:
            out.warnings.append(
                f"Line total {out.line_total_excl_vat} does not equal quantity x rate "
                f"less discount ({expected}). The printed figure is kept."
            )

    # VAT. Zero-rated, exempt and non-vatable lines carry none, and a rate
    # printed beside one is a transcription error -- migration 0084 refuses
    # to store it, so it is dropped here with a warning rather than causing
    # an opaque constraint violation at commit.
    if vat_treatment != VAT_STANDARD:
        carried_vat = (
            out.vat_amount not in (None, Decimal("0.00"))
            or out.vat_rate not in (None, Decimal("0.00"))
        )
        if carried_vat:
            out.warnings.append(
                f"A {vat_treatment.replace('_', ' ').lower()} line cannot carry VAT. "
                f"The rate and amount read from the document were not stored."
            )
        out.vat_rate = None
        out.vat_amount = Decimal("0.00")
        out.derived.append("vat_amount")

        # The VAT-inclusive total printed beside a rejected VAT figure has to
        # go with it. Keeping it left the row not adding up — excl 1 000.00,
        # VAT 0.00, incl 1 150.00 — and `line_totals` then reported R150.00 of
        # VAT inside the inclusive total with R0.00 of VAT recorded against it,
        # so a VAT return built off the per-treatment breakdown was wrong by
        # that much on every such line.
        #
        # The printed-figure rule still holds for everything we have reason to
        # trust. We have no reason to trust this one: it was computed from a
        # VAT amount the same document says cannot exist. On a line carrying no
        # VAT the inclusive total *is* the exclusive total.
        if carried_vat and out.line_total_excl_vat is not None:
            if (
                out.line_total_incl_vat is not None
                and out.line_total_incl_vat != out.line_total_excl_vat
            ):
                out.warnings.append(
                    f"The printed VAT-inclusive total {out.line_total_incl_vat} was "
                    f"derived from VAT this line cannot carry, so it was replaced with "
                    f"the exclusive total {out.line_total_excl_vat}."
                )
                out.line_total_incl_vat = out.line_total_excl_vat
                out.derived.append("line_total_incl_vat")
    else:
        # A line printed VAT-inclusive with its VAT stated, and no exclusive
        # figure. Common on a till slip and on the smaller merchants' invoices,
        # where the exclusive column simply is not printed.
        #
        # Without this the exclusive total stayed None while the inclusive one
        # was right, so `subtotal_excl_vat` understated the invoice by the
        # whole of that line while `total_incl_vat` was correct -- which makes
        # the two headline figures disagree by an amount no VAT rate explains.
        # Deriving it is subtraction, not an estimate: incl minus vat is excl
        # by definition, and both figures came off the document.
        if (
            out.line_total_excl_vat is None
            and out.line_total_incl_vat is not None
            and out.vat_amount is not None
        ):
            out.line_total_excl_vat = _q(
                out.line_total_incl_vat - out.vat_amount, MONEY,
            )
            out.derived.append("line_total_excl_vat")

        if out.vat_rate is None and out.vat_amount is None:
            fallback = _dec(default_vat_rate)
            if fallback is not None:
                out.vat_rate = _q(fallback, Decimal("0.01"))
                out.derived.append("vat_rate")
        if out.vat_amount is None and out.vat_rate is not None and out.line_total_excl_vat is not None:
            out.vat_amount = _q(
                out.line_total_excl_vat * out.vat_rate / Decimal("100"), MONEY,
            )
            out.derived.append("vat_amount")
        # The reverse: a VAT amount with no rate tells us the rate, which is
        # the usual shape of an older scanned invoice.
        if out.vat_rate is None and out.vat_amount is not None and out.line_total_excl_vat:
            out.vat_rate = _q(
                out.vat_amount * Decimal("100") / out.line_total_excl_vat, Decimal("0.01"),
            )
            out.derived.append("vat_rate")

    # Gross of VAT.
    if out.line_total_incl_vat is None and out.line_total_excl_vat is not None:
        out.line_total_incl_vat = _q(
            out.line_total_excl_vat + (out.vat_amount or Decimal("0")), MONEY,
        )
        out.derived.append("line_total_incl_vat")
    elif (
        out.line_total_incl_vat is not None
        and out.line_total_excl_vat is not None
        and out.vat_amount is not None
    ):
        expected = _q(out.line_total_excl_vat + out.vat_amount, MONEY)
        if abs(expected - out.line_total_incl_vat) > PER_LINE_TOLERANCE:
            out.warnings.append(
                f"Line total including VAT {out.line_total_incl_vat} does not equal "
                f"{out.line_total_excl_vat} + {out.vat_amount}. The printed figure is kept."
            )
    # One more real shape: the document shows only the VAT-inclusive total.
    elif out.line_total_incl_vat is not None and out.line_total_excl_vat is None:
        rate = out.vat_rate if vat_treatment == VAT_STANDARD else Decimal("0")
        if rate is not None:
            out.line_total_excl_vat = _q(
                out.line_total_incl_vat * Decimal("100") / (Decimal("100") + rate), MONEY,
            )
            out.derived.append("line_total_excl_vat")
            if out.vat_amount is None:
                out.vat_amount = _q(
                    out.line_total_incl_vat - out.line_total_excl_vat, MONEY,
                )
                out.derived.append("vat_amount")

    return out


# -- Reading -------------------------------------------------------------------

def _invoice_or_404(db: Session, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError(f"Invoice {invoice_id} not found.")
    return invoice


def list_items(db: Session, invoice_id: uuid.UUID) -> list[InvoiceItem]:
    return (
        db.query(InvoiceItem)
        .filter(InvoiceItem.invoice_id == invoice_id)
        .order_by(InvoiceItem.line_number)
        .all()
    )


def line_totals(db: Session, invoice_id: uuid.UUID) -> dict:
    """
    What the lines add up to, by VAT treatment and by line type.

    Reported alongside the header, never instead of it. The breakdown is
    what makes a mixed-VAT invoice checkable: a single total cannot show
    that the zero-rated portion was treated as zero-rated.
    """
    items = list_items(db, invoice_id)
    excl = Decimal("0")
    vat = Decimal("0")
    incl = Decimal("0")
    by_treatment: dict[str, dict] = {}
    by_type: dict[str, Decimal] = {}

    for item in items:
        item_excl = _dec(item.line_total_excl_vat) or Decimal("0")
        item_vat = _dec(item.vat_amount) or Decimal("0")
        item_incl = _dec(item.line_total_incl_vat)
        if item_incl is None:
            item_incl = item_excl + item_vat
        excl += item_excl
        vat += item_vat
        incl += item_incl

        bucket = by_treatment.setdefault(
            item.vat_treatment, {"excl_vat": Decimal("0"), "vat": Decimal("0"), "lines": 0},
        )
        bucket["excl_vat"] += item_excl
        bucket["vat"] += item_vat
        bucket["lines"] += 1
        by_type[item.line_type] = by_type.get(item.line_type, Decimal("0")) + item_excl

    return {
        "line_count": len(items),
        "subtotal_excl_vat": _f(_q(excl, MONEY)),
        "vat_amount": _f(_q(vat, MONEY)),
        "total_incl_vat": _f(_q(incl, MONEY)),
        "by_vat_treatment": {
            treatment: {
                "excl_vat": _f(_q(values["excl_vat"], MONEY)),
                "vat": _f(_q(values["vat"], MONEY)),
                "lines": values["lines"],
            }
            for treatment, values in sorted(by_treatment.items())
        },
        "by_line_type": {
            line_type: _f(_q(amount, MONEY))
            for line_type, amount in sorted(by_type.items())
        },
        # Lines with no money on them at all. Usually a description-only line
        # the supplier printed as a note; occasionally a capture that was
        # left half-finished, which is worth surfacing either way.
        "lines_without_amount": sum(
            1 for i in items
            if i.line_total_excl_vat is None and i.line_total_incl_vat is None
        ),
    }


def reconcile_against_header(db: Session, invoice_id: uuid.UUID) -> dict:
    """
    Compare the lines with the header the supplier printed.

    Returns a finding, not a correction. `state` is one of:

      NO_LINES          header-only invoice; nothing to compare, and this is
                        the normal state of everything captured before 0084
      BALANCED          the lines add up to the header within tolerance
      PARTIAL_LINES     some lines carry no amount, so the sum is a floor
                        rather than a total and cannot be compared
      DISCREPANCY       the lines and the header disagree

    DISCREPANCY is never resolved automatically in either direction. Which
    of the two numbers is wrong is a question about the paper document.
    """
    invoice = _invoice_or_404(db, invoice_id)
    totals = line_totals(db, invoice_id)
    header_total = _dec(invoice.total_amount) or Decimal("0")

    # A credit note's header is negative — that is the whole point of the
    # convention, so every existing `sum(total_amount)` nets it without a
    # special case. Its *lines* are positive and cannot be otherwise:
    # InvoiceItemWrite constrains quantity to gt=0 and migration 0084's
    # ck_invoice_item_quantity_positive enforces it in the database.
    #
    # Comparing the two directly therefore reported a DISCREPANCY of exactly
    # twice the value on every credit note that carried lines — permanently,
    # and in the one state this function documents as never auto-resolvable,
    # so it silted up the review queue with findings that were never real.
    # `material_position` and `boq_financial_service` already compensate for
    # the same asymmetry; this was the consumer that did not.
    if getattr(invoice, "document_kind", "TAX_INVOICE") == "CREDIT_NOTE":
        header_total = abs(header_total)

    if totals["line_count"] == 0:
        return {
            "state": "NO_LINES",
            "header_total": _f(_q(header_total, MONEY)),
            "line_total": None,
            "difference": None,
            "tolerance": None,
            "message": (
                "This invoice has no line items. The header total is the only "
                "financial figure on record, which is how every invoice captured "
                "before line items existed still reads."
            ),
            **totals,
        }

    if totals["lines_without_amount"]:
        return {
            "state": "PARTIAL_LINES",
            "header_total": _f(_q(header_total, MONEY)),
            "line_total": totals["total_incl_vat"],
            "difference": None,
            "tolerance": None,
            "message": (
                f"{totals['lines_without_amount']} of {totals['line_count']} lines carry "
                f"no amount, so the lines cannot be compared with the header total."
            ),
            **totals,
        }

    line_total = _dec(totals["total_incl_vat"]) or Decimal("0")
    tolerance = max(MINIMUM_TOLERANCE, PER_LINE_TOLERANCE * Decimal(totals["line_count"]))
    difference = _q(line_total - header_total, MONEY)
    balanced = abs(difference) <= tolerance

    return {
        "state": "BALANCED" if balanced else "DISCREPANCY",
        "header_total": _f(_q(header_total, MONEY)),
        "line_total": _f(_q(line_total, MONEY)),
        "difference": _f(difference),
        "tolerance": _f(tolerance),
        "message": (
            "The line items add up to the invoice total."
            if balanced else
            f"The line items add up to {line_total}, and the invoice header says "
            f"{header_total} -- a difference of {difference}. The header is left as the "
            f"supplier issued it; check the document before changing either figure."
        ),
        **totals,
    }


# -- Writing -------------------------------------------------------------------

def _validate_choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    if value not in allowed:
        raise ValidationError(
            f"{field} must be one of {', '.join(allowed)}; got '{value}'."
        )
    return value


def _checked_boq_item_id(db: Session, boq_item_id, project_id):
    """
    Refuse a BOQ item that belongs to another project.

    `boq_item_id` is the field that routes money to a cost line, and it was
    taken straight from the request. A line on project A pointing at a BOQ item
    of project B is counted in A's `allocated_to_boq_excl_vat` — the report
    scopes its query by the *invoice's* project — but dropped from A's per-item
    listing, which only walks A's own BOQ items. The project total and the sum
    of the rows under it then disagree, with nothing anywhere saying why.

    The same care is already taken over a line's `project_id` a few lines
    above; this is the field that actually decides where the cost lands.
    """
    if boq_item_id is None:
        return None

    from app.models.boq import BOQHeader, BOQItem, BOQSection

    owner = (
        db.query(BOQHeader.project_id)
        .join(BOQSection, BOQSection.boq_header_id == BOQHeader.id)
        .join(BOQItem, BOQItem.boq_section_id == BOQSection.id)
        .filter(BOQItem.id == boq_item_id)
        .first()
    )
    if owner is None:
        raise ValidationError("That BOQ item does not exist.")
    if project_id is not None and owner[0] != project_id:
        raise ValidationError(
            "That BOQ item belongs to a different project from this invoice line. "
            "Allocating to it would add the cost to this project's total while "
            "leaving it out of the per-item breakdown, so the two would disagree."
        )
    return boq_item_id


def _checked_site_id(db: Session, site_id, project_id):
    """Refuse a site from another project, for the same reason."""
    if site_id is None:
        return None

    from app.models.site import Site

    owner = db.query(Site.project_id).filter(Site.id == site_id).first()
    if owner is None:
        raise ValidationError("That site does not exist.")
    if project_id is not None and owner[0] != project_id:
        raise ValidationError(
            "That site belongs to a different project from this invoice line."
        )
    return site_id


def _build(
    db: Session,
    invoice: Invoice,
    data: dict,
    line_number: int,
    actor_id: Optional[uuid.UUID],
) -> tuple[InvoiceItem, list[str]]:
    description = (data.get("description") or "").strip()
    if not description:
        raise ValidationError(
            "Every invoice line needs the description the supplier printed. "
            "A line with no description cannot be checked against the document."
        )
    treatment = _validate_choice(
        data.get("vat_treatment") or VAT_STANDARD, VAT_TREATMENTS, "vat_treatment",
    )
    line_type = _validate_choice(
        data.get("line_type") or "MATERIAL", LINE_TYPES, "line_type",
    )
    source = _validate_choice(
        data.get("source") or SOURCE_MANUAL, LINE_SOURCES, "source",
    )

    maths = compute_line(
        quantity=data.get("quantity"),
        unit_price_excl_vat=data.get("unit_price_excl_vat"),
        discount_amount=data.get("discount_amount"),
        discount_percent=data.get("discount_percent"),
        vat_treatment=treatment,
        vat_rate=data.get("vat_rate"),
        vat_amount=data.get("vat_amount"),
        line_total_excl_vat=data.get("line_total_excl_vat"),
        line_total_incl_vat=data.get("line_total_incl_vat"),
        # The invoice's own rate when it has one, so a 14%-era historical
        # document is not re-rated at 15% by a default that did not apply
        # when it was issued.
        default_vat_rate=invoice.vat_rate_used if invoice.vat_rate_used is not None else Decimal("15.00"),
    )

    # A project split must stay inside the company that owns the invoice's
    # project. Allowing an arbitrary project_id here would make a line item
    # a route around project isolation: the invoice is scoped, the line
    # would not be.
    #
    # An unknown company on either side is refused rather than allowed.
    # projects.company_id is nullable, and comparing two NULLs comes out
    # equal — which would make every project with no company recorded
    # allocatable from every other. The isolation boundary cannot be
    # established, so the split is not permitted. Nothing depends on the
    # permissive reading: splitting one invoice across projects is new, and
    # the ordinary case leaves project_id unset and inherits the invoice's.
    line_project_id = data.get("project_id")
    if line_project_id is not None and line_project_id != invoice.project_id:
        from app.models.project import Project
        target = db.get(Project, line_project_id)
        owner = db.get(Project, invoice.project_id)
        if target is None:
            raise ValidationError(f"Project {line_project_id} not found.")
        if (
            owner is None
            or owner.company_id is None
            or target.company_id is None
            or target.company_id != owner.company_id
        ):
            raise ValidationError(
                "An invoice line can only be allocated to another project in the same "
                "company as the invoice, and both projects must have a company "
                "recorded. Leave the line's project unset to allocate it to the "
                "invoice's own project."
            )

    item = InvoiceItem(
        invoice_id=invoice.id,
        line_number=line_number,
        supplier_product_code=(data.get("supplier_product_code") or None),
        description=description,
        normalised_description=(data.get("normalised_description") or None),
        item_id=data.get("item_id"),
        quantity=maths.quantity,
        unit=(data.get("unit") or None),
        unit_price_excl_vat=maths.unit_price_excl_vat,
        discount_amount=maths.discount_amount,
        discount_percent=_q(_dec(data.get("discount_percent")), Decimal("0.001")),
        vat_treatment=treatment,
        vat_rate=maths.vat_rate,
        vat_amount=maths.vat_amount,
        line_total_excl_vat=maths.line_total_excl_vat,
        line_total_incl_vat=maths.line_total_incl_vat,
        line_type=line_type,
        project_id=line_project_id,
        site_id=_checked_site_id(db, data.get("site_id"), line_project_id or invoice.project_id),
        boq_item_id=_checked_boq_item_id(
            db, data.get("boq_item_id"), line_project_id or invoice.project_id
        ),
        source_document_id=data.get("source_document_id"),
        extraction_confidence=_q(_dec(data.get("extraction_confidence")), Decimal("0.001")),
        source=source,
        notes=(data.get("notes") or None),
        created_by=actor_id,
    )
    return item, maths.warnings


def replace_items(
    db: Session,
    invoice_id: uuid.UUID,
    rows: Iterable[dict],
    actor_id: Optional[uuid.UUID],
) -> dict:
    """
    Make these the invoice's lines, replacing whatever was there.

    A full replace rather than a patch, for the same reason the allocation
    endpoint in 0083 is a PUT: the lines of an invoice are one object read
    off one document, and the only way to remove a line that was captured in
    error is to send the set without it.

    Deleting a line takes its allocations with it -- the foreign key in 0084
    is ON DELETE CASCADE -- so a reconciliation that referred to a line that
    no longer exists cannot be left behind. That is destructive, which is
    why `preserved_allocations` is returned: the caller is told how many
    reconciliation decisions were discarded, rather than finding out later.
    """
    invoice = _invoice_or_404(db, invoice_id)
    rows = list(rows)

    existing = list_items(db, invoice_id)
    discarded = _allocation_count(db, [i.id for i in existing]) if existing else 0

    before = [_snapshot(i) for i in existing]
    for item in existing:
        db.delete(item)
    # Flush the deletes before the inserts, or the unique index on
    # (invoice_id, line_number) fires against rows that are on their way out.
    db.flush()

    warnings: list[str] = []
    created: list[InvoiceItem] = []
    for index, row in enumerate(rows, start=1):
        # Line numbers are assigned here rather than taken from the caller.
        # A supplier's own numbering has gaps and repeats, and the unique
        # index does not; renumbering on capture is what keeps a document
        # with two lines labelled "3" from being rejected outright.
        item, row_warnings = _build(db, invoice, row, index, actor_id)
        db.add(item)
        created.append(item)
        warnings.extend(f"Line {index}: {w}" for w in row_warnings)

    db.flush()

    audit_service.write_event(
        db, AuditAction.UPDATE, "invoice_items", actor_id, invoice.id,
        before_value={"lines": before, "allocations_discarded": discarded},
        after_value={"lines": [_snapshot(i) for i in created]},
        notes=(
            "Invoice line items replaced. The invoice header total was not changed: "
            "it is what the supplier issued."
        ),
    )
    db.commit()

    report = reconcile_against_header(db, invoice_id)
    report["warnings"] = warnings
    report["allocations_discarded"] = discarded
    return report


def add_item(
    db: Session, invoice_id: uuid.UUID, row: dict, actor_id: Optional[uuid.UUID],
) -> InvoiceItem:
    """Append one line to the end of the invoice."""
    invoice = _invoice_or_404(db, invoice_id)
    existing = list_items(db, invoice_id)
    next_number = (max((i.line_number for i in existing), default=0)) + 1
    item, _warnings = _build(db, invoice, row, next_number, actor_id)
    db.add(item)
    db.flush()
    audit_service.write_event(
        db, AuditAction.CREATE, "invoice_item", actor_id, item.id,
        after_value=_snapshot(item),
    )
    db.commit()
    db.refresh(item)
    return item


def update_item(
    db: Session, item_id: uuid.UUID, changes: dict, actor_id: Optional[uuid.UUID],
) -> InvoiceItem:
    """
    Change one line, recomputing whatever the change invalidates.

    The whole line is rebuilt from its current values merged with the
    changes, rather than the changed fields being written in isolation: a new
    quantity with the old line total is a line that no longer adds up, and
    patching one field at a time is how that happens.
    """
    item = db.get(InvoiceItem, item_id)
    if item is None:
        raise NotFoundError(f"Invoice line {item_id} not found.")
    invoice = _invoice_or_404(db, item.invoice_id)
    before = _snapshot(item)

    merged = _snapshot(item)
    # A field the caller is changing must drop the figures derived from it,
    # or compute_line will keep the stale derived value as though the
    # document had printed it.
    if "quantity" in changes or "unit_price_excl_vat" in changes:
        merged.pop("line_total_excl_vat", None)
        merged.pop("line_total_incl_vat", None)
        merged.pop("vat_amount", None)
    if "vat_rate" in changes or "vat_treatment" in changes:
        merged.pop("vat_amount", None)
        merged.pop("line_total_incl_vat", None)
    merged.update(changes)

    rebuilt, warnings = _build(db, invoice, merged, item.line_number, item.created_by)
    for field in (
        "supplier_product_code", "description", "normalised_description", "item_id",
        "quantity", "unit", "unit_price_excl_vat", "discount_amount", "discount_percent",
        "vat_treatment", "vat_rate", "vat_amount", "line_total_excl_vat",
        "line_total_incl_vat", "line_type", "project_id", "site_id", "boq_item_id",
        "source_document_id", "extraction_confidence", "notes",
    ):
        setattr(item, field, getattr(rebuilt, field))
    # A line a person edited is no longer the model's reading of the
    # document, whatever it was before.
    if changes:
        item.source = SOURCE_MANUAL

    audit_service.write_event(
        db, AuditAction.UPDATE, "invoice_item", actor_id, item.id,
        before_value=before, after_value=_snapshot(item),
        notes="; ".join(warnings) if warnings else None,
    )
    db.commit()
    db.refresh(item)
    return item


def delete_item(db: Session, item_id: uuid.UUID, actor_id: Optional[uuid.UUID]) -> dict:
    """
    Remove one line, and say what reconciliation went with it.

    Renumbers the lines that follow so the numbering stays dense. Allocations
    against the deleted line cascade away; the count is returned because
    discarding somebody's reconciliation decision silently is worse than the
    deletion itself.
    """
    item = db.get(InvoiceItem, item_id)
    if item is None:
        raise NotFoundError(f"Invoice line {item_id} not found.")
    invoice_id = item.invoice_id
    before = _snapshot(item)
    discarded = _allocation_count(db, [item.id])

    db.delete(item)
    db.flush()
    for position, remaining in enumerate(list_items(db, invoice_id), start=1):
        if remaining.line_number != position:
            remaining.line_number = position
    audit_service.write_event(
        db, AuditAction.DELETE, "invoice_item", actor_id, item_id,
        before_value={**before, "allocations_discarded": discarded},
    )
    db.commit()
    return {
        "deleted": str(item_id),
        "allocations_discarded": discarded,
        "remaining_lines": len(list_items(db, invoice_id)),
    }


def _allocation_count(db: Session, item_ids: list[uuid.UUID]) -> int:
    if not item_ids:
        return 0
    from app.models.invoice_delivery_link import InvoiceDeliveryAllocation
    return (
        db.query(InvoiceDeliveryAllocation)
        .filter(InvoiceDeliveryAllocation.invoice_item_id.in_(item_ids))
        .count()
    )


def _snapshot(item: InvoiceItem) -> dict:
    """
    A JSON-safe copy of a line, for audit payloads and for rebuilding.

    Decimal and UUID both break the JSON audit columns, so both are coerced
    here. That is not a theoretical concern: the 2026-10-16 changelog entry
    records this exact bug reaching production.
    """
    return {
        "line_number": item.line_number,
        "supplier_product_code": item.supplier_product_code,
        "description": item.description,
        "normalised_description": item.normalised_description,
        "item_id": str(item.item_id) if item.item_id else None,
        "quantity": _f(item.quantity),
        "unit": item.unit,
        "unit_price_excl_vat": _f(item.unit_price_excl_vat),
        "discount_amount": _f(item.discount_amount),
        "discount_percent": _f(item.discount_percent),
        "vat_treatment": item.vat_treatment,
        "vat_rate": _f(item.vat_rate),
        "vat_amount": _f(item.vat_amount),
        "line_total_excl_vat": _f(item.line_total_excl_vat),
        "line_total_incl_vat": _f(item.line_total_incl_vat),
        "line_type": item.line_type,
        "project_id": str(item.project_id) if item.project_id else None,
        "site_id": str(item.site_id) if item.site_id else None,
        "boq_item_id": str(item.boq_item_id) if item.boq_item_id else None,
        "source_document_id": str(item.source_document_id) if item.source_document_id else None,
        "extraction_confidence": _f(item.extraction_confidence),
        "source": item.source,
        "notes": item.notes,
    }


# -- From an extracted document ------------------------------------------------

def rows_from_extraction(payload, *, source_document_id: Optional[uuid.UUID] = None) -> list[dict]:
    """
    Turn a DocumentExtractionPayload's line items into capture rows.

    Classification of non-stock lines happens here on the description alone,
    deliberately: "Transport" and "Fuel levy" are not materials and must not
    be reconcilable against a delivery note, because nobody delivers a levy
    and matching one against delivered stock would count a charge as goods
    that never arrived.

    Confidence travels with the line. A line read at 0.4 and a line read at
    0.95 are stored identically otherwise, and a reviewer approving a
    payment needs to see the difference.
    """
    from app.models.invoice_item import (
        LINE_DISCOUNT, LINE_FUEL_LEVY, LINE_MATERIAL, LINE_ROUNDING,
        LINE_TRANSPORT, SOURCE_AI_EXTRACTED,
    )

    non_stock = (
        (LINE_TRANSPORT, ("transport", "delivery charge", "delivery fee", "cartage",
                          "freight", "courier", "haulage")),
        (LINE_FUEL_LEVY, ("fuel levy", "fuel surcharge", "diesel levy")),
        (LINE_DISCOUNT, ("discount", "settlement disc", "rebate")),
        (LINE_ROUNDING, ("rounding", "round off", "round-off")),
    )

    rows: list[dict] = []
    for line in getattr(payload, "line_items", None) or []:
        description = (getattr(line, "description", None) or "").strip()
        if not description:
            # A line with no description cannot be checked against the paper,
            # and a placeholder would be a fabricated line.
            continue
        lowered = description.lower()
        line_type = LINE_MATERIAL
        for candidate, needles in non_stock:
            if any(needle in lowered for needle in needles):
                line_type = candidate
                break

        rows.append({
            "description": description,
            "supplier_product_code": getattr(line, "stock_code", None),
            "quantity": getattr(line, "quantity", None),
            "unit": getattr(line, "unit", None),
            "unit_price_excl_vat": getattr(line, "unit_price", None),
            "discount_amount": getattr(line, "discount", None),
            "vat_rate": getattr(line, "vat_rate", None),
            "line_total_excl_vat": getattr(line, "line_total", None),
            "line_type": line_type,
            "source": SOURCE_AI_EXTRACTED,
            "source_document_id": source_document_id,
            "extraction_confidence": getattr(line, "confidence", None),
        })
    return rows


def capture_from_extraction(
    db: Session,
    invoice_id: uuid.UUID,
    payload,
    actor_id: Optional[uuid.UUID],
    *,
    source_document_id: Optional[uuid.UUID] = None,
) -> dict:
    """
    Write the extracted lines onto an invoice that has none.

    Refuses when the invoice already has lines. An extraction arriving a
    second time -- a re-scan, a retried job, a duplicate upload -- must not
    silently replace what a person has since checked and corrected.
    """
    existing = list_items(db, invoice_id)
    if existing:
        raise ConflictError(
            f"Invoice {invoice_id} already has {len(existing)} line item(s). "
            f"Replace them explicitly if the extraction should overwrite them."
        )
    rows = rows_from_extraction(payload, source_document_id=source_document_id)
    if not rows:
        return {
            **reconcile_against_header(db, invoice_id),
            "warnings": ["No line items could be read from the document."],
            "allocations_discarded": 0,
        }
    return replace_items(db, invoice_id, rows, actor_id)


def deliverable_items(db: Session, invoice_id: uuid.UUID) -> list[InvoiceItem]:
    """The lines that represent goods, and so can be matched to a delivery note."""
    return [i for i in list_items(db, invoice_id) if i.line_type in DELIVERABLE_LINE_TYPES]
