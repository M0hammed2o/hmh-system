"""
AI Document Import — posting extracted documents as real business records.

Nothing in this module writes a business balance itself. Material requests,
purchase orders, deliveries, stock movements and supplier liabilities are all
created by the existing domain services, so every business rule, alert, audit
event and BOQ interaction those services implement applies unchanged:

    material request  -> mr_service.create_request
    purchase order    -> po_service.create_po
    goods receipt     -> delivery_service.create_delivery
    supplier invoice  -> invoice_service.create_invoice

Idempotency is two-phase. `_claim` inserts and commits a row in
ai_import_postings whose `idempotency_key` is UNIQUE *before* the domain
service runs, then `_complete` fills in the resulting entity id. A second
attempt — a retried job, a double-clicked button, a worker that restarted
mid-post — loses the race on the unique index and is refused. A claim left
without an entity id means the process died mid-post: it still blocks a
retry, and is reported for manual verification rather than silently redone.

That guard sits on top of the guards already in the domain layer:
`create_invoice` rejects a duplicate (supplier, invoice number), and
`receive_stock` refuses to write a second ledger entry for a delivery that
`create_delivery` has already posted.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.logging_config import get_logger
from app.models.ai_import import AIImportDocument, AIImportPosting
from app.models.enums import (
    AIImportDocumentStatus,
    AIImportDocumentType,
    AttachmentEntity,
    AttachmentType,
    AuditAction,
    DeliveryDestination,
    MRPriority,
    QuotationStatus,
)
from app.models.user import User
from app.schemas.ai_import import DocumentExtractionPayload
from app.services import ai_import_matching_service as matching
from app.services import ai_import_routing_service as routing
from app.services import audit_service

logger = get_logger(__name__)


class PostingRefused(ValidationError):
    """The document cannot be posted. Carries a reviewer-facing explanation."""


class AlreadyPosted(ConflictError):
    """A posting for this document and entity type already exists."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _idempotency_key(document_id: uuid.UUID, entity_type: str) -> str:
    """One posting of each entity type per document, forever."""
    return f"ai_import:{document_id}:{entity_type}"


# ── Two-phase claim ───────────────────────────────────────────────────────────

# Exceptions the domain services raise from their validation guards *before*
# they write anything. Only these make it safe to release a claim: any other
# failure may have happened after the service committed, in which case the
# claim must stand so a retry cannot create a second record.
_PRE_WRITE_ERRORS = (NotFoundError, ValidationError, ConflictError)

# A claim younger than this is treated as a post still in flight.
_IN_FLIGHT_MINUTES = 5


def _claim(
    db: Session,
    document: AIImportDocument,
    entity_type: str,
    actor_id: uuid.UUID,
    payload_snapshot: Optional[dict] = None,
) -> AIImportPosting:
    """
    Reserve the right to post, and commit the reservation before the domain
    service runs so the UNIQUE index holds across processes.

    The key is derived solely from (document, entity_type) and is never
    varied — a randomised or counter-based retry key would let two concurrent
    requests both insert, which is precisely what the unique index is for.
    A claim is only ever freed by `_release`, which deletes the row, so the
    key becomes available again without ever being duplicated.

    Raises AlreadyPosted when a claim already exists, whatever its state.
    """
    key = _idempotency_key(document.id, entity_type)

    existing = (
        db.query(AIImportPosting)
        .filter(AIImportPosting.idempotency_key == key)
        .first()
    )
    if existing:
        raise AlreadyPosted(_already_posted_message(existing, entity_type))

    posting = AIImportPosting(
        document_id=document.id,
        idempotency_key=key,
        entity_type=entity_type,
        entity_id=None,
        project_id=document.project_id,
        payload=payload_snapshot,
        posted_by=actor_id,
        posted_at=_now(),
    )
    db.add(posting)
    try:
        db.commit()
    except IntegrityError:
        # Lost the race to a concurrent request. The other one owns the post.
        db.rollback()
        raise AlreadyPosted(
            f"This document is already being posted as a "
            f"{entity_type.replace('_', ' ')}. Wait for that attempt to finish."
        )
    db.refresh(posting)
    return posting


def _already_posted_message(existing: AIImportPosting, entity_type: str) -> str:
    noun = entity_type.replace("_", " ")
    if existing.reversed_at is not None:
        return (
            f"This document was already posted as a {noun} and that posting was reversed. "
            f"It is not imported a second time — re-upload the document if it genuinely "
            f"needs to be captured again."
        )
    if existing.entity_id is None:
        # A claim taken moments ago is almost certainly a post still running in
        # another request or worker, not an abandoned one. Saying "did not
        # finish" there sends the operator hunting for a phantom problem.
        age = _now() - existing.posted_at if existing.posted_at else None
        if age is not None and age < timedelta(minutes=_IN_FLIGHT_MINUTES):
            return (
                f"This document is being posted as a {noun} right now. Wait for that "
                f"attempt to finish before trying again."
            )
        return (
            f"A previous attempt to post this document as a {noun} did not finish. "
            f"It is not retried automatically: check in the destination module whether "
            f"the record exists, then resolve the attempt from the incomplete postings "
            f"list."
        )
    return (
        f"This document has already been posted as a {noun}"
        + (f" ({existing.entity_label})." if existing.entity_label else ".")
    )


def _complete(
    db: Session,
    posting: AIImportPosting,
    entity_id: uuid.UUID,
    entity_label: str,
) -> AIImportPosting:
    posting.entity_id = entity_id
    posting.entity_label = entity_label[:255]
    db.commit()
    db.refresh(posting)
    return posting


def _written_row_count(db: Session, entity_type: str, project_id: Optional[uuid.UUID]) -> int:
    """
    How many records of this kind exist for the project right now.

    Sampled before a domain call and again if it fails, so the posting layer
    can see whether the service wrote something regardless of what it raised.
    """
    try:
        model = _load_entity_model(entity_type)
    except Exception:                               # noqa: BLE001 - unknown type
        return -1
    query = db.query(func.count()).select_from(model)
    if project_id is not None and hasattr(model, "project_id"):
        query = query.filter(model.project_id == project_id)
    try:
        return int(query.scalar() or 0)
    except Exception:                               # noqa: BLE001 - never block on this
        return -1


def _release(
    db: Session,
    posting_id: uuid.UUID,
    reason: str,
    *,
    entity_type: str,
    project_id: Optional[uuid.UUID],
    count_before: int,
) -> None:
    """
    Free a claim whose domain call failed without writing anything.

    Releasing a claim is the one operation that can let a document be posted
    twice, so it is not granted on the strength of the exception type alone.
    The exception type is a hint; the evidence is the row count.

    The rollback discards anything the failed call left uncommitted (which
    also expires the caller's ORM objects, so the claim is re-read by id).
    Anything that survives that rollback was committed — so if the count has
    gone up, the service wrote a record despite raising, and the claim stays
    put. That is the difference between a correctable mistake and a silent
    duplicate, and it does not depend on every domain service maintaining
    exception-type discipline forever.

    Deleting the row rather than flagging it means the original idempotency
    key is free again for a corrected retry, with the UNIQUE index intact.
    """
    db.rollback()

    count_after = _written_row_count(db, entity_type, project_id)
    if count_before >= 0 and count_after > count_before:
        logger.critical(
            "ai_import NOT releasing claim %s: %s rows for project %s went from %d to %d, "
            "so the domain service wrote a record before raising (%s). The claim stays so a "
            "retry cannot duplicate it; resolve it from the incomplete postings list.",
            posting_id, entity_type, project_id, count_before, count_after, reason,
        )
        return

    posting = db.get(AIImportPosting, posting_id)
    if posting is None:
        return
    logger.info(
        "ai_import released claim %s for document=%s: %s",
        posting.entity_type, posting.document_id, reason,
    )
    db.delete(posting)
    db.commit()


# ── Helpers shared by the posting paths ───────────────────────────────────────

def _require(value: Any, message: str) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise PostingRefused(message)
    return value


def _as_date(value: Any) -> Optional[date]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).date()
    except (ValueError, TypeError):
        return None


