"""Invoice service."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.invoice import Invoice
from app.models.project import Project
from app.schemas.invoice import InvoiceCreate, InvoiceUpdate
from app.services import audit_service, credit_note_service
from app.models.enums import AuditAction, RecordStatus

from app.core.logging_config import get_logger

logger = get_logger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.schemas.invoice_item import CreditNoteCreate, ExternalInvoiceCreate


def _get_or_404(db: Session, invoice_id: uuid.UUID) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if not inv:
        raise NotFoundError(f"Invoice {invoice_id} not found.")
    return inv


def list_invoices(db: Session, project_id: uuid.UUID) -> list[Invoice]:
    project = db.get(Project, project_id)
    if not project:
        raise NotFoundError(f"Project {project_id} not found.")
    return (
        db.query(Invoice)
        .filter(Invoice.project_id == project_id)
        .order_by(Invoice.captured_at.desc())
        .all()
    )


def get_invoice(db: Session, invoice_id: uuid.UUID) -> Invoice:
    return _get_or_404(db, invoice_id)



def create_invoice(
    db: Session,
    project_id: uuid.UUID,
    data: InvoiceCreate,
    captured_by_id: uuid.UUID,
    commit: bool = True,
) -> Invoice:
    """
    Capture a supplier invoice.

    `commit` lets a caller own the transaction boundary.

    Left True this behaves exactly as it always has. Passed False the row is
    flushed but not committed, and the fire-and-forget notification below is
    skipped -- it ends in a commit of its own, which would commit the caller's
    whole transaction early and quietly defeat the point of asking.

    The receipt posting path needs this. A cash receipt creates a purchase and
    its settlement together, and the two were separate transactions: by the
    time a payment failure was visible the invoice was already durable, so the
    code compensated by deleting it again. Compensation handles an exception,
    but it cannot handle the process dying between the two commits -- nothing
    is left running to compensate, and what remains is an unpaid payable for
    money that has already left the till, which the next person to see it pays
    a second time. One transaction is rolled back by the database itself when
    the connection drops.
    """
    project = db.get(Project, project_id)
    if not project:
        raise NotFoundError(f"Project {project_id} not found.")

    # Uniqueness: (supplier_id, invoice_number)
    existing = (
        db.query(Invoice)
        .filter(
            Invoice.supplier_id == data.supplier_id,
            Invoice.invoice_number == data.invoice_number,
        )
        .first()
    )
    if existing:
        raise ConflictError(
            f"Invoice '{data.invoice_number}' already exists for this supplier."
        )

    now = datetime.now(timezone.utc)
    # Auto-calculate due_date from supplier payment_due_days when not provided
    computed_due_date = data.due_date
    if not computed_due_date and data.invoice_date:
        from app.models.supplier import Supplier as _SupModel
        from datetime import timedelta
        _sup = db.get(_SupModel, data.supplier_id)
        if _sup and _sup.payment_due_days:
            computed_due_date = data.invoice_date + timedelta(days=_sup.payment_due_days)

    invoice = Invoice(
        invoice_number=data.invoice_number,
        supplier_id=data.supplier_id,
        project_id=project_id,
        site_id=data.site_id,
        purchase_order_id=data.purchase_order_id,
        invoice_date=data.invoice_date,
        due_date=computed_due_date,
        subtotal_amount=data.subtotal_amount,
        vat_amount=data.vat_amount,
        total_amount=data.total_amount,
        # Without this the column falls to its server_default of 15.00 and a
        # 14%-era historical invoice is silently re-rated at today's rate --
        # which is exactly what invoice_item_service._build passes
        # `default_vat_rate=invoice.vat_rate_used` to prevent. The schema has
        # accepted this field all along; it was simply never stored.
        vat_rate_used=data.vat_rate_used,
        status="DRAFT",
        captured_by=captured_by_id,
        captured_at=now,
        notes=data.notes,
    )
    db.add(invoice)
    db.flush()

    audit_service.write_event(
        db, AuditAction.CREATE, "invoice", captured_by_id, invoice.id,
        after_value={"invoice_number": data.invoice_number, "total": float(data.total_amount)},
    )
    # Note: auto-reconciliation is available via POST /alerts/scan and
    # the procurement_matching_service. It is intentionally NOT triggered
    # automatically here to prevent overwriting manual match records.

    # Resolve supplier name once — used by both the in-app and WhatsApp alerts below
    _supplier_name = "Unknown supplier"
    try:
        from app.models.supplier import Supplier as _Sup
        _s = db.get(_Sup, data.supplier_id)
        if _s:
            _supplier_name = _s.name
    except Exception:
        pass

    # Reactive alert: invoice captured but not yet matched (in-app, existing behaviour)
    try:
        from app.models.alert import SystemAlert
        from app.models.enums import AlertType, AlertSeverity, AlertStatus
        db.add(SystemAlert(
            project_id=project_id,
            reference_type="invoice",
            reference_id=invoice.id,
            alert_type=AlertType.INVOICE_UNMATCHED,
            severity=AlertSeverity.LOW,
            title=f"Invoice captured — not yet matched: {data.invoice_number}",
            message=(
                f"Invoice {data.invoice_number} from {_supplier_name} "
                f"(R{float(data.total_amount):,.2f}) has been captured and awaits reconciliation."
            ),
            status=AlertStatus.OPEN,
            notification_channel="in_app",
            created_at=now,
        ))
    except Exception:
        pass  # never block invoice creation due to alert failure

    if commit:
        db.commit()
        db.refresh(invoice)
    else:
        # Flushed, not committed: the row gets its id and any constraint
        # violation surfaces here rather than at the caller's commit, while
        # the caller keeps the power to roll the whole thing back.
        db.flush()

    # Phase 3Q.3: WhatsApp notification — invoice captured (fire-and-forget).
    # Skipped when the caller owns the transaction: enqueue_direct ends in a
    # commit, which would commit the caller's work early.
    if commit:
        try:
            from app.services.notification_service import enqueue_direct
            from app.models.enums import AlertSeverity
            enqueue_direct(
                db,
                alert_type=AlertType.INVOICE_CAPTURED,
                severity=AlertSeverity.LOW,
                title=f"Invoice Captured: {invoice.invoice_number}",
                message=(
                    f"Invoice {invoice.invoice_number} from {_supplier_name} "
                    f"(R{float(invoice.total_amount):,.2f}) has been captured."
                ),
                project_id=project_id,
                entity_type="invoice",
                entity_id=invoice.id,
            )
            db.commit()
        except Exception:
            pass

    return invoice


def resolve_supplier(
    db: Session, supplier_id: Optional[uuid.UUID], supplier_name: Optional[str],
) -> uuid.UUID:
    """
    Find the supplier an external invoice is from.

    A name resolves against suppliers already on file, case- and
    whitespace-insensitively. It never creates one. "Do not create duplicate
    suppliers" is the rule, and a typed string is exactly how a second
    "Buildit" appears beside "Build It" — after which supplier balances are
    split across two accounts and neither is right.
    """
    from app.models.supplier import Supplier

    if supplier_id is not None:
        supplier = db.get(Supplier, supplier_id)
        if supplier is None:
            raise NotFoundError(f"Supplier {supplier_id} not found.")
        return supplier.id

    needle = (supplier_name or "").strip()
    if not needle:
        raise ValidationError("A supplier is required to record an invoice.")

    matches = (
        db.query(Supplier)
        .filter(func.lower(func.trim(Supplier.name)) == needle.lower())
        .all()
    )
    if len(matches) == 1:
        return matches[0].id
    if len(matches) > 1:
        raise ConflictError(
            f"{len(matches)} suppliers are named '{needle}'. Choose one by id — "
            f"guessing which account the invoice belongs to would split the balance."
        )
    raise NotFoundError(
        f"No supplier named '{needle}' is on file. Create the supplier first, so the "
        f"invoice is recorded against one account rather than a new duplicate."
    )


def create_external_invoice(
    db: Session,
    project_id: uuid.UUID,
    data: "ExternalInvoiceCreate",
    captured_by_id: uuid.UUID,
) -> dict:
    """
    Capture a supplier invoice for material bought outside the system.

    This is the path that needs no purchase order, no material request, no
    quotation and no requisition to exist first. `Invoice.purchase_order_id`
    has always been nullable, so the record shape already allowed it; what
    was missing was a way in, line items to put on it, and the search for
    the delivery notes it covers.

    Nothing fictitious is created on the way: no synthetic purchase order to
    satisfy a workflow, no approval that nobody gave, no supplier invented
    from a typed name. The invoice is an internal record of the real
    document, and the document itself stays attached to it.
    """
    from app.schemas.invoice import InvoiceCreate
    from app.services import invoice_item_service

    supplier_id = resolve_supplier(db, data.supplier_id, data.supplier_name)

    invoice = create_invoice(
        db, project_id,
        InvoiceCreate(
            invoice_number=data.invoice_number,
            supplier_id=supplier_id,
            site_id=data.site_id,
            purchase_order_id=data.purchase_order_id,
            invoice_date=_as_date(data.invoice_date),
            due_date=_as_date(data.due_date),
            subtotal_amount=data.subtotal_amount,
            vat_amount=data.vat_amount,
            total_amount=data.total_amount,
            vat_rate_used=data.vat_rate_used,
            notes=_external_note(data),
        ),
        captured_by_id,
    )

    reconciliation = None
    if data.items:
        # `create_invoice` has already committed by this point, so a line that
        # fails validation here would otherwise leave the header standing as a
        # committed liability with no lines — and the caller, having seen a 400,
        # believing nothing was saved. The corrected retry then collides with
        # the invoice number and the document can never be captured properly.
        #
        # Nothing can be rolled back, so the header is removed again instead.
        try:
            reconciliation = invoice_item_service.replace_items(
                db, invoice.id, [i.model_dump() for i in data.items], captured_by_id,
            )
        except Exception:
            invoice_number = invoice.invoice_number
            try:
                db.rollback()
                orphan = db.query(Invoice).filter(Invoice.id == invoice.id).first()
                if orphan is not None:
                    db.delete(orphan)
                    db.commit()
            except Exception:                       # noqa: BLE001 - reported, not hidden
                db.rollback()
                logger.exception(
                    "could not remove invoice %s after its line items failed; it now "
                    "exists with no lines", invoice_number,
                )
                raise ValidationError(
                    f"The line items could not be saved, and invoice {invoice_number} "
                    f"could not be removed again. It now exists with no lines — check "
                    f"it by hand before capturing this document a second time."
                )
            raise

    # Look for the delivery notes this invoice covers now, not on a screen
    # the user has to find afterwards. Only an unambiguous explicit
    # cross-reference is confirmed automatically; everything else is left as
    # a proposal for somebody to rule on.
    proposals: list = []
    if data.auto_match:
        from app.services import invoice_delivery_link_service as links
        proposals = links.propose_for_invoice(
            db, invoice.id, actor_id=captured_by_id, auto_confirm_explicit=True,
        )

    return {
        "invoice": invoice,
        "reconciliation": reconciliation,
        "proposed_links": proposals,
    }


def create_credit_note(
    db: Session,
    project_id: uuid.UUID,
    data: "CreditNoteCreate",
    captured_by_id: uuid.UUID,
) -> Invoice:
    """
    Record a supplier credit note.

    Stored as an invoice of kind CREDIT_NOTE with a negative total. That is a
    deliberate architectural choice and the reason is arithmetic: every
    consumer of what a supplier is owed already sums
    `invoices.total_amount` — dashboard_service, suppliers.py, po_service,
    procurement_analytics_service — so a negative row nets through all of
    them at once. A separate credit_notes table would have had to be
    subtracted in each of those places by hand, and the one that got missed
    would overstate what is owed indefinitely.

    The caller supplies a positive figure; it is stored negative here, and
    migration 0084's ck_invoice_kind_sign enforces the sign in the database
    as well, because this function is not the only thing that can write the
    row.
    """
    project = db.get(Project, project_id)
    if not project:
        raise NotFoundError(f"Project {project_id} not found.")

    number = data.credit_note_number.strip()
    existing = (
        db.query(Invoice)
        .filter(Invoice.supplier_id == data.supplier_id, Invoice.invoice_number == number)
        .first()
    )
    if existing:
        raise ConflictError(
            f"Document '{number}' already exists for this supplier, so no second "
            f"credit was recorded."
        )

    credited = None
    if data.credits_invoice_id is not None:
        credited = db.get(Invoice, data.credits_invoice_id)
        if credited is None:
            raise NotFoundError(f"Invoice {data.credits_invoice_id} not found.")
        if credited.project_id != project_id:
            raise ValidationError(
                "A credit note can only be applied to an invoice on the same project."
            )
        if credited.supplier_id != data.supplier_id:
            raise ValidationError(
                "A credit note can only be applied to an invoice from the same supplier."
            )

    now = datetime.now(timezone.utc)
    credit = Invoice(
        invoice_number=number,
        supplier_id=data.supplier_id,
        project_id=project_id,
        site_id=data.site_id,
        invoice_date=_as_date(data.credit_note_date),
        subtotal_amount=-abs(data.subtotal_amount) if data.subtotal_amount is not None else None,
        vat_amount=-abs(data.vat_amount) if data.vat_amount is not None else None,
        total_amount=-abs(data.total_amount),
        vat_rate_used=data.vat_rate_used,
        status=RecordStatus.DRAFT,
        document_kind="CREDIT_NOTE",
        credits_invoice_id=data.credits_invoice_id,
        captured_by=captured_by_id,
        captured_at=now,
        notes=data.reason,
    )
    # Migration 0088. Why the supplier issued it, and whether material went
    # back. The stock flag is recorded and acted on by nobody: a credit note
    # is a financial document, and reversing a stock movement because one was
    # uploaded would take material off a site that still has it.
    credit.credit_reason = getattr(data, "credit_reason", None)
    credit.involves_stock_return = bool(getattr(data, "involves_stock_return", False))
    reason_warnings = credit_note_service.validate_credit_reason(
        credit.credit_reason, credit.involves_stock_return
    )

    db.add(credit)
    db.flush()

    # A credit note that names an invoice is apportioned to it immediately, so
    # the over-credit check applies at capture rather than only when someone
    # later allocates by hand. Before migration 0088 there was no check at
    # all: a R15 000 credit against a R11 500 invoice was accepted and left it
    # net -R3 500, while the payment path refused the identical case. Finding
    # 13 of docs/FINANCIAL_INTEGRITY_AUDIT.md.
    #
    # Where the credit is larger than the invoice it names, as happens when a
    # supplier credits several invoices and prints the largest number on it,
    # as much as that invoice can take is applied and the remainder stays an
    # account credit rather than the capture being refused.
    allocation_note = None
    if credited is not None:
        face_value = abs(_to_decimal(credit.total_amount))
        invoice_total = _to_decimal(credited.total_amount)
        already = credit_note_service.credited_on_invoice(db, credited.id)
        room = invoice_total - already
        applied = min(face_value, room if room > 0 else Decimal("0"))
        if applied > 0:
            credit_note_service.allocate_credit(
                db,
                credit_note_id=credit.id,
                allocations=[{
                    "invoice_id": credited.id,
                    "amount": applied,
                    "note": "Applied at capture from the invoice named on the credit note.",
                }],
                actor_id=captured_by_id,
            )
        if applied < face_value:
            allocation_note = (
                f"{face_value - applied} of this credit exceeds what invoice "
                f"'{credited.invoice_number}' can absorb and is held as a credit "
                f"on the supplier's account. Apportion it to the other invoices "
                f"it covers."
            )
            reason_warnings.append(allocation_note)

    audit_service.write_event(
        db, AuditAction.CREATE, "supplier_credit_note", captured_by_id, credit.id,
        after_value={
            "credit_note_number": number,
            "total_amount": float(credit.total_amount),
            "credits_invoice_id": str(data.credits_invoice_id) if data.credits_invoice_id else None,
            "supplier_id": str(data.supplier_id),
            "credit_reason": credit.credit_reason,
            "involves_stock_return": credit.involves_stock_return,
            "allocation_note": allocation_note,
        },
        notes=(
            "Supplier credit recorded as a negative invoice so it nets against the "
            "supplier balance. No payment status was changed, and no stock moved."
        ),
    )
    db.commit()
    db.refresh(credit)

    if data.items:
        from app.services import invoice_item_service
        invoice_item_service.replace_items(
            db, credit.id, [i.model_dump() for i in data.items], captured_by_id,
        )
        db.refresh(credit)

    return credit



def _to_decimal(value) -> Decimal:
    """Decimal from whatever the ORM hands back. Never float arithmetic on money."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))

