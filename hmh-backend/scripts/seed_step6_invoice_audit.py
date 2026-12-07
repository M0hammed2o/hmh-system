"""
Seed the step-6 scenario that tests/audit/step6-invoice.spec.mjs drives in a
browser.

The state it builds is the one no committed seeder produced, which is why the
reported defect had no browser coverage: a material request whose steps 1 to 5
are finished and which has **purchase orders with no invoice against them**.
`seed_procurement_demo.py` cannot be used — its MR-DEMO-001 runs all the way to
INV-DEMO-001, so it is already past the step under test.

One request, **three** purchase orders, one per supplier:

  Fuel Up (audit)          250 L of diesel at R31.47 = R7 867.50 — the reported
                           figures, so a wrong total is recognisable on screen
  Account Supplies (audit) 40 bags of cement at R95.00 = R3 800.00
  Cash Hardware (audit)    6 shovels at R249.00 = R1 494.00

Three rather than one, deliberately, and three is the number the spec needs:
one order per button, so "Enter manually", "Upload invoice" and "Skip" can each
be driven to completion without any of them disturbing the others.

It also buys the behaviour a single-PO fixture cannot show at all — invoices
are per purchase order, so settling one order must leave the rest outstanding
and must not let step 7 go live early.

Everything here is fictional: two invented suppliers, one invented project, no
real figures from any client. Run it against a throwaway database only; it
refuses anything that is not a local host. Credentials come from the
environment and this script never contains one.

Run:
    AUDIT_EMAIL=... AUDIT_PASSWORD=... \
    DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/hmh_audit \
    python scripts/seed_step6_invoice_audit.py
"""

import os
import sys
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.security import hash_password
from app.db.session import db_session
from app.models.enums import (
    DeliveryDestination, MRPriority, ProjectStatus, RecordStatus, UserRole,
)
from app.models.material_request import MaterialRequest, MaterialRequestItem
from app.models.mr_email_log import MREmailLog
from app.models.mr_quote import MRQuote
from app.models.project import Project
from app.models.purchase_order import PurchaseOrder, PurchaseOrderItem
from app.models.site import Site
from app.models.supplier import Supplier
from app.models.user import User

PROJECT_NAME = os.environ.get("AUDIT_STEP6_PROJECT", "Step 6 Audit Project")
MR_NUMBER = "MR-STEP6-0001"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

# The reported case, kept as the figures under test so a wrong total is
# recognisable rather than plausible.
# The order of this list is the order the three rows appear in on screen, and
# the spec drives row 1 with "Enter manually", row 2 with "Upload invoice" and
# row 3 with "Skip". Reordering it reorders the spec's targets.
ORDERS = [
    {"supplier": "Fuel Up (audit)",          "email": "fuel@example.test",
     "description": "Diesel",  "qty": 250, "unit": "L",    "rate": 31.47},
    {"supplier": "Account Supplies (audit)", "email": "account@example.test",
     "description": "Cement",  "qty": 40,  "unit": "bag",  "rate": 95.00},
    {"supplier": "Cash Hardware (audit)",    "email": "cash@example.test",
     "description": "Shovels", "qty": 6,   "unit": "each", "rate": 249.00},
]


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
    user = User(
        full_name="Step 6 Audit Owner", email=email,
        password_hash=hash_password(password), role=UserRole.OWNER,
        is_active=True, must_reset_password=False,
        failed_login_attempts=0, locked_until=None, created_by=None,
    )
    db.add(user)
    db.flush()
    print(f"Created owner {email}")
    return user


def _supplier(db, name: str, email: str) -> Supplier:
    row = db.query(Supplier).filter(Supplier.name == name).first()
    if not row:
        row = Supplier(
            name=name, email=email, is_active=True,
            created_at=_now(), updated_at=_now(),
        )
        db.add(row)
        db.flush()
    return row