def _as_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _legacy_note(document: AIImportDocument, payload: DocumentExtractionPayload) -> str:
    """
    The provenance line written onto every imported record.

    A historical document must never look like it went through the digital
    workflow, so the note says plainly where it came from and, for a legacy
    import, who vouched for the paper trail.
    """
    parts = [
        f"Imported from scanned document '{document.file_name}' "
        f"via AI Document Import on {_now().date().isoformat()}."
    ]
    if document.is_legacy:
        parts.append(
            "LEGACY IMPORT: this record reflects paperwork created outside the system. "
            "It did not go through the digital approval workflow."
        )
        if document.authorised_by:
            parts.append(f"Legacy import authorised by user {document.authorised_by}.")
    issue_date = payload.value("issue_date")
    if issue_date:
        parts.append(f"Original document date: {issue_date}.")
    doc_number = payload.value("document_number")
    if doc_number:
        parts.append(f"Original document number: {doc_number}.")
    if payload.model:
        parts.append(f"Extracted by {payload.provider}/{payload.model} ({payload.extraction_mode} mode).")

    # The material text, because the matcher reads this field and the
    # cross-reference is routinely inside it.
    #
    # invoice_delivery_link_service proposes any pair scoring at least
    # PROPOSE_THRESHOLD, which is 0.15 -- so a same-day pair reaches that on
    # timing alone and *is* proposed without any reference. What a reference
    # changes is the strength and the outcome: it sets `explicit`, which is the
    # one thing that lets a link be **auto-confirmed** rather than left as a
    # weak suggestion for somebody to read. Without it the client's invoice and
    # its delivery note sat at 0.2 as a PROPOSED pair among others; with it they
    # are CONFIRMED at 0.90. On the delivery side the matcher looks in
    # `comments`; on the invoice side in `notes`. Both were getting provenance
    # text and nothing else, so the reference was extracted, stored on the
    # import document, and then not carried to the one place that would have
    # used it.
    #
    # The case this exists for is in the client's own batch: a tax invoice
    # whose delivery-note number appears *inside a line description* rather
    # than in any header field.
    #
    # It is the row **as printed**, not the cleaned description. The
    # description is deliberately cut at the first figure with cents, and on
    # that invoice the cut falls before the delivery-note number -- so the
    # cleaned version loses the one thing the matcher needs. Nothing is
    # invented: this is the text read off the document, on rows already
    # corroborated by their own arithmetic, written where a matcher can see it.
    rows = []
    for line in (payload.line_items or []):
        text = (getattr(line, "source_line", None) or line.description or "").strip()
        if text:
            rows.append(text)
    if rows:
        joined = "; ".join(rows)[:900]
        parts.append(f"Material as printed on the document: {joined}")

    return " ".join(parts)


def _attach_source(db: Session, document: AIImportDocument, entity: AttachmentEntity, entity_id: uuid.UUID) -> None:
    """
    Link the original scan to the record it produced.

    The file is already in private storage, so this registers an Attachment row
    pointing at the same stored path rather than re-uploading the bytes.
    """
    from app.models.attachment import Attachment

    attachment_type = (
        AttachmentType.DELIVERY_NOTE if entity == AttachmentEntity.DELIVERY
        else AttachmentType.INVOICE_COPY if entity == AttachmentEntity.INVOICE
        else AttachmentType.PDF if document.mime_type == "application/pdf"
        else AttachmentType.PHOTO
    )
    db.add(Attachment(
        entity_type=entity,
        entity_id=entity_id,
        file_name=document.file_name,
        stored_path=document.stored_path,
        file_url=document.stored_path,
        mime_type=document.mime_type,
        file_size_bytes=document.file_size_bytes,
        attachment_type=attachment_type,
        uploaded_by=document.uploaded_by,
        uploaded_at=_now(),
        is_active=True,
        caption=f"Source document for AI import {str(document.id)[:8]}",
    ))
    db.flush()


def _safe_site_id(
    db: Session, document: AIImportDocument, project_id: uuid.UUID,
) -> Optional[uuid.UUID]:
    """
    The document's site, but only if it belongs to the posting project.

    A site can be left stranded on a document whose project is changed
    afterwards. `invoice_service` and `po_service` do not check the pairing
    (only `delivery_service` does), so a stale site would otherwise be written
    onto another project's invoice or order.
    """
    if not document.site_id:
        return None

    from app.models.site import Site
    site = db.get(Site, document.site_id)
    if site is None or site.project_id != project_id:
        logger.warning(
            "ai_import dropping site=%s on document=%s: not in project %s",
            document.site_id, document.id, project_id,
        )
        return None
    return document.site_id


def _matched_item_ids(db: Session, payload: DocumentExtractionPayload) -> list[Optional[uuid.UUID]]:
    """Catalogue item id per extracted line, None where no single item matched."""
    results = matching.match_line_items(db, payload)
    return [
        uuid.UUID(r["item_id"]) if r.get("item_id") else None
        for r in results
    ]


# ── Phase 4: material request ─────────────────────────────────────────────────

def post_material_request(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Create a material request from a scanned request form.

    The request is created in DRAFT and is deliberately left there. Submitting
    and approving it stays a human action in the existing workflow: a scan of a
    paper request is evidence that someone asked for materials, not evidence
    that the request was approved.

    No stock is reserved, consumed or received here — a material request has
    never moved stock in this system and does not start to now.
    """
    from app.schemas.material_request import MaterialRequestCreate, MaterialRequestItemCreate
    from app.services import mr_service

    project_id = _require(
        document.project_id,
        "The project for this material request is not set. Assign a project first.",
    )
    if not payload.line_items:
        raise PostingRefused(
            "No requested items could be read from this document, so there is nothing to request."
        )

    item_ids = _matched_item_ids(db, payload)
    items: list[MaterialRequestItemCreate] = []
    for index, line in enumerate(payload.line_items):
        quantity = _as_float(line.quantity)
        if quantity is None or quantity <= 0:
            raise PostingRefused(
                f"Line {index + 1} ('{line.description or 'no description'}') has no usable quantity. "
                f"Correct it before posting."
            )
        items.append(MaterialRequestItemCreate(
            item_id=item_ids[index] if index < len(item_ids) else None,
            description=(line.description or "").strip() or "Imported line item",
            requested_quantity=quantity,
            unit=line.unit,
            remarks=f"Imported from {document.file_name}",
        ))

    data = MaterialRequestCreate(
        site_id=document.site_id,
        priority=MRPriority.NORMAL,
        delivery_destination=DeliveryDestination.SITE_STORE,
        needed_by_date=_as_date(payload.value("delivery_date")),
        notes=_legacy_note(document, payload),
        items=items,
    )

    snapshot = {
        "type": "material_request",
        "items": len(items),
        "project_id": str(project_id),
        # The number printed on the paper. The record gets a freshly
        # generated one, so without this the two can never be connected
        # and a later document quoting the paper number finds nothing.
        "source_document_number": payload.value("document_number"),
    }
    # Sampled before the call so a release can be refused if the service
    # wrote a record despite raising. See _release.
    _rows_before = _written_row_count(db, "material_request", project_id)
    posting = _claim(db, document, "material_request", actor.id, snapshot)
    try:
        mr = mr_service.create_request(db, project_id, data, actor.id)
    except _PRE_WRITE_ERRORS as exc:
        # Rejected by the service's own validation before it wrote anything,
        # so the claim is freed and a corrected retry is possible.
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        # The service may already have committed before failing. Leave the
        # claim standing: a retry must be refused, and the attempt is reported
        # by incomplete_postings() for a person to verify.
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.MATERIAL_REQUEST, mr.id)
    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_material_request", actor.id, mr.id,
        after_value={
            "request_number": mr.request_number,
            "source_document": str(document.id),
            "is_legacy": document.is_legacy,
        },
        notes="Created from an imported document. Left in DRAFT: approvals were not simulated.",
    )
    return _complete(db, posting, mr.id, mr.request_number)


# ── Phase 5: purchase order ───────────────────────────────────────────────────

def post_purchase_order(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Create a purchase order from a scanned order.

    Created in DRAFT. `po_service.approve_po` is never called from here: an
    order whose authorisation exists only on paper is not silently approved,
    and the missing-authorisation policy reason keeps it visible.
    """
    from app.schemas.purchase_order import POItemCreate, PurchaseOrderCreate
    from app.services import po_service

    project_id = _require(
        document.project_id, "The project for this purchase order is not set."
    )
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this purchase order is not set. Link or create the supplier first.",
    )
    if not payload.line_items:
        raise PostingRefused("No ordered items could be read from this document.")

    item_ids = _matched_item_ids(db, payload)
    items: list[POItemCreate] = []
    for index, line in enumerate(payload.line_items):
        quantity = _as_float(line.quantity)
        if quantity is None or quantity <= 0:
            raise PostingRefused(
                f"Line {index + 1} ('{line.description or 'no description'}') has no usable quantity."
            )
        items.append(POItemCreate(
            description=(line.description or "").strip() or "Imported line item",
            quantity_ordered=quantity,
            unit=line.unit,
            rate=_as_float(line.unit_price),
            item_id=item_ids[index] if index < len(item_ids) else None,
        ))

    mr_match = matching.best_match(db, document.id, "material_request")

    data = PurchaseOrderCreate(
        supplier_id=supplier_id,
        site_id=_safe_site_id(db, document, project_id),
        material_request_id=mr_match.target_id if mr_match else None,
        expected_delivery_date=_as_date(payload.value("delivery_date")),
        notes=_legacy_note(document, payload),
        items=items,
    )

    snapshot = {
        "type": "purchase_order",
        "items": len(items),
        "supplier_id": str(supplier_id),
        "source_document_number": payload.value("document_number"),
    }
    # Sampled before the call so a release can be refused if the service
    # wrote a record despite raising. See _release.
    _rows_before = _written_row_count(db, "purchase_order", project_id)
    posting = _claim(db, document, "purchase_order", actor.id, snapshot)
    try:
        po = po_service.create_po(db, project_id, data, actor.id)
    except _PRE_WRITE_ERRORS as exc:
        # Rejected by the service's own validation before it wrote anything,
        # so the claim is freed and a corrected retry is possible.
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        # The service may already have committed before failing. Leave the
        # claim standing: a retry must be refused, and the attempt is reported
        # by incomplete_postings() for a person to verify.
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.PURCHASE_ORDER, po.id)
    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_purchase_order", actor.id, po.id,
        after_value={
            "po_number": po.po_number,
            "source_document": str(document.id),
            "supplier_document_number": payload.value("document_number"),
            "is_legacy": document.is_legacy,
        },
        notes="Created from an imported document in DRAFT. Approval was not inferred from the scan.",
    )
    return _complete(db, posting, po.id, po.po_number)


