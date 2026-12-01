"""
Seed the external-procurement scenario that
tests/audit/external-procurement.spec.mjs drives in a browser.

Six documents, because the screen behaves differently for each and the
differences are the point of the change:

  Invoice 85956          quotes "delivery note 89533" in its notes, and that
                         delivery note exists. An explicit cross-reference is
                         a fact read off the paper, so this pair is linked
                         automatically and shows as confirmed.

  Invoice 86012          same supplier, same site, invoiced the day after a
                         delivery, and quotes nothing. This is the case the
                         feature exists for: a real candidate on
                         circumstantial evidence alone, which must be
                         proposed and must NOT be auto-confirmed.

  Delivery note 89533    40 bags of cement and 6 m3 of concrete, with lines
                         whose descriptions differ in case and punctuation
                         from the invoice's. The line matcher has to pair
                         them anyway, which is what makes it worth having.

  Delivery note 90114    delivered and nobody has billed it. Appears under
                         unmatched delivery notes, and is the exposure the
                         material position reports as "received, not yet
                         billed".

  Invoice 86100          invoiced 100 bags against a delivery of 40 — a
                         partial delivery, so the suggested line quantity is
                         capped at 40 and the card says so.

  Credit note CN-0007    12 bags returned. It must net against the supplier
                         balance and show as returned in the material
                         position, and it must never be matched to a
                         delivery note.

Everything here is fictional. No supplier name, document number or figure
comes from a real client document. Run it against a throwaway database only
— it refuses anything that is not a local host. Credentials come from the
environment; this script never contains one.

Run:
    AUDIT_EMAIL=... AUDIT_PASSWORD=... \
    DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/hmh_audit \
    python scripts/seed_external_procurement_audit.py
"""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.security import hash_password
from app.db.session import db_session
from app.models.delivery import Delivery, DeliveryItem
from app.models.enums import ProjectStatus, RecordStatus, UserRole
from app.models.invoice import Invoice
from app.models.project import Project
from app.models.site import Site
from app.models.supplier import Supplier
from app.models.user import User
from app.schemas.invoice_item import CreditNoteCreate
from app.services import invoice_item_service, invoice_service

PROJECT_NAME = os.environ.get("AUDIT_EXTERNAL_PROJECT", "External Procurement Audit")
SUPPLIER_NAME = "Audit Readymix Supplies"
OTHER_SUPPLIER_NAME = "Audit Steel Traders"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _now():
    return datetime.now(timezone.utc)


def _guard_local_database() -> None:
    """The audit stack exists so that nothing has to be trusted to remember
    which database it is pointed at. This is that check."""
    url = os.environ.get("DATABASE_URL", "")
    host = urlparse(url).hostname
    if host not in LOCAL_HOSTS:
        raise SystemExit(
            f"Refusing to seed: DATABASE_URL host is {host!r}, not a local host. "
            "This script writes fictional procurement records and belongs on a "
            "throwaway database only."
        )


def _owner(db) -> User:
    email = os.environ.get("AUDIT_EMAIL")
    password = os.environ.get("AUDIT_PASSWORD")
    if not email or not password:
        raise SystemExit("Set AUDIT_EMAIL and AUDIT_PASSWORD.")
    user = db.query(User).filter(User.email == email).first()
    if user:
        return user
    user = User(full_name="External Procurement Auditor", email=email,
                password_hash=hash_password(password), role=UserRole.OWNER,
                is_active=True, must_reset_password=False,
                failed_login_attempts=0, locked_until=None, created_by=None)
    db.add(user); db.flush()
    print(f"Created owner {email}")
    return user


def _supplier(db, name: str) -> Supplier:
    row = db.query(Supplier).filter(Supplier.name == name).first()
    if not row:
        row = Supplier(id=uuid.uuid4(), name=name, payment_due_days=30,
                       created_at=_now(), updated_at=_now())
        db.add(row); db.flush()
    return row


def _invoice(db, *, project, site, supplier, owner, number, total, days_ago,
             notes=None, lines=()):
    existing = db.query(Invoice).filter(
        Invoice.supplier_id == supplier.id, Invoice.invoice_number == number,
    ).first()
    if existing:
        print(f"  invoice {number} already present")
        return existing
    invoice = Invoice(
        id=uuid.uuid4(), invoice_number=number, supplier_id=supplier.id,
        project_id=project.id, site_id=site.id,
        invoice_date=(_now() - timedelta(days=days_ago)).date(),
        total_amount=total, status=RecordStatus.DRAFT,
        captured_by=owner.id, captured_at=_now(), notes=notes,
        created_at=_now(), updated_at=_now(),
    )
    db.add(invoice); db.flush()
    if lines:
        invoice_item_service.replace_items(db, invoice.id, list(lines), owner.id)
    print(f"  invoice {number}: R{total:,.2f}, {len(lines)} line(s)"
          + (f", quotes {notes!r}" if notes else ""))
    return invoice