def _as_date(value):
    """Accept a date, a datetime, an ISO string, or nothing."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValidationError(f"'{value}' is not a date in YYYY-MM-DD form.") from exc


def _external_note(data) -> Optional[str]:
    """
    Record that this invoice came in without a purchase order, and why that
    is allowed, so a later reader does not treat the absence as a missing
    record somebody forgot to capture.
    """
    parts = []
    if getattr(data, "notes", None):
        parts.append(data.notes.strip())
    if getattr(data, "payment_terms", None):
        parts.append(f"Payment terms: {data.payment_terms.strip()}")
    if not getattr(data, "purchase_order_id", None):
        parts.append(
            "Captured as external procurement: bought outside the system, so there is "
            "no purchase order, quotation or material request behind it."
        )
    return "\n".join(parts) or None


def update_invoice(
    db: Session, invoice_id: uuid.UUID, data: InvoiceUpdate
) -> Invoice:
    invoice = _get_or_404(db, invoice_id)
    fields = data.model_fields_set

    if "status" in fields and data.status is not None:
        invoice.status = data.status
    if "due_date" in fields:
        invoice.due_date = data.due_date
    if "total_amount" in fields and data.total_amount is not None:
        invoice.total_amount = data.total_amount
    if "subtotal_amount" in fields:
        invoice.subtotal_amount = data.subtotal_amount
    if "vat_amount" in fields:
        invoice.vat_amount = data.vat_amount
    if "notes" in fields:
        invoice.notes = data.notes

    db.commit()
    db.refresh(invoice)
    return invoice