# ── Phase 6: goods receipt ────────────────────────────────────────────────────

def post_goods_receipt(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
    destination: DeliveryDestination,
) -> AIImportPosting:
    """
    Record a delivery and move the stock.

    Only reachable for DELIVERY_NOTE and GOODS_RECEIVED_NOTE — the policy
    engine keeps invoices out, because an invoice is a demand for payment and
    not evidence that anything arrived.

    `delivery_service.create_delivery` is the whole receipt: it creates the
    Delivery and its items, increases `PurchaseOrderItem.quantity_received`,
    moves the purchase order to PARTIALLY_RECEIVED/RECEIVED, raises the partial
    delivery alert, links any open procurement reconciliation, and writes the
    `StockLedger` rows. `receive_stock` is not called afterwards: it guards on
    an existing ledger row for the delivery, so after `create_delivery` it is a
    no-op, and calling it would only imply a second posting that never happens.

    Stock lands in the receiving project's warehouse (`project_id` set,
    `site_id`/`lot_id` NULL) — the same routing the manual delivery screen
    produces. It is project stock, never a company-wide central pool, so
    material delivered for one project is not shown as available to another.

    Allocating received stock onward to a specific lot is a separate, existing
    step (issue/transfer from the project warehouse); `destination=LOT` is
    therefore refused here rather than given a shortcut the manual UI has not
    got. See docs/AI_DOCUMENT_IMPORT_COMPLETION.md.
    """
    from app.schemas.delivery import DeliveryCreate, DeliveryItemCreate
    from app.services import delivery_service

    if document.document_type not in (
        AIImportDocumentType.DELIVERY_NOTE, AIImportDocumentType.GOODS_RECEIVED_NOTE,
    ):
        raise PostingRefused(
            f"A {document.document_type.value.replace('_', ' ').lower()} is not evidence that goods "
            f"were received, so it cannot update stock. Upload the delivery note or goods received note."
        )

    project_id = _require(document.project_id, "The project for this delivery is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this delivery is not set. Link or create the supplier first.",
    )
    site_id = _require(
        document.site_id,
        "A receiving site is required to record a delivery. Select the site the goods arrived at.",
    )
    if destination == DeliveryDestination.LOT:
        raise PostingRefused(
            "Receiving an imported delivery straight into a lot is not supported. "
            "Post the delivery into the project warehouse, then issue the material to "
            "the lot through the warehouse screen so the existing allocation and "
            "BOQ overrun checks run."
        )
    if not payload.line_items:
        raise PostingRefused("No delivered items could be read from this document.")

    po_match = matching.best_match(db, document.id, "purchase_order")
    po_id = po_match.target_id if po_match else None

    # Map each read line onto a purchase order line where one exists, so the
    # existing service can update outstanding order quantities correctly.
    po_line_map: dict[int, uuid.UUID] = {}
    if po_id:
        comparison = matching.compare_against_purchase_order(db, payload, po_id)
        for index, line_result in enumerate(comparison.get("lines", [])):
            matched = line_result.get("matched_po_line")
            if matched:
                po_line_map[index] = uuid.UUID(matched)

    item_ids = _matched_item_ids(db, payload)
    items: list[DeliveryItemCreate] = []
    for index, line in enumerate(payload.line_items):
        quantity = _as_float(line.quantity)
        if quantity is None or quantity <= 0:
            raise PostingRefused(
                f"Line {index + 1} ('{line.description or 'no description'}') has no usable "
                f"received quantity. Stock is never moved on a guessed figure."
            )
        items.append(DeliveryItemCreate(
            description=(line.description or "").strip() or "Imported line item",
            quantity_received=quantity,
            quantity_expected=quantity,
            unit=line.unit,
            item_id=item_ids[index] if index < len(item_ids) else None,
            purchase_order_item_id=po_line_map.get(index),
        ))

    data = DeliveryCreate(
        supplier_id=supplier_id,
        site_id=site_id,
        purchase_order_id=po_id,
        supplier_delivery_note_number=(
            payload.value("delivery_reference") or payload.value("document_number")
        ),
        delivery_date=_delivery_datetime(payload),
        comments=_legacy_note(document, payload),
        receiver_name=payload.value("received_by"),
        items=items,
    )

    snapshot = {
        "type": "goods_receipt",
        "destination": destination.value,
        "items": len(items),
        "purchase_order_id": str(po_id) if po_id else None,
        "source_document_number": payload.value("document_number"),
    }
    # Sampled before the call so a release can be refused if the service
    # wrote a record despite raising. See _release.
    _rows_before = _written_row_count(db, "goods_receipt", project_id)
    posting = _claim(db, document, "goods_receipt", actor.id, snapshot)

    try:
        # The whole receipt: delivery, items, PO quantities, stock ledger, alerts.
        delivery = delivery_service.create_delivery(db, project_id, data, actor.id)
    except _PRE_WRITE_ERRORS as exc:
        # Rejected by the service's own validation before it wrote anything,
        # so the claim is freed and a corrected retry is possible.
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        # The service may already have committed before failing. Leave the
        # claim standing: a retry must be refused, and the attempt is reported
        # by incomplete_postings() for a person to verify.
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.DELIVERY, delivery.id)

    # ── Look for the invoice that bills this delivery ────────────────────────
    # The reverse direction, and a first-class one rather than a fallback: a
    # delivery note photographed on site routinely arrives weeks before the
    # supplier's invoice, and when the invoice does arrive the matcher runs
    # from that side too. Doing it here means the scan itself searches, and
    # the user is not asked to open a reconciliation screen and start a
    # match by hand.
    auto_links = []
    try:
        from app.services import invoice_delivery_link_service as links
        auto_links = links.propose_for_delivery(
            db, delivery.id, actor_id=actor.id, auto_confirm_explicit=True,
        )
    except Exception:                               # noqa: BLE001 - matching is additive
        logger.exception(
            "ai_import delivery-to-invoice matching failed for document=%s; the "
            "delivery stands unmatched.", document.id,
        )

    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_goods_receipt", actor.id, delivery.id,
        after_value={
            "delivery_number": delivery.delivery_number,
            "destination": destination.value,
            "source_document": str(document.id),
            "is_legacy": document.is_legacy,
            "lines": len(items),
            "invoice_links_proposed": len(auto_links),
            "invoice_links_confirmed": sum(
                1 for link in auto_links if link.status == "CONFIRMED"
            ),
        },
        notes="Stock updated from an imported delivery document via the standard delivery service.",
    )
    db.commit()
    return _complete(db, posting, delivery.id, delivery.delivery_number or str(delivery.id)[:8])


def _delivery_datetime(payload: DocumentExtractionPayload) -> Optional[datetime]:
    raw = payload.value("delivery_date") or payload.value("issue_date")
    parsed = _as_date(raw)
    if parsed is None:
        return None
    return datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)