def _delivery(db, *, project, site, supplier, owner, reference, days_ago, lines):
    existing = db.query(Delivery).filter(
        Delivery.supplier_id == supplier.id,
        Delivery.supplier_delivery_note_number == reference,
    ).first()
    if existing:
        print(f"  delivery note {reference} already present")
        return existing
    delivery = Delivery(
        id=uuid.uuid4(), delivery_number=f"DEL-{reference}",
        supplier_delivery_note_number=reference, supplier_id=supplier.id,
        project_id=project.id, site_id=site.id, received_by_user_id=owner.id,
        delivery_date=_now() - timedelta(days=days_ago),
        delivery_status=RecordStatus.RECEIVED,
        created_at=_now(), updated_at=_now(),
    )
    db.add(delivery); db.flush()
    for description, quantity, unit in lines:
        db.add(DeliveryItem(
            id=uuid.uuid4(), delivery_id=delivery.id, description=description,
            quantity_received=quantity, unit=unit, created_at=_now(),
        ))
    db.flush()
    print(f"  delivery note {reference}: {len(lines)} line(s)")
    return delivery


def seed() -> None:
    _guard_local_database()
    with db_session() as db:
        owner = _owner(db)
        project = db.query(Project).filter(Project.name == PROJECT_NAME).first()
        if not project:
            project = Project(
                name=PROJECT_NAME, code=f"EXT-{uuid.uuid4().hex[:5].upper()}",
                status=ProjectStatus.ACTIVE, created_by=owner.id,
                created_at=_now(), updated_at=_now(),
            )
            db.add(project); db.flush()
            print(f"Created project {PROJECT_NAME}")

        site = db.query(Site).filter(
            Site.project_id == project.id, Site.name == "Audit Site A",
        ).first()
        if not site:
            site = Site(id=uuid.uuid4(), project_id=project.id, name="Audit Site A",
                        created_at=_now(), updated_at=_now())
            db.add(site); db.flush()

        supplier = _supplier(db, SUPPLIER_NAME)
        _supplier(db, OTHER_SUPPLIER_NAME)
        db.commit()

        print("Delivery notes:")
        # Descriptions differ from the invoice's in case and punctuation on
        # purpose: a line matcher that only handles exact strings is no use
        # on real supplier paperwork.
        _delivery(db, project=project, site=site, supplier=supplier, owner=owner,
                  reference="89533", days_ago=9, lines=[
                      ("Cement 42.5N 50kg bag", 40, "bag"),
                      ("32MPa Concrete", 6, "m3"),
                  ])
        _delivery(db, project=project, site=site, supplier=supplier, owner=owner,
                  reference="90114", days_ago=4, lines=[
                      ("River sand", 8, "m3"),
                  ])
        _delivery(db, project=project, site=site, supplier=supplier, owner=owner,
                  reference="90220", days_ago=2, lines=[
                      ("Cement 42.5N 50kg bag", 40, "bag"),
                  ])
        db.commit()

        print("Invoices:")
        _invoice(db, project=project, site=site, supplier=supplier, owner=owner,
                 number="85956", total=5750.00, days_ago=8,
                 notes="Ref delivery note 89533",
                 lines=[
                     {"description": "CEMENT 42,5N 50KG BAG", "quantity": 40,
                      "unit": "bag", "unit_price_excl_vat": 50, "vat_rate": 15},
                     {"description": "32MPA CONCRETE", "quantity": 6,
                      "unit": "m3", "unit_price_excl_vat": 500, "vat_rate": 15},
                     {"description": "Transport to site", "line_total_excl_vat": 0,
                      "line_type": "TRANSPORT", "vat_rate": 15},
                 ])
        # No cross-reference at all. Same supplier, same site, invoiced the
        # day after the delivery — a real candidate on circumstance alone,
        # which has to be proposed rather than confirmed.
        _invoice(db, project=project, site=site, supplier=supplier, owner=owner,
                 number="86012", total=1208.00, days_ago=3,
                 lines=[
                     {"description": "River Sand", "quantity": 8, "unit": "m3",
                      "unit_price_excl_vat": 131.30, "vat_rate": 15},
                 ])
        # 100 invoiced against 40 delivered: the partial-delivery case, where
        # the suggested quantity must be capped at what arrived.
        _invoice(db, project=project, site=site, supplier=supplier, owner=owner,
                 number="86100", total=5750.00, days_ago=1,
                 lines=[
                     {"description": "Cement 42,5N 50kg", "quantity": 100,
                      "unit": "bag", "unit_price_excl_vat": 50, "vat_rate": 15},
                 ])
        db.commit()

        print("Credit note:")
        existing_credit = db.query(Invoice).filter(
            Invoice.supplier_id == supplier.id, Invoice.invoice_number == "CN-0007",
        ).first()
        if existing_credit:
            print("  CN-0007 already present")
        else:
            credit = invoice_service.create_credit_note(
                db, project.id,
                CreditNoteCreate(
                    supplier_id=supplier.id, credit_note_number="CN-0007",
                    total_amount=690.00, reason="12 bags returned, damaged on arrival",
                    site_id=site.id,
                    items=[{"description": "Cement 42,5N 50kg", "quantity": 12,
                            "unit": "bag", "unit_price_excl_vat": 50}],
                ),
                owner.id,
            )
            print(f"  CN-0007: R{float(credit.total_amount):,.2f} (negative, so it nets)")

        print(f"\nSeeded. Open /reconciliation/external and choose {PROJECT_NAME!r}.")
        print("Press 'Search again' once to raise the proposals, then review them.")


if __name__ == "__main__":
    seed()