def seed() -> None:
    _guard_local_database()
    with db_session() as db:
        owner = _owner(db)

        project = db.query(Project).filter(Project.name == PROJECT_NAME).first()
        if not project:
            project = Project(
                name=PROJECT_NAME, code=f"S6-{uuid.uuid4().hex[:5].upper()}",
                status=ProjectStatus.ACTIVE, created_by=owner.id,
                created_at=_now(), updated_at=_now(),
            )
            db.add(project)
            db.flush()
            print(f"Created project {PROJECT_NAME} ({project.code})")

        site = db.query(Site).filter_by(
            project_id=project.id, name="Step 6 Audit Site"
        ).first()
        if not site:
            site = Site(
                project_id=project.id, name="Step 6 Audit Site",
                site_type="construction_site", is_active=True,
                created_at=_now(), updated_at=_now(),
            )
            db.add(site)
            db.flush()

        suppliers = [_supplier(db, o["supplier"], o["email"]) for o in ORDERS]
        db.commit()

        existing = db.query(MaterialRequest).filter_by(request_number=MR_NUMBER).first()
        if existing:
            print(f"{MR_NUMBER} already present — leaving it as it is.")
            print("Drop and rebuild the database for a clean step-6 state.")
            return

        # ── The request: steps 1 and 2 done ───────────────────────────────────
        #
        # CONVERTED_TO_PO rather than APPROVED, because purchase orders exist
        # below and the status has to agree with them; approved_at is what the
        # screen prints on step 2.
        mr = MaterialRequest(
            request_number=MR_NUMBER,
            project_id=project.id, site_id=site.id,
            requested_by=owner.id,
            preferred_supplier_id=suppliers[0].id,
            status=RecordStatus.CONVERTED_TO_PO,
            procurement_category="MATERIAL",
            requested_date=_now(),
            priority=MRPriority.NORMAL,
            delivery_destination=DeliveryDestination.SITE_STORE,
            over_boq=False,
            approved_by=owner.id, approved_at=_now(),
            converted_to_po_at=_now(),
            notes="Synthetic step-6 fixture. No invoice captured, deliberately.",
            created_at=_now(), updated_at=_now(),
        )
        db.add(mr)
        db.flush()

        for order in ORDERS:
            db.add(MaterialRequestItem(
                material_request_id=mr.id,
                description=order["description"],
                requested_quantity=order["qty"],
                approved_quantity=order["qty"],
                unit=order["unit"],
            ))

        # ── Step 3: the enquiry went out ──────────────────────────────────────
        #
        # MOCK_SENT is one of CONTACTED_EMAIL_STATUSES, so step 3 reads as
        # genuinely sent rather than skipped — this fixture is about step 6 and
        # should not lean on the step-3 skip to get there.
        db.add(MREmailLog(
            material_request_id=mr.id, supplier_id=suppliers[0].id,
            sent_to_email=suppliers[0].email or "",
            email_subject=f"Enquiry {MR_NUMBER}",
            status="MOCK_SENT", sent_by=owner.id,
            sent_at=_now(), created_at=_now(),
        ))
        db.flush()

        print("Purchase orders, each awaiting an invoice:")
        for index, (order, supplier) in enumerate(zip(ORDERS, suppliers), start=1):
            total = round(order["qty"] * order["rate"], 2)

            po = PurchaseOrder(
                po_number=f"PO-STEP6-{index:04d}",
                project_id=project.id, site_id=site.id,
                supplier_id=supplier.id, material_request_id=mr.id,
                status=RecordStatus.SENT,
                po_date=_now(),
                subtotal_amount=total, vat_amount=0, total_amount=total,
                created_by=owner.id, approved_by=owner.id,
                sent_at=_now(),
                notes="Synthetic step-6 fixture.",
                created_at=_now(), updated_at=_now(),
            )
            db.add(po)
            db.flush()

            db.add(PurchaseOrderItem(
                purchase_order_id=po.id,
                description=order["description"],
                quantity_ordered=order["qty"], unit=order["unit"],
                rate=order["rate"], line_total=total,
                created_at=_now(),
            ))

            # ── Step 4 and 5: the quote is approved AND linked to the PO ──────
            #
            # purchase_order_id is the load-bearing part. Step 5 is COMPLETE
            # only when no approved quote is still without a PO, so an
            # unlinked quote would park this fixture on step 5 and the spec
            # would never reach the step it exists to test.
            db.add(MRQuote(
                material_request_id=mr.id, supplier_id=supplier.id,
                description=order["description"],
                quoted_quantity=order["qty"], unit=order["unit"],
                unit_price=order["rate"], total_price=total,
                is_selected=True, source="MANUAL", status="APPROVED",
                approved_at=_now(), purchase_order_id=po.id,
                created_at=_now(),
            ))
            db.flush()

            print(f"  {po.po_number}  {supplier.name}: "
                  f"{order['qty']} {order['unit']} at R{order['rate']:.2f} "
                  f"= R{total:,.2f} — no invoice")

        db.commit()

        # Deliberately absent, and the reason this fixture exists:
        #   * no Invoice row against either purchase order
        #   * no delivery
        #   * no skip recorded on either order
        # So step 6 is CURRENT with three orders awaiting an invoice, and step 7
        # is WAITING.
        print(f"\nRequest: {MR_NUMBER}  (project {PROJECT_NAME})")
        print(f"Step 6 is the live step, with {len(ORDERS)} orders and no invoices.")


if __name__ == "__main__":
    seed()