# ── Phase 7: supplier invoice ─────────────────────────────────────────────────

def post_supplier_invoice(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Record the supplier liability.

    Uses invoice_service.create_invoice, which owns the (supplier, invoice
    number) uniqueness rule and the supplier-balance relationship. No parallel
    ledger is written here.

    The invoice is created in the service's own DRAFT state. Payment status is
    never set from a document: it is derived from Payment rows by
    payment_service._recalculate_invoice_status, and an invoice stamped "PAID"
    by a supplier is a claim, not a settlement record.
    """
    from app.schemas.invoice import InvoiceCreate
    from app.services import invoice_service, provisional_charge_service

    project_id = _require(document.project_id, "The project for this invoice is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this invoice is not set. Link or create the supplier first.",
    )
    invoice_number = _require(
        payload.value("document_number"),
        "The invoice number could not be read. It is required to record the liability "
        "and to prevent the same invoice being captured twice.",
    )
    total = _as_float(payload.value("total_amount"))
    if total is None:
        raise PostingRefused("The invoice total could not be read, so no liability can be recorded.")
    if total <= 0:
        raise PostingRefused(
            f"The invoice total reads as {total}. A liability is never recorded from a "
            f"zero or negative figure — check the extracted value."
        )

    po_match = matching.best_match(db, document.id, "purchase_order")

    data = InvoiceCreate(
        invoice_number=str(invoice_number).strip(),
        supplier_id=supplier_id,
        site_id=_safe_site_id(db, document, project_id),
        purchase_order_id=po_match.target_id if po_match else None,
        invoice_date=_as_date(payload.value("issue_date")),
        due_date=_as_date(payload.value("due_date")),
        subtotal_amount=_as_float(payload.value("subtotal_amount")),
        vat_amount=_as_float(payload.value("vat_amount")),
        total_amount=total,
        vat_rate_used=_as_float(payload.value("vat_rate")),
        notes=_legacy_note(document, payload),
    )

    snapshot = {
        "type": "invoice",
        "invoice_number": data.invoice_number,
        "total_amount": total,
        "supplier_id": str(supplier_id),
    }
    # Sampled before the call so a release can be refused if the service
    # wrote a record despite raising. See _release.
    _rows_before = _written_row_count(db, "invoice", project_id)
    posting = _claim(db, document, "invoice", actor.id, snapshot)
    try:
        invoice = invoice_service.create_invoice(db, project_id, data, actor.id)
    except ConflictError as exc:
        # The domain layer's own duplicate guard fired, before it wrote
        # anything. This is the backstop behind the duplicate-invoice policy
        # rule, not a redundant check.
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise PostingRefused(
            f"Invoice {data.invoice_number} already exists for this supplier, so no second "
            f"liability was created."
        ) from exc
    except _PRE_WRITE_ERRORS as exc:
        # Rejected by the service's own validation before it wrote anything,
        # so the claim is freed and a corrected retry is possible.
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        # The service may already have committed before failing. Leave the
        # claim standing: a retry must be refused, and the attempt is reported
        # by incomplete_postings() for a person to verify.
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.INVOICE, invoice.id)

    # ── The lines the supplier billed ────────────────────────────────────────
    # Migration 0084 gave invoices line items, so the extracted lines now
    # have somewhere to go instead of being discarded with the payload. They
    # are stored as AI_EXTRACTED with their own per-line confidence, never
    # as though a person had typed them, and the invoice header total is not
    # touched: if the lines disagree with it, that is reported and left for
    # somebody to settle against the paper.
    line_report = None
    try:
        from app.services import invoice_item_service
        line_report = invoice_item_service.capture_from_extraction(
            db, invoice.id, payload, actor.id, source_document_id=document.id,
        )
    except Exception:                               # noqa: BLE001 - never lose the liability
        # The liability is the point of this posting and it is already
        # recorded. A failure to capture line detail must not undo it.
        logger.exception(
            "ai_import could not capture invoice line items for document=%s; the "
            "invoice stands without them.", document.id,
        )

    # ── Look for the delivery notes this invoice covers ──────────────────────
    # Done here rather than on a screen the user has to find: an invoice
    # arriving is new evidence about every delivery note already captured,
    # and nothing else would go back and look. Only an unambiguous explicit
    # cross-reference is confirmed automatically; anything less is left as a
    # proposal with its reasoning attached.
    auto_links = []
    try:
        from app.services import invoice_delivery_link_service as links
        auto_links = links.propose_for_invoice(
            db, invoice.id, actor_id=actor.id, auto_confirm_explicit=True,
        )
    except Exception:                               # noqa: BLE001 - matching is additive
        logger.exception(
            "ai_import invoice-to-delivery matching failed for document=%s; the "
            "invoice stands unmatched.", document.id,
        )

    # ── Close the pro-forma this invoice supersedes ──────────────────────────
    # The supplier asked for the money in advance, and is now invoicing for
    # the same purchase. Leaving the pending charge open would show the
    # business the same spend in two places — once as pending, once as owed —
    # which is the double count the provisional_charges table exists to stop.
    # Matched on the purchase order; see provisional_charge_service for why
    # neither the amount nor the supplier alone is a safe key.
    settled_charge = provisional_charge_service.find_pending_for_invoice(db, invoice)
    if settled_charge is not None:
        provisional_charge_service.settle_against_invoice(
            db, settled_charge, invoice, actor.id,
        )

    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_invoice", actor.id, invoice.id,
        after_value={
            "invoice_number": invoice.invoice_number,
            "total_amount": float(invoice.total_amount),
            "purchase_order_id": str(data.purchase_order_id) if data.purchase_order_id else None,
            "source_document": str(document.id),
            "is_legacy": document.is_legacy,
            "settled_provisional_charge": str(settled_charge.id) if settled_charge else None,
            "line_items_captured": (line_report or {}).get("line_count", 0),
            "line_header_state": (line_report or {}).get("state"),
            "delivery_links_proposed": len(auto_links),
            "delivery_links_confirmed": sum(
                1 for link in auto_links if link.status == "CONFIRMED"
            ),
        },
        notes="Supplier liability recorded from an imported invoice. Payment status remains "
              "derived from recorded payments.",
    )
    return _complete(db, posting, invoice.id, invoice.invoice_number)


def post_quotation(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    File a supplier's price offer in Procurement.

    A quotation commits nobody and creates no liability, so this records the
    offer and nothing else: no stock, no payable, no committed spend. Its
    value is that the price becomes searchable and linked to the supplier and
    project, so the purchase order raised from it can be compared against
    what was actually quoted.

    Duplicate quote numbers are refused by quotation_service, which owns the
    uniqueness rule.
    """
    from app.schemas.quotation import QuotationCreate
    from app.services import quotation_service

    project_id = _require(document.project_id, "The project for this quotation is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this quotation is not set. Link or create the supplier first.",
    )
    quote_number = _require(
        payload.value("document_number"),
        "The quotation number could not be read. It is required so the same quote is "
        "not recorded twice and so a purchase order can cite it.",
    )

    gross = _as_float(payload.value("total_amount"))
    if gross is None:
        raise PostingRefused(
            "The quotation total could not be read, so there is no price to record."
        )

    data = QuotationCreate(
        quote_number=str(quote_number).strip(),
        supplier_id=supplier_id,
        project_id=project_id,
        # RECEIVED, not DRAFT: the supplier has sent it. Nobody has accepted
        # it, which is what APPROVED would mean.
        status=QuotationStatus.RECEIVED,
        quote_date=_as_date(payload.value("issue_date")),
        expiry_date=_as_date(payload.value("due_date")),
        net_amount=_as_float(payload.value("subtotal_amount")) or 0.0,
        vat_amount=_as_float(payload.value("vat_amount")) or 0.0,
        gross_amount=gross,
        vat_rate_used=_as_float(payload.value("vat_rate")) or 15.0,
        notes=_legacy_note(document, payload),
    )

    snapshot = {
        "type": "quotation",
        "quote_number": data.quote_number,
        "gross_amount": gross,
        "supplier_id": str(supplier_id),
    }
    _rows_before = _written_row_count(db, "quotation", project_id)
    posting = _claim(db, document, "quotation", actor.id, snapshot)
    try:
        quotation = quotation_service.create_quotation(db, data, actor.id)
    except ConflictError as exc:
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise PostingRefused(
            f"Quotation {data.quote_number} is already recorded, so a second copy "
            f"was not created."
        ) from exc
    except _PRE_WRITE_ERRORS as exc:
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.SUPPLIER, supplier_id)
    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_quotation", actor.id, quotation.id,
        after_value={
            "quote_number": quotation.quote_number,
            "gross_amount": float(quotation.gross_amount),
            "source_document": str(document.id),
        },
        notes="Supplier price offer recorded from an imported quotation. No liability "
              "and no committed spend: a quotation commits nobody.",
    )
    return _complete(db, posting, quotation.id, quotation.quote_number)


def post_provisional_charge(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Record a pro-forma as a pending supplier charge, outside Accounts Payable.

    A pro-forma asks for payment before supply. The money is not owed yet, so
    writing it to Accounts Payable would overstate what is owed today and
    double it tomorrow when the supplier issues the tax invoice for the same
    goods. It is held in provisional_charges instead, linked to its order, and
    closed automatically when that invoice is recorded.

    A PAID stamp on the document is carried across as evidence requiring
    verification. It settles nothing.
    """
    from app.services import provisional_charge_service

    project_id = _require(document.project_id, "The project for this pro-forma is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this pro-forma is not set. Link or create the supplier first.",
    )
    reference = _require(
        payload.value("document_number"),
        "The pro-forma number could not be read. It is required so the same request "
        "for payment is not recorded twice.",
    )

    total = _as_float(payload.value("total_amount"))
    if total is None:
        raise PostingRefused(
            "The pro-forma total could not be read, so there is no amount to record."
        )
    if total <= 0:
        raise PostingRefused(
            f"The pro-forma total reads as {total}. Check the extracted value — a "
            f"charge is not recorded from a zero or negative figure."
        )

    po_match = matching.best_match(db, document.id, "purchase_order")

    snapshot = {
        "type": "provisional_charge",
        "reference": str(reference).strip(),
        "total_amount": total,
        "supplier_id": str(supplier_id),
    }
    _rows_before = _written_row_count(db, "provisional_charge", project_id)
    posting = _claim(db, document, "provisional_charge", actor.id, snapshot)
    try:
        charge = provisional_charge_service.create_charge(
            db,
            project_id=project_id,
            supplier_id=supplier_id,
            reference=str(reference).strip(),
            total_amount=total,
            actor_id=actor.id,
            subtotal_amount=_as_float(payload.value("subtotal_amount")),
            vat_amount=_as_float(payload.value("vat_amount")),
            issue_date=_as_date(payload.value("issue_date")),
            due_date=_as_date(payload.value("due_date")),
            purchase_order_id=po_match.target_id if po_match else None,
            payment_evidence_detected=document.payment_evidence_detected,
            payment_evidence_note=document.payment_evidence_note,
            notes=_legacy_note(document, payload),
        )
        db.commit()
    except ConflictError as exc:
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise PostingRefused(str(exc)) from exc
    except _PRE_WRITE_ERRORS as exc:
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_rows_before,
        )
        raise
    except Exception:
        logger.exception(
            "ai_import posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    _attach_source(db, document, AttachmentEntity.SUPPLIER, supplier_id)
    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_provisional_charge", actor.id, charge.id,
        after_value={
            "reference": charge.reference,
            "total_amount": float(charge.total_amount),
            "purchase_order_id": str(charge.purchase_order_id) if charge.purchase_order_id else None,
            "source_document": str(document.id),
        },
        notes="Pro-forma recorded as a pending supplier charge. Accounts Payable is "
              "unchanged: the liability is created when the tax invoice arrives.",
    )
    return _complete(db, posting, charge.id, charge.reference)


# ── Phase 8: receipt (cash purchase) ──────────────────────────────────────────

def post_receipt(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Record a cash purchase: the liability and its settlement together.

    A receipt is the only document in this pipeline that evidences both. A
    till slip says material was bought AND that it was paid for at the
    counter, so posting it as an invoice alone would leave an unpaid payable
    for money that has already left the account -- and somebody would pay it
    again.

    The payment written here is a real payment record, captured from a real
    receipt, which is a different thing from the PAID stamp a supplier puts
    on an invoice. That stamp is a claim and stays evidence only. This is a
    till slip: the money moved at the moment the document was issued, and
    the document is the record of it. `payment_reference` carries the
    receipt number so the two can never be mistaken for one another, and the
    audit note says which of the two this was.

    Invoice status is still not set by hand. It is recalculated from the
    payment rows by payment_service._recalculate_invoice_status, exactly as
    it is for every other payment.
    """
    from decimal import Decimal

    from app.models.enums import PaymentType
    from app.schemas.invoice import InvoiceCreate
    from app.schemas.payment import PaymentCreate
    from app.services import invoice_service, payment_service
    from app.services import receipt_evidence_service as evidence

    project_id = _require(document.project_id, "The project for this receipt is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this receipt is not set. Link or create the supplier first.",
    )
    total = _as_float(payload.value("total_amount"))
    if total is None or total <= 0:
        raise PostingRefused(
            "The receipt total could not be read, so neither the purchase nor the "
            "payment can be recorded."
        )

    # ── Safeguard 1: does this document actually evidence a payment? ─────────
    #
    # Being classified as a receipt is a guess about the layout, not an
    # observation that money moved. A document that merely *asks* for payment —
    # a pro-forma, a quotation — or that carries nothing but a PAID stamp stays
    # pending review. The failure this prevents is silent: nobody notices a
    # supplier wrongly marked settled until they chase the debt.
    # `.value`, not `str()`: document_type is an enum, and str() on it yields
    # "AIImportDocumentType.RECEIPT" rather than "RECEIPT", which would quietly
    # suppress the receipt confidence signal rather than failing visibly.
    _doc_type = getattr(document, "document_type", None)
    assessment = evidence.assess_payment_evidence(
        payload, document_type=getattr(_doc_type, "value", _doc_type) or ""
    )
    if not assessment.establishes_payment:
        raise PostingRefused(
            "This document does not establish that a payment was made, so no payment "
            f"was recorded: {assessment.reason}. Capture the purchase from a supplier "
            "invoice, or attach a bank record or supplier receipt as payment evidence."
        )

    # A till slip often has no number of its own. A deterministic fallback is
    # used rather than a random one, so a second upload of the same receipt
    # collides with the first and is refused as a duplicate instead of
    # creating a second purchase.
    number = payload.value("document_number")
    reference = (
        str(number).strip() if number
        else f"RECEIPT-{document.checksum_sha256[:12].upper()}"
    )
    issue_date = _as_date(payload.value("issue_date"))
    total_dec = Decimal(str(total))

    # ── Safeguard 2: is this payment already recorded? ───────────────────────
    existing_payment, payment_basis = evidence.find_existing_payment(
        db,
        supplier_id=supplier_id,
        amount=total_dec,
        reference=reference,
        payment_date=issue_date,
    )
    if existing_payment is not None:
        raise PostingRefused(
            f"This payment appears to be recorded already — {payment_basis}. Capturing "
            f"it again would pay the supplier twice in the records. Open payment "
            f"{getattr(existing_payment, 'payment_reference', existing_payment.id)} to "
            f"confirm, or reject this document."
        )

    # ── Safeguard 3: is the purchase already invoiced? ───────────────────────
    #
    # A counter sale is often also invoiced at month end. Creating a second
    # liability for it is the double-count this catches: the receipt settles the
    # invoice already on file instead of creating a new one.
    existing_invoice, invoice_basis = evidence.find_matching_invoice(
        db,
        project_id=project_id,
        supplier_id=supplier_id,
        reference=reference,
        total=total_dec,
        issue_date=issue_date,
    )
    if existing_invoice is not None:
        return _settle_existing_invoice(
            db, document, payload, actor,
            invoice=existing_invoice,
            reference=reference,
            total=total_dec,
            issue_date=issue_date,
            assessment=assessment,
            basis=invoice_basis,
        )

    data = InvoiceCreate(
        invoice_number=reference,
        supplier_id=supplier_id,
        site_id=_safe_site_id(db, document, project_id),
        purchase_order_id=None,
        invoice_date=_as_date(payload.value("issue_date")),
        due_date=_as_date(payload.value("issue_date")),
        subtotal_amount=_as_float(payload.value("subtotal_amount")),
        vat_amount=_as_float(payload.value("vat_amount")),
        total_amount=total,
        vat_rate_used=_as_float(payload.value("vat_rate")),
        notes=(
            "Cash purchase captured from a receipt. The receipt is evidence of the "
            "purchase and of its payment, and both were recorded.\n"
            + (_legacy_note(document, payload) or "")
        ).strip(),
    )

    snapshot = {
        "type": "receipt", "reference": reference,
        "total_amount": total, "supplier_id": str(supplier_id),
    }
    _rows_before = _written_row_count(db, "invoice", project_id)
    posting = _claim(db, document, "invoice", actor.id, snapshot)
    try:
        # commit=False: the purchase and its settlement are one transaction.
        # See Safeguard 4 below for why that matters more here than anywhere
        # else in this module.
        invoice = invoice_service.create_invoice(
            db, project_id, data, actor.id, commit=False
        )
    except ConflictError as exc:
        _release(
            db, posting.id, str(exc), entity_type=posting.entity_type,
            project_id=project_id, count_before=_rows_before,
        )
        raise PostingRefused(
            f"A document numbered {reference} is already recorded for this supplier, so "
            f"this receipt was not captured a second time."
        ) from exc
    except _PRE_WRITE_ERRORS as exc:
        _release(
            db, posting.id, str(exc), entity_type=posting.entity_type,
            project_id=project_id, count_before=_rows_before,
        )
        raise
    except Exception:
        logger.exception(
            "ai_import receipt posting failed after the claim was taken; claim left "
            "in place for document=%s", document.id,
        )
        raise

    # ── Safeguard 4: the purchase and its settlement are one unit ───────────
    #
    # This is now one database transaction, which is what it should always
    # have been. It could not be before: both `create_invoice` and
    # `create_payment` ended with db.commit(), so by the time a payment
    # failure was visible the invoice was already durable, and a savepoint
    # around the pair rolled back nothing while making the error message a
    # lie. Both now take `commit=False`, and this function commits once.
    #
    # It matters more for a receipt than for any other document here. The
    # money has already left the till, so a purchase recorded without its
    # payment is an unpaid payable for a settled purchase, and the next person
    # to see it pays it a second time.
    #
    # The compensation path below is kept as a fallback rather than deleted.
    # One transaction handles the two failures that matter -- an exception,
    # and the process dying, which the database rolls back when the connection
    # drops -- but `create_invoice` calls into alerting and supplier
    # resolution, and if anything down there ever commits, the invoice becomes
    # durable again and wants undoing. The fallback checks whether the row
    # actually survived rather than assuming either way.
    #
    # `_attach_source` stays after the payment, so the compensating delete has
    # only the invoice row to undo if it is ever needed.
    try:
        payment = payment_service.create_payment(
            db, project_id,
            PaymentCreate(
                payment_type=PaymentType.SUPPLIER,
                amount_paid=total,
                invoice_id=invoice.id,
                supplier_id=supplier_id,
                payment_reference=f"{reference}-RCPT",
                payment_date=issue_date,
                payment_method=assessment.method or "CASH",
                notes=(
                    "Paid at the till. Captured from the receipt itself, which is "
                    "the record of the money moving -- not from a PAID stamp on an "
                    "invoice, which is only a supplier's claim.\n"
                    f"Evidence: {assessment.reason}"
                ),
            ),
            actor.id,
            commit=False,
        )
    except Exception as exc:                        # noqa: BLE001 - rolled back, then reported
        _undo_receipt_invoice(db, invoice, posting, project_id, _rows_before, exc)

    _attach_source(db, document, AttachmentEntity.INVOICE, invoice.id)

    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_receipt", actor.id, invoice.id,
        after_value={
            "reference": reference,
            "total_amount": float(invoice.total_amount),
            "payment_id": str(payment.id),
            "source_document": str(document.id),
            "is_legacy": document.is_legacy,
        },
        notes=(
            "Cash purchase recorded from a receipt, with its payment. The payment is "
            "evidence from the receipt, which is distinct from an unverified PAID stamp."
        ),
    )
    return _complete(db, posting, invoice.id, reference)


def _undo_receipt_invoice(
    db: Session,
    invoice,
    posting: AIImportPosting,
    project_id: uuid.UUID,
    rows_before: int,
    exc: Exception,
) -> None:
    """
    Undo the invoice a receipt created, after its payment failed. Always raises.

    Rollback first, then check. Since the receipt path became one transaction
    -- `create_invoice` and `create_payment` both take `commit=False` and
    `_complete` commits once -- the rollback is normally the whole of the
    undo: the invoice was never durable, the query below finds nothing, and
    there is nothing to delete.

    The delete stays because it costs one query and covers the case the
    transaction cannot. `create_invoice` calls into supplier resolution and
    alerting, and if anything down there ever commits, the invoice becomes
    durable again and wants removing. Checking whether the row actually
    survived is cheaper than reasoning about whether it could have.

    If the compensating delete itself fails, that is said plainly with the
    invoice number in it. A half-written financial state that nobody is told
    about is worse than one that is reported, and the number is what somebody
    needs to find it.
    """
    invoice_number = getattr(invoice, "invoice_number", "?")
    invoice_id = getattr(invoice, "id", None)
    logger.exception(
        "ai_import receipt payment failed for invoice=%s; undoing the purchase so no "
        "unpaid liability is left for money that has already gone",
        invoice_id,
    )

    undone = False
    try:
        db.rollback()                 # discard anything the failed call left pending
        fresh = db.query(Invoice).filter(Invoice.id == invoice_id).first()
        if fresh is not None:
            db.delete(fresh)
            db.commit()
        undone = True
    except Exception:                 # noqa: BLE001 - reported below, never swallowed
        db.rollback()
        logger.exception(
            "ai_import could not undo invoice=%s after a failed receipt payment",
            invoice_id,
        )

    if undone:
        try:
            _release(
                db, posting.id, str(exc),
                entity_type=posting.entity_type,
                project_id=project_id,
                count_before=rows_before,
            )
        except Exception:             # noqa: BLE001 - the claim is secondary to the money
            logger.exception("ai_import could not release the claim for posting=%s", posting.id)
        raise PostingRefused(
            "The payment could not be recorded, so the purchase was removed again — a "
            "receipt means the money has already gone, and leaving the purchase without "
            "its payment would show it as still owing. Nothing was kept; retry the "
            f"import once the cause is fixed. Reason: {exc}"
        ) from exc

    raise PostingRefused(
        f"The payment could not be recorded AND the purchase created for it could not "
        f"be removed again. Invoice {invoice_number} now exists with no payment against "
        f"it, for money that has already left the account. Check it by hand before "
        f"anyone pays it a second time. Reason: {exc}"
    ) from exc


def _settle_existing_invoice(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
    *,
    invoice,
    reference: str,
    total,
    issue_date,
    assessment,
    basis: str,
) -> AIImportPosting:
    """
    Record the payment against an invoice already on file, creating no liability.

    A counter sale is frequently also invoiced at month end. When the receipt
    matches an invoice we already hold, the only thing missing is the payment —
    creating a second invoice for the same purchase is the double-count the
    brief is explicit about.

    Three cases, all of which occur:

    * the receipt settles the whole outstanding balance — an ordinary payment;
    * it settles **part** of it — recorded as a partial payment, which leaves
      the invoice legitimately unpaid for the remainder;
    * it exceeds the outstanding balance — the surplus is a **refund or an
      overpayment**, never silently absorbed. It is refused with the figures,
      because quietly recording it would make the supplier's balance negative
      with no record of why.
    """
    from decimal import Decimal

    from app.models.enums import PaymentType
    from app.schemas.payment import PaymentCreate
    from app.services import payment_service
    from app.services import receipt_evidence_service as evidence

    project_id = invoice.project_id
    outstanding = evidence.outstanding_on_invoice(db, invoice)

    if outstanding <= Decimal("0"):
        raise PostingRefused(
            f"Invoice {invoice.invoice_number} is already settled in full, so this "
            f"receipt would pay it twice. It was matched because {basis}. If this is "
            f"a separate purchase, correct the receipt's document number and retry."
        )

    if total > outstanding + evidence.AMOUNT_TOLERANCE:
        raise PostingRefused(
            f"This receipt is for {total} but only {outstanding} is outstanding on "
            f"invoice {invoice.invoice_number} (matched because {basis}). Recording it "
            f"would overpay the invoice and leave the supplier's balance negative with "
            f"no record of why. If the difference is a refund or a credit, capture the "
            f"supplier's credit note; if it is a separate purchase, correct the "
            f"receipt's document number."
        )

    partial = total < outstanding - evidence.AMOUNT_TOLERANCE

    snapshot = {
        "type": "receipt_settlement",
        "reference": reference,
        "total_amount": float(total),
        "invoice_id": str(invoice.id),
        "partial": partial,
    }
    _settle_rows_before = _written_row_count(db, "payment", project_id)
    posting = _claim(db, document, "payment", actor.id, snapshot)

    partial_note = (
        f"Partial payment: {total} of {outstanding} outstanding." if partial else ""
    )
    try:
        payment = payment_service.create_payment(
            db, project_id,
            PaymentCreate(
                payment_type=PaymentType.SUPPLIER,
                amount_paid=float(total),
                invoice_id=invoice.id,
                supplier_id=invoice.supplier_id,
                payment_reference=f"{reference}-RCPT",
                payment_date=issue_date,
                payment_method=assessment.method or "CASH",
                notes="\n".join(
                    part for part in (
                        f"Settlement captured from a receipt against an invoice "
                        f"already on file ({basis}). No second liability was created.",
                        partial_note,
                        f"Evidence: {assessment.reason}",
                    ) if part
                ),
            ),
            actor.id,
        )
    except Exception as exc:                        # noqa: BLE001
        _release(
            db, posting.id, str(exc),
            entity_type=posting.entity_type,
            project_id=project_id,
            count_before=_settle_rows_before,
        )
        raise PostingRefused(
            f"The payment against invoice {invoice.invoice_number} could not be "
            f"recorded: {exc}"
        ) from exc

    _attach_source(db, document, AttachmentEntity.INVOICE, invoice.id)

    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_receipt_settlement", actor.id, invoice.id,
        after_value={
            "reference": reference,
            "amount_paid": float(total),
            "outstanding_before": float(outstanding),
            "partial": partial,
            "payment_id": str(payment.id),
            "source_document": str(document.id),
            "match_basis": basis,
        },
        notes=(
            "A receipt was matched to an invoice already on file and recorded as a "
            "payment against it. No duplicate liability was created."
        ),
    )
    return _complete(db, posting, payment.id, reference)


# ── Phase 9: supplier credit note ─────────────────────────────────────────────

def post_credit_note(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
) -> AIImportPosting:
    """
    Record a supplier credit: material returned, or an invoice overcharged.

    Stored through invoice_service.create_credit_note as an invoice of kind
    CREDIT_NOTE with a negative total, which is what makes it net against
    the supplier balance in every place that balance is already computed.
    See that function for why a separate credit_notes table would have been
    worse.

    The credited invoice is taken only from an accepted match -- never
    guessed from the amount. Two invoices from one supplier for the same
    figure are ordinary, and crediting the wrong one misstates what is owed
    on both.
    """
    from app.schemas.invoice_item import CreditNoteCreate
    from app.services import invoice_service

    project_id = _require(document.project_id, "The project for this credit note is not set.")
    supplier_id = _require(
        document.supplier_id,
        "The supplier for this credit note is not set. Link or create the supplier first.",
    )
    number = _require(
        payload.value("document_number"),
        "The credit note number could not be read. It is required to prevent the same "
        "credit being recorded twice.",
    )
    total = _as_float(payload.value("total_amount"))
    if total is None or total == 0:
        raise PostingRefused(
            "The credit note total could not be read, so no credit can be recorded."
        )

    invoice_match = matching.best_match(db, document.id, "invoice")
    data = CreditNoteCreate(
        supplier_id=supplier_id,
        credit_note_number=str(number).strip(),
        credits_invoice_id=invoice_match.target_id if invoice_match else None,
        credit_note_date=(
            payload.value("issue_date") if payload.value("issue_date") else None
        ),
        site_id=_safe_site_id(db, document, project_id),
        subtotal_amount=abs(_as_float(payload.value("subtotal_amount")) or 0) or None,
        vat_amount=abs(_as_float(payload.value("vat_amount")) or 0) or None,
        total_amount=abs(total),
        vat_rate_used=_as_float(payload.value("vat_rate")),
        reason=_legacy_note(document, payload) or "Supplier credit note.",
    )

    snapshot = {
        "type": "credit_note", "number": data.credit_note_number,
        "total_amount": -abs(total), "supplier_id": str(supplier_id),
    }
    _rows_before = _written_row_count(db, "invoice", project_id)
    posting = _claim(db, document, "credit_note", actor.id, snapshot)
    try:
        credit = invoice_service.create_credit_note(db, project_id, data, actor.id)
    except ConflictError as exc:
        _release(
            db, posting.id, str(exc), entity_type=posting.entity_type,
            project_id=project_id, count_before=_rows_before,
        )
        raise PostingRefused(
            f"Credit note {data.credit_note_number} is already recorded for this "
            f"supplier, so no second credit was created."
        ) from exc
    except _PRE_WRITE_ERRORS as exc:
        _release(
            db, posting.id, str(exc), entity_type=posting.entity_type,
            project_id=project_id, count_before=_rows_before,
        )
        raise

    _attach_source(db, document, AttachmentEntity.INVOICE, credit.id)

    audit_service.write_event(
        db, AuditAction.CREATE, "ai_import_credit_note", actor.id, credit.id,
        after_value={
            "credit_note_number": credit.invoice_number,
            "total_amount": float(credit.total_amount),
            "credits_invoice_id": (
                str(credit.credits_invoice_id) if credit.credits_invoice_id else None
            ),
            "source_document": str(document.id),
        },
        notes=(
            "Supplier credit recorded as a negative invoice so it nets against the "
            "supplier balance. No payment status was changed."
        ),
    )
    return _complete(db, posting, credit.id, credit.invoice_number)


# ── Unsupported postings ──────────────────────────────────────────────────────

_UNSUPPORTED: dict[AIImportDocumentType, str] = {
    # QUOTATION and PRO_FORMA_INVOICE used to be refused here, because the
    # system had nowhere to put either. They now have destinations of their
    # own — Procurement and provisional_charges — so they post, and neither
    # touches Accounts Payable or stock. See post_quotation and
    # post_provisional_charge above.
    # SUPPLIER_CREDIT_NOTE used to be refused here: the system had no credit
    # record at all. Migration 0084 gave it one -- a negative invoice, which
    # nets through every place the supplier balance is already summed -- so
    # it posts through post_credit_note above.
    AIImportDocumentType.SUPPLIER_STATEMENT: (
        "A supplier statement is never posted. Every line on it normally restates an "
        "invoice this system already holds, so posting it would create a second "
        "liability for each one. Reconcile it instead, from the statement screen: that "
        "reports which of its lines are missing here, which are already recorded, and "
        "where the balances disagree."
    ),
    AIImportDocumentType.PAYMENT_PROOF: (
        "Proof of payment is stored as evidence only. Capture the payment on the payments "
        "screen against the invoice it settles so the invoice status is derived from a real "
        "payment record rather than from a document."
    ),
    AIImportDocumentType.UNKNOWN: (
        "The document type is not identified, so there is no posting path. "
        "Set the correct document type first."
    ),
}


# ── Entry point ───────────────────────────────────────────────────────────────

def post_document(
    db: Session,
    document: AIImportDocument,
    payload: DocumentExtractionPayload,
    actor: User,
    *,
    destination: Optional[DeliveryDestination] = None,
    lot_id: Optional[uuid.UUID] = None,
    overrun_reason: Optional[str] = None,
) -> AIImportPosting:
    """
    Post a document through the path its type dictates.

    Callers must have already checked the policy verdict: this function trusts
    that a BLOCKED document never reaches it, and enforces only the invariants
    that belong to posting itself.

    `lot_id` and `overrun_reason` are accepted so the API contract stays stable,
    but imported receipts go to the project warehouse, so supplying them is
    rejected rather than quietly ignored.
    """
    doc_type = document.document_type

    if lot_id is not None or overrun_reason is not None:
        raise PostingRefused(
            "An imported delivery is received into the project warehouse, so a lot or "
            "an overrun reason cannot be applied at this step. Post the receipt first, "
            "then issue the material to the lot through the warehouse screen."
        )

    if doc_type in _UNSUPPORTED:
        raise PostingRefused(_UNSUPPORTED[doc_type])

    # Fuel is measured in litres against a storage location, not in warehouse
    # stock. A fuel order posted down the materials path creates a materials
    # purchase order, and the delivery that follows tries to receive 500
    # litres of diesel into the warehouse as though it were cement. The
    # document does not name a storage location, and guessing one would put
    # the fuel in the wrong tank, so this refuses rather than improvises.
    if doc_type == AIImportDocumentType.PURCHASE_ORDER and routing._mentions_fuel(payload):
        raise PostingRefused(
            "This order is for fuel, which is tracked in litres against a storage "
            "location rather than as warehouse stock. Capture it on the fuel screen "
            "against the storage location it was delivered into — the document does "
            "not say which one, and putting it in the wrong tank corrupts the fuel "
            "reconciliation."
        )

    if doc_type == AIImportDocumentType.MATERIAL_REQUEST:
        posting = post_material_request(db, document, payload, actor)
    elif doc_type == AIImportDocumentType.QUOTATION:
        posting = post_quotation(db, document, payload, actor)
    elif doc_type == AIImportDocumentType.PRO_FORMA_INVOICE:
        posting = post_provisional_charge(db, document, payload, actor)
    elif doc_type == AIImportDocumentType.PURCHASE_ORDER:
        posting = post_purchase_order(db, document, payload, actor)
    elif doc_type in (AIImportDocumentType.DELIVERY_NOTE, AIImportDocumentType.GOODS_RECEIVED_NOTE):
        posting = post_goods_receipt(
            db, document, payload, actor,
            destination=destination or DeliveryDestination.SITE_STORE,
        )
    elif doc_type == AIImportDocumentType.SUPPLIER_INVOICE:
        posting = post_supplier_invoice(db, document, payload, actor)
    elif doc_type == AIImportDocumentType.SUPPLIER_CREDIT_NOTE:
        posting = post_credit_note(db, document, payload, actor)
    elif doc_type == AIImportDocumentType.RECEIPT:
        posting = post_receipt(db, document, payload, actor)
    else:
        raise PostingRefused(
            f"No posting path is implemented for {doc_type.value.replace('_', ' ').lower()}."
        )

    document.status = AIImportDocumentStatus.POSTED
    db.commit()
    return posting


def incomplete_postings(db: Session) -> list[AIImportPosting]:
    """
    Claims that never recorded an entity id.

    Each one is a process that died mid-post. The business record may or may
    not exist, so these are listed for a person to check rather than retried.
    """
    return (
        db.query(AIImportPosting)
        .filter(
            AIImportPosting.entity_id.is_(None),
            AIImportPosting.reversed_at.is_(None),
        )
        .order_by(AIImportPosting.posted_at.desc())
        .all()
    )


# ── Resolving an interrupted posting ──────────────────────────────────────────

# The record type each posting kind creates, for the "it does exist" path.
_POSTED_ENTITY_MODELS: dict[str, str] = {
    "material_request": "app.models.material_request:MaterialRequest",
    "purchase_order":   "app.models.purchase_order:PurchaseOrder",
    "goods_receipt":    "app.models.delivery:Delivery",
    "invoice":          "app.models.invoice:Invoice",
    "quotation":           "app.models.quotation:Quotation",
    "provisional_charge":  "app.models.provisional_charge:ProvisionalCharge",
    # A credit note is an Invoice row of kind CREDIT_NOTE (migration 0084),
    # so it resolves to the same model. The entity_type is kept distinct
    # because the two are not interchangeable to a person reading the
    # posting log, and _written_row_count counts them separately.
    "credit_note":         "app.models.invoice:Invoice",
}


def _load_entity_model(entity_type: str):
    import importlib

    path = _POSTED_ENTITY_MODELS.get(entity_type)
    if not path:
        raise PostingRefused(f"'{entity_type}' is not a resolvable posting type.")
    module_name, class_name = path.split(":")
    return getattr(importlib.import_module(module_name), class_name)


def _entity_label(entity) -> str:
    for attr in ("invoice_number", "po_number", "request_number", "delivery_number",
                 "quote_number", "reference"):
        value = getattr(entity, attr, None)
        if value:
            return str(value)
    return str(entity.id)[:8]


def resolve_incomplete_posting(
    db: Session,
    posting_id: uuid.UUID,
    resolution: str,
    actor: User,
    note: str,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[AIImportPosting]:
    """
    Close out a posting attempt that was interrupted after its claim was taken.

    An interrupted claim deliberately blocks every retry, because the business
    record may or may not have been created. That protects the books, but on
    its own it would leave the document permanently stuck. This is the way
    out, and it is a human decision backed by a look at the destination
    module:

      * `link`    — the record does exist. Its id is recorded against the
                    claim, finishing the posting; the document becomes POSTED.
      * `discard` — the record does not exist. The claim is deleted, freeing
                    the idempotency key so the document can be posted properly.

    Choosing `discard` when the record *does* exist would allow a duplicate,
    so the note explaining what was checked is mandatory and audited. `link`
    verifies the record genuinely exists, belongs to the document's project,
    and is not already claimed by another document.

    Returns the completed posting for `link`, and None for `discard` (the row
    is gone).
    """
    posting = db.get(AIImportPosting, posting_id)
    if posting is None:
        raise NotFoundError(f"Posting {posting_id} not found.")
    if posting.entity_id is not None:
        raise ConflictError(
            f"This posting already points at {posting.entity_type.replace('_', ' ')} "
            f"{posting.entity_label or posting.entity_id}; there is nothing to resolve."
        )
    if posting.reversed_at is not None:
        raise ConflictError("This posting attempt has already been resolved.")
    if not note or len(note.strip()) < 3:
        raise ValidationError(
            "Describe what you found in the destination module. This decision cannot "
            "be reconstructed later without it."
        )

    document = db.get(AIImportDocument, posting.document_id)
    if document is None:
        raise NotFoundError("The document behind this posting no longer exists.")

    if resolution == "link":
        if entity_id is None:
            raise ValidationError(
                "Supply the id of the record that was created, or choose discard if "
                "no record exists."
            )
        model = _load_entity_model(posting.entity_type)
        entity = db.get(model, entity_id)
        if entity is None:
            raise NotFoundError(
                f"No {posting.entity_type.replace('_', ' ')} with that id exists. "
                f"If the record was never created, choose discard instead."
            )
        entity_project = getattr(entity, "project_id", None)
        if document.project_id and entity_project and entity_project != document.project_id:
            raise ValidationError(
                "That record belongs to a different project than the document."
            )
        # Guard against attaching one record to two documents.
        clash = (
            db.query(AIImportPosting)
            .filter(
                AIImportPosting.entity_type == posting.entity_type,
                AIImportPosting.entity_id == entity_id,
                AIImportPosting.reversed_at.is_(None),
                AIImportPosting.id != posting.id,
            )
            .first()
        )
        if clash:
            raise ConflictError(
                f"That record is already recorded against import document "
                f"{clash.document_id}. Linking it here would claim one record twice."
            )

        posting.entity_id = entity_id
        posting.entity_label = _entity_label(entity)[:255]
        document.status = AIImportDocumentStatus.POSTED
        audit_service.write_event(
            db, AuditAction.UPDATE, "ai_import_posting_resolved", actor.id, posting.id,
            after_value={
                "resolution": "link",
                "entity_type": posting.entity_type,
                "entity_id": str(entity_id),
                "document_id": str(document.id),
                "note": note.strip(),
            },
            notes="Interrupted posting resolved: the record was found and linked.",
        )
        db.commit()
        db.refresh(posting)
        return posting

    if resolution == "discard":
        audit_service.write_event(
            db, AuditAction.UPDATE, "ai_import_posting_resolved", actor.id, posting.id,
            after_value={
                "resolution": "discard",
                "entity_type": posting.entity_type,
                "document_id": str(document.id),
                "note": note.strip(),
            },
            notes="Interrupted posting discarded: no record was created. The document "
                  "may be posted again.",
        )
        # Delete rather than merely flag, so the original idempotency key is
        # free again and _claim keeps working off the unchanging key.
        db.delete(posting)
        if document.status == AIImportDocumentStatus.POSTED:
            document.status = AIImportDocumentStatus.AWAITING_REVIEW
        db.commit()
        return None

    raise ValidationError(
        f"'{resolution}' is not a resolution. Use link when the record exists, "
        f"discard when it does not."
    )


def incomplete_posting_details(db: Session) -> list[dict]:
    """Interrupted postings with enough context for someone to go and check."""
    out: list[dict] = []
    for posting in incomplete_postings(db):
        document = db.get(AIImportDocument, posting.document_id)
        out.append({
            "posting_id": str(posting.id),
            "document_id": str(posting.document_id),
            "document_name": document.file_name if document else None,
            "document_status": document.status.value if document else None,
            "entity_type": posting.entity_type,
            "project_id": str(posting.project_id) if posting.project_id else None,
            "payload": posting.payload,
            "posted_by": str(posting.posted_by),
            "posted_at": posting.posted_at.isoformat() if posting.posted_at else None,
            "what_to_do": (
                f"Check the {posting.entity_type.replace('_', ' ')} list for this project. "
                f"If the record exists, resolve as link with its id. If it does not, "
                f"resolve as discard and the document can be posted again."
            ),
        })
    return out
