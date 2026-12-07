"""
Pytest fixtures for HMH backend tests.

TEST_DATABASE_URL must be set explicitly — the test suite must NEVER fall back to
DATABASE_URL (the main local DB). Running tests against the main DB causes
create_all() to pre-create tables, which breaks Alembic migration runs.

Each test that needs a clean slate uses the `db` fixture with rollback.
The FastAPI test client is provided via `client` fixture.
"""

import os
import uuid
import pytest
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# ── App imports ────────────────────────────────────────────────────────────────
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import settings
from app.core.security import hash_password
from app.db.base import Base
from app.db.session import get_db
import app.models  # registers all models on Base.metadata
from main import app

# ── Test DB setup ──────────────────────────────────────────────────────────────
TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DB_URL:
    raise RuntimeError(
        "TEST_DATABASE_URL is not set. "
        "The test suite must use a dedicated database, never DATABASE_URL. "
        "Set TEST_DATABASE_URL=postgresql://hmh:hmhdev@localhost:55432/hmh_test and re-run."
    )

engine = create_engine(TEST_DB_URL, pool_pre_ping=True, echo=False)
TestSessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)


@pytest.fixture(scope="session", autouse=True)
def ensure_tables():
    """Create all tables once per test session. Also relaxes NOT NULL on updated columns."""
    from sqlalchemy import text as _t

    # ── Enum types the ORM declares with create_type=False ────────────────────
    # create_all() will not emit CREATE TYPE for these, so they must exist
    # before the tables that use them. Mirrors alembic 0076.
    _AI_IMPORT_ENUMS = {
        "ai_import_batch_status_enum": (
            "'OPEN', 'PROCESSING', 'COMPLETE', 'CANCELLED'"
        ),
        "ai_import_document_type_enum": (
            "'MATERIAL_REQUEST', 'QUOTATION', 'PURCHASE_ORDER', 'PRO_FORMA_INVOICE', "
            "'SUPPLIER_INVOICE', 'DELIVERY_NOTE', "
            "'GOODS_RECEIVED_NOTE', 'SUPPLIER_CREDIT_NOTE', 'PAYMENT_PROOF', "
            # Added by migration 0085.
            "'RECEIPT', 'SUPPLIER_STATEMENT', 'UNKNOWN'"
        ),
        "ai_import_document_status_enum": (
            "'UPLOADED', 'QUEUED', 'PROCESSING', 'EXTRACTED', 'CLASSIFIED', 'MATCHING', "
            "'AWAITING_REVIEW', 'AWAITING_AUTHORISATION', 'READY_TO_POST', 'POSTED', "
            "'PARTIALLY_POSTED', 'FAILED', 'REJECTED', 'DUPLICATE'"
        ),
        "ai_import_processing_outcome_enum": (
            "'AUTO_ELIGIBLE', 'NEEDS_REVIEW', 'BLOCKED'"
        ),
        "ai_import_match_status_enum": (
            "'PROPOSED', 'CONFIRMED', 'REJECTED', 'AMBIGUOUS'"
        ),
        "ai_import_job_status_enum": (
            "'PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'DEAD'"
        ),
        # Mirrors alembic 0081.
        "provisional_charge_status_enum": (
            "'PENDING', 'INVOICED', 'CANCELLED'"
        ),
    }
    with engine.begin() as conn:
        for _name, _labels in _AI_IMPORT_ENUMS.items():
            conn.execute(_t(f"""
                DO $$ BEGIN
                    CREATE TYPE {_name} AS ENUM ({_labels});
                EXCEPTION WHEN duplicate_object THEN NULL;
                END $$;
            """))

    Base.metadata.create_all(bind=engine)
    # ── Schema patches for test DB (create_all skips existing tables) ────────────
    with engine.begin() as conn:
        # material_request_items.item_id must be nullable (changed in ORM)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'material_request_items'
                    AND column_name = 'item_id' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE material_request_items ALTER COLUMN item_id DROP NOT NULL;
                END IF;
            END $$;
        """))
        # alert_recipients.last_inbound_at added in migration 0005
        conn.execute(_t("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'alert_recipients'
                    AND column_name = 'last_inbound_at'
                ) THEN
                    ALTER TABLE alert_recipients ADD COLUMN last_inbound_at TIMESTAMPTZ;
                END IF;
            END $$;
        """))
        # attachments.file_url: legacy NOT NULL column from migration 0001,
        # now in ORM model.  Add if missing (test DBs created via create_all
        # before today's model change won't have it).
        conn.execute(_t("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'attachments' AND column_name = 'file_url'
                ) THEN
                    ALTER TABLE attachments ADD COLUMN file_url VARCHAR(1000);
                ELSE
                    ALTER TABLE attachments ALTER COLUMN file_url DROP NOT NULL;
                END IF;
            END $$;
        """))
        # payments.amount: legacy NOT NULL from migration 0001, now in ORM model.
        conn.execute(_t("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'payments' AND column_name = 'amount'
                ) THEN
                    ALTER TABLE payments ADD COLUMN amount NUMERIC(14,2);
                ELSE
                    ALTER TABLE payments ALTER COLUMN amount DROP NOT NULL;
                END IF;
            END $$;
        """))
        # fuel_logs evidence photo columns (migration 0012)
        for _col in ["photo_odometer VARCHAR(1000)", "photo_pump VARCHAR(1000)",
                     "photo_invoice VARCHAR(1000)", "distance_km NUMERIC(10,1)",
                     "efficiency_kpl NUMERIC(8,3)", "l_per_100km NUMERIC(8,3)"]:
            _cn = _col.split()[0]
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_name='fuel_logs' AND column_name='{_cn}')
                    THEN ALTER TABLE fuel_logs ADD COLUMN {_col}; END IF;
                END $$;
            """))
        # user_role_enum: add READ_ONLY if missing (migration 0011)
        conn.execute(_t("""
            DO $$
            BEGIN
                ALTER TYPE user_role_enum ADD VALUE IF NOT EXISTS 'READ_ONLY';
            EXCEPTION WHEN others THEN NULL;
            END$$;
        """))
        # attachment_entity_enum: add values from migrations 0013-0019
        for _val in ["STAGE_STATUS", "PAYMENT", "FUEL_LOG", "MATERIAL_REQUEST", "SUPPLIER", "LOT", "PROJECT"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE attachment_entity_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))
        # attachment_type_enum: add values from migration 0019
        for _val in ["PROGRESS_PHOTO", "PROOF_OF_WORK", "FUEL_SLIP", "QUOTATION", "PO_DOCUMENT"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE attachment_type_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))
        # migration 0021: record_status_enum SUPPLIER_CONFIRMED
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE record_status_enum ADD VALUE IF NOT EXISTS 'SUPPLIER_CONFIRMED';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))

        # migration 0022: alert_type_enum new operational values
        for _val in [
            "MR_APPROVED", "PO_SENT_ALERT", "DELIVERY_RECEIVED_ALERT",
            "WAREHOUSE_TRANSFER_COMPLETED", "INVOICE_CAPTURED",
            "PAYMENT_COMPLETED", "PARTIAL_PAYMENT_RECORDED",
            "MILESTONE_COMPLETED_ALERT", "MILESTONE_DELAYED_ALERT",
        ]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE alert_type_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))

        # migration 0023: PAYMENT_DUE alert type
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE alert_type_enum ADD VALUE IF NOT EXISTS 'PAYMENT_DUE';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))

        # migration 0028: Phase E Gmail OCR pipeline alert types
        for _val in ["DUPLICATE_INVOICE", "OCR_EXTRACTION_FAILED", "SUPPLIER_MISMATCH"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE alert_type_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))

        # migration 0022: alert_recipients new category flags + project_id
        conn.execute(_t("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='alert_recipients' AND column_name='receives_procurement_alerts')
                THEN ALTER TABLE alert_recipients
                    ADD COLUMN receives_procurement_alerts BOOLEAN NOT NULL DEFAULT FALSE; END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='alert_recipients' AND column_name='receives_milestone_alerts')
                THEN ALTER TABLE alert_recipients
                    ADD COLUMN receives_milestone_alerts BOOLEAN NOT NULL DEFAULT FALSE; END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='alert_recipients' AND column_name='receives_payment_alerts')
                THEN ALTER TABLE alert_recipients
                    ADD COLUMN receives_payment_alerts BOOLEAN NOT NULL DEFAULT FALSE; END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='alert_recipients' AND column_name='project_id')
                THEN ALTER TABLE alert_recipients ADD COLUMN project_id UUID; END IF;
            END $$;
        """))

        # migration 0022: notification_queue entity context columns
        conn.execute(_t("""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='notification_queue' AND column_name='project_id')
                THEN ALTER TABLE notification_queue ADD COLUMN project_id UUID; END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='notification_queue' AND column_name='entity_type')
                THEN ALTER TABLE notification_queue ADD COLUMN entity_type VARCHAR(50); END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='notification_queue' AND column_name='entity_id')
                THEN ALTER TABLE notification_queue ADD COLUMN entity_id UUID; END IF;
            END $$;
        """))

        # record_status_enum: add INVOICED (0018), PARTIALLY_PAID, OVERPAID (0020)
        for _val in ["INVOICED", "PARTIALLY_PAID", "OVERPAID"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE record_status_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))
        # payments.payment_method and payments.lot_id (migration 0020)
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='payments' AND column_name='payment_method')
                THEN ALTER TABLE payments ADD COLUMN payment_method VARCHAR(50);
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='payments' AND column_name='lot_id')
                THEN ALTER TABLE payments ADD COLUMN lot_id UUID;
                END IF;
            END $$;
        """))
        # fuel_logs.log_date must be nullable (migration 0010)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'fuel_logs'
                    AND column_name = 'log_date' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE fuel_logs ALTER COLUMN log_date DROP NOT NULL;
                END IF;
            END $$;
        """))
        # po_email_logs.sent_to must be nullable (migration 0008)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'po_email_logs'
                    AND column_name = 'sent_to' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE po_email_logs ALTER COLUMN sent_to DROP NOT NULL;
                END IF;
            END $$;
        """))
        # purchase_order_items.quantity must be nullable (migration 0007)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'purchase_order_items'
                    AND column_name = 'quantity' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE purchase_order_items ALTER COLUMN quantity DROP NOT NULL;
                END IF;
            END $$;
        """))
        # material_request_items.request_id must be nullable (migration 0006)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'material_request_items'
                    AND column_name = 'request_id' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE material_request_items ALTER COLUMN request_id DROP NOT NULL;
                END IF;
            END $$;
        """))
        # material_request_items.quantity_requested must be nullable (migration 0006)
        conn.execute(_t("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'material_request_items'
                    AND column_name = 'quantity_requested' AND is_nullable = 'NO'
                ) THEN
                    ALTER TABLE material_request_items ALTER COLUMN quantity_requested DROP NOT NULL;
                END IF;
            END $$;
        """))
        # migration 0015: stock_ledger.site_id and usage_logs.site_id must be nullable
        # (project-level warehouse entries have site_id=NULL)
        for _tbl in ["stock_ledger", "usage_logs"]:
            conn.execute(_t(f"""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = '{_tbl}'
                        AND column_name = 'site_id' AND is_nullable = 'NO'
                    ) THEN
                        ALTER TABLE {_tbl} ALTER COLUMN site_id DROP NOT NULL;
                    END IF;
                END $$;
            """))

        # migration 0017: milestone completion fields on project_stage_status
        conn.execute(_t("""
            DO $$
            BEGIN
                ALTER TYPE stage_status_enum ADD VALUE IF NOT EXISTS 'BLOCKED';
            EXCEPTION WHEN others THEN NULL;
            END$$;
        """))
        for _col, _type in [
            ("completion_notes",  "TEXT"),
            ("completed_by_name", "VARCHAR(255)"),
            ("blocked_reason",    "TEXT"),
        ]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_name='project_stage_status'
                        AND column_name='{_col}')
                    THEN ALTER TABLE project_stage_status ADD COLUMN {_col} {_type};
                    END IF;
                END $$;
            """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='project_stage_status'
                    AND column_name='progress_pct')
                THEN ALTER TABLE project_stage_status
                    ADD COLUMN progress_pct SMALLINT NOT NULL DEFAULT 0;
                END IF;
            END $$;
        """))

        # migration 0016: lot_types table + new columns on lots and boq_items
        # create_all creates the table (from ORM), but guard existing DBs
        conn.execute(_t("""
            DO $$
            BEGIN
                -- lots.lot_type_id
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'lots' AND column_name = 'lot_type_id'
                ) THEN
                    ALTER TABLE lots ADD COLUMN lot_type_id UUID;
                    -- FK added conditionally below
                END IF;

                -- lots.boq_customized_at
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'lots' AND column_name = 'boq_customized_at'
                ) THEN
                    ALTER TABLE lots ADD COLUMN boq_customized_at TIMESTAMPTZ;
                END IF;

                -- boq_items.generated_from_lot_type_id
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'boq_items'
                    AND column_name = 'generated_from_lot_type_id'
                ) THEN
                    ALTER TABLE boq_items ADD COLUMN generated_from_lot_type_id UUID;
                END IF;
            END $$;
        """))

        # migration 0024: performance indexes (CREATE INDEX IF NOT EXISTS is safe on existing DB)
        for _idx_sql in [
            "CREATE INDEX IF NOT EXISTS ix_stock_ledger_site_id ON stock_ledger(site_id)",
            "CREATE INDEX IF NOT EXISTS ix_stock_ledger_movement_date ON stock_ledger(movement_date)",
            "CREATE INDEX IF NOT EXISTS ix_stock_ledger_lot_item ON stock_ledger(lot_id, item_id)",
            "CREATE INDEX IF NOT EXISTS ix_system_alerts_project_status_type ON system_alerts(project_id, status, alert_type)",
            "CREATE INDEX IF NOT EXISTS ix_notification_queue_status_next_attempt ON notification_queue(status, next_attempt_at)",
        ]:
            try:
                conn.execute(_t(_idx_sql))
            except Exception:
                pass

        # migration 0025: data consistency partial unique indexes
        for _idx_sql in [
            """CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_supplier_invoice_number
               ON invoices(supplier_id, invoice_number)
               WHERE supplier_id IS NOT NULL AND invoice_number IS NOT NULL""",
            """CREATE UNIQUE INDEX IF NOT EXISTS uq_payments_project_reference
               ON payments(project_id, payment_reference)
               WHERE payment_reference IS NOT NULL""",
            """CREATE UNIQUE INDEX IF NOT EXISTS uq_notification_queue_provider_message_id
               ON notification_queue(provider_message_id)
               WHERE provider_message_id IS NOT NULL""",
        ]:
            try:
                conn.execute(_t(_idx_sql))
            except Exception:
                pass

    # migration 0026 — separate connection to avoid inheriting any aborted
    # transaction state from the try/except blocks above
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='project_stage_status'
                    AND column_name='planned_completion_date')
                THEN ALTER TABLE project_stage_status ADD COLUMN planned_completion_date DATE;
                END IF;
            END $$;
        """))

    # migration 0027 — attachment enhancements: caption, uploaded_role, 4 new type enum values
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='attachments' AND column_name='caption')
                THEN ALTER TABLE attachments ADD COLUMN caption VARCHAR(500);
                END IF;
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='attachments' AND column_name='uploaded_role')
                THEN ALTER TABLE attachments ADD COLUMN uploaded_role VARCHAR(50);
                END IF;
            END $$;
        """))
        for _val in ["BEFORE_PHOTO", "COMPLETION_PHOTO", "ISSUE_PHOTO", "DELIVERY_EVIDENCE"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE attachment_type_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))

    # migration 0031: stock_ledger.project_id nullable
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name='stock_ledger'
                    AND column_name='project_id' AND is_nullable='NO'
                ) THEN
                    ALTER TABLE stock_ledger ALTER COLUMN project_id DROP NOT NULL;
                END IF;
            END $$;
        """))

    # migration 0032: notification_queue.is_test
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='notification_queue' AND column_name='is_test')
                THEN ALTER TABLE notification_queue ADD COLUMN is_test BOOLEAN NOT NULL DEFAULT FALSE;
                END IF;
            END $$;
        """))

    # migration 0033: users.pin_hash + SITE_MANAGER_VIEW role enum value
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='users' AND column_name='pin_hash')
                THEN ALTER TABLE users ADD COLUMN pin_hash TEXT;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE user_role_enum ADD VALUE IF NOT EXISTS 'SITE_MANAGER_VIEW';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))

    # migration 0034: DELIVERED + READ notification_status_enum values
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE notification_status_enum ADD VALUE IF NOT EXISTS 'DELIVERED';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE notification_status_enum ADD VALUE IF NOT EXISTS 'READ';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))

    # migration 0043: work_done_status_enum + WORK_DONE attachment entity
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                CREATE TYPE work_done_status_enum AS ENUM (
                    'DRAFT', 'SUBMITTED', 'SITE_APPROVED', 'OFFICE_APPROVED', 'PAID', 'REJECTED'
                );
            EXCEPTION WHEN duplicate_object THEN NULL;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                ALTER TYPE attachment_entity_enum ADD VALUE IF NOT EXISTS 'WORK_DONE';
            EXCEPTION WHEN others THEN NULL;
            END $$;
        """))

    # migration 0046: pipeline fields on mr_quotes
    with engine.begin() as conn:
        for _col, _type in [
            ("source",           "VARCHAR(20) NOT NULL DEFAULT 'MANUAL'"),
            ("status",           "VARCHAR(20) NOT NULL DEFAULT 'PENDING'"),
            ("boq_unit_price",   "NUMERIC(14,2)"),
            ("rejection_reason", "TEXT"),
            ("rejected_at",      "TIMESTAMPTZ"),
            ("approved_at",      "TIMESTAMPTZ"),
        ]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_name='mr_quotes' AND column_name='{_col}')
                    THEN ALTER TABLE mr_quotes ADD COLUMN {_col} {_type}; END IF;
                END $$;
            """))

    # migration 0068: progress claim, programme, weekly plan alert+entity enum values
    with engine.begin() as conn:
        for _val in ["CLAIM_READY_FOR_PRICING", "CLAIM_APPROVED", "WEEKLY_PLAN_DUE"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE alert_type_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))
        for _val in ["PROGRESS_CLAIM", "PROGRAMME_ACTIVITY", "WEEKLY_PLAN"]:
            conn.execute(_t(f"""
                DO $$ BEGIN
                    ALTER TYPE attachment_entity_enum ADD VALUE IF NOT EXISTS '{_val}';
                EXCEPTION WHEN others THEN NULL;
                END $$;
            """))

    # migration 0071: procurement_category on material_requests
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='material_requests' AND column_name='procurement_category')
                THEN ALTER TABLE material_requests
                    ADD COLUMN procurement_category VARCHAR(20) NOT NULL DEFAULT 'MATERIAL';
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'ck_material_requests_procurement_category')
                THEN ALTER TABLE material_requests
                    ADD CONSTRAINT ck_material_requests_procurement_category
                    CHECK (procurement_category IN ('MATERIAL', 'FUEL'));
                END IF;
            END $$;
        """))

    # migration 0072: procurement hand-off + corrected variance model on fuel_deliveries
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_deliveries' AND column_name='procurement_delivery_item_id')
                THEN ALTER TABLE fuel_deliveries ADD COLUMN procurement_delivery_item_id UUID NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_deliveries' AND column_name='supplier_variance_litres')
                THEN ALTER TABLE fuel_deliveries ADD COLUMN supplier_variance_litres NUMERIC(12, 2) NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_deliveries' AND column_name='meter_variance_litres')
                THEN ALTER TABLE fuel_deliveries ADD COLUMN meter_variance_litres NUMERIC(12, 2) NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'fk_fuel_deliveries_procurement_delivery_item')
                THEN ALTER TABLE fuel_deliveries ADD CONSTRAINT fk_fuel_deliveries_procurement_delivery_item
                    FOREIGN KEY (procurement_delivery_item_id) REFERENCES delivery_items(id) ON DELETE SET NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'uq_fuel_deliveries_procurement_delivery_item')
                THEN ALTER TABLE fuel_deliveries ADD CONSTRAINT uq_fuel_deliveries_procurement_delivery_item
                    UNIQUE (procurement_delivery_item_id);
                END IF;
            END $$;
        """))

    # migration 0073: manual emergency receipt distinction on fuel_deliveries
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_deliveries' AND column_name='is_manual_emergency')
                THEN ALTER TABLE fuel_deliveries ADD COLUMN is_manual_emergency BOOLEAN NOT NULL DEFAULT FALSE;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_deliveries' AND column_name='emergency_reason')
                THEN ALTER TABLE fuel_deliveries ADD COLUMN emergency_reason TEXT NULL;
                END IF;
            END $$;
        """))

    # migration 0074: trustworthy stock cutover on fuel_storage_locations
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_storage_locations' AND column_name='cutover_confirmed_at')
                THEN ALTER TABLE fuel_storage_locations ADD COLUMN cutover_confirmed_at TIMESTAMPTZ NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_storage_locations' AND column_name='cutover_confirmed_by')
                THEN ALTER TABLE fuel_storage_locations ADD COLUMN cutover_confirmed_by UUID NULL;
                END IF;
            END $$;
        """))

    # migration 0075: Fuel cost reporting (fuel_issues.unit_cost/.total_cost)
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_issues' AND column_name='unit_cost')
                THEN ALTER TABLE fuel_issues ADD COLUMN unit_cost NUMERIC(10, 4) NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_issues' AND column_name='total_cost')
                THEN ALTER TABLE fuel_issues ADD COLUMN total_cost NUMERIC(12, 2) NULL;
                END IF;
            END $$;
        """))

    # migration 0082: cost per litre on a fuel stock adjustment.
    # The column, because hmh_test persists between runs so create_all() sees an
    # existing fuel_stock_adjustments and will not widen it. The CHECK, because
    # it lives only in migration DDL (as do ck_fuel_adjustment_nonzero and
    # ck_fuel_adjustment_type) and create_all() never emits it, which would
    # otherwise leave the test database with weaker constraints than production.
    with engine.begin() as conn:
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name='fuel_stock_adjustments' AND column_name='cost_per_litre')
                THEN ALTER TABLE fuel_stock_adjustments ADD COLUMN cost_per_litre NUMERIC(10, 4) NULL;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conname = 'ck_fuel_adjustment_cost_positive')
                THEN ALTER TABLE fuel_stock_adjustments
                    ADD CONSTRAINT ck_fuel_adjustment_cost_positive
                    CHECK (cost_per_litre IS NULL OR cost_per_litre > 0);
                END IF;
            END $$;
        """))

    # migration 0083: invoice-to-delivery links.
    # create_all() builds both tables from the models, but the CHECK
    # constraints live only in the migration — kept out of __table_args__ for
    # the same reason as the fuel ones above — so without this the test
    # database would accept a status, a confidence or an empty allocation that
    # production refuses, and the tests asserting those refusals would pass
    # against weaker rules than the real schema has.
    with engine.begin() as conn:
        for name, table, check in (
            ("ck_invoice_delivery_link_status", "invoice_delivery_links",
             "status IN ('PROPOSED', 'CONFIRMED', 'REJECTED')"),
            ("ck_invoice_delivery_link_confidence", "invoice_delivery_links",
             "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)"),
            ("ck_invoice_delivery_allocation_positive", "invoice_delivery_allocations",
             "(allocated_quantity IS NULL OR allocated_quantity > 0) "
             "AND (allocated_amount IS NULL OR allocated_amount >= 0)"),
            ("ck_invoice_delivery_allocation_not_empty", "invoice_delivery_allocations",
             "allocated_quantity IS NOT NULL OR allocated_amount IS NOT NULL"),
        ):
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}')
                    THEN ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check});
                    END IF;
                END $$;
            """))

    # migration 0084: invoice line items and credit notes.
    # Same reason as the 0083 block above — these CHECKs live only in the
    # migration. Two of them are the difference between a test suite that
    # proves a refusal and one that only proves the Python code happened to
    # agree with it: ck_invoice_item_zero_rated_has_no_vat (a zero-rated line
    # carrying 15% would otherwise reach a VAT return) and
    # ck_invoice_kind_sign (a positive credit note would increase what is
    # owed instead of reducing it).
    with engine.begin() as conn:
        for name, table, check in (
            ("ck_invoice_item_vat_treatment", "invoice_items",
             "vat_treatment IN ('STANDARD', 'ZERO_RATED', 'EXEMPT', 'NON_VATABLE')"),
            ("ck_invoice_item_line_type", "invoice_items",
             "line_type IN ('MATERIAL', 'TRANSPORT', 'FUEL_LEVY', 'DISCOUNT', "
             "'ROUNDING', 'OTHER')"),
            ("ck_invoice_item_source", "invoice_items",
             "source IN ('MANUAL', 'AI_EXTRACTED', 'IMPORTED')"),
            ("ck_invoice_item_quantity_positive", "invoice_items",
             "quantity IS NULL OR quantity > 0"),
            ("ck_invoice_item_unit_price_not_negative", "invoice_items",
             "unit_price_excl_vat IS NULL OR unit_price_excl_vat >= 0"),
            ("ck_invoice_item_discount_not_negative", "invoice_items",
             "(discount_amount IS NULL OR discount_amount >= 0) AND "
             "(discount_percent IS NULL OR (discount_percent >= 0 AND discount_percent <= 100))"),
            ("ck_invoice_item_vat_rate_range", "invoice_items",
             "vat_rate IS NULL OR (vat_rate >= 0 AND vat_rate <= 100)"),
            ("ck_invoice_item_line_number_positive", "invoice_items",
             "line_number > 0"),
            ("ck_invoice_item_confidence_range", "invoice_items",
             "extraction_confidence IS NULL OR "
             "(extraction_confidence >= 0 AND extraction_confidence <= 1)"),
            ("ck_invoice_item_zero_rated_has_no_vat", "invoice_items",
             "vat_treatment = 'STANDARD' OR "
             "((vat_amount IS NULL OR vat_amount = 0) AND (vat_rate IS NULL OR vat_rate = 0))"),
            ("ck_invoice_document_kind", "invoices",
             "document_kind IN ('TAX_INVOICE', 'CREDIT_NOTE')"),
            ("ck_invoice_kind_sign", "invoices",
             "(document_kind = 'TAX_INVOICE' AND total_amount >= 0) OR "
             "(document_kind = 'CREDIT_NOTE' AND total_amount <= 0)"),
        ):
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}')
                    THEN ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check});
                    END IF;
                END $$;
            """))
        # create_all() emits a plain UNIQUE constraint from __table_args__,
        # which treats NULLs as distinct. Production's index is NULLS NOT
        # DISTINCT, so without this swap two header-level allocations against
        # the same delivered line would be accepted here and refused in
        # production — the exact double-allocation the index exists to stop.
        conn.execute(_t("""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM pg_constraint
                           WHERE conname = 'uq_invoice_delivery_allocation_pair'
                             AND contype = 'u')
                THEN ALTER TABLE invoice_delivery_allocations
                     DROP CONSTRAINT uq_invoice_delivery_allocation_pair;
                END IF;
            END $$;
        """))
        conn.execute(_t("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_delivery_allocation_pair
                ON invoice_delivery_allocations (link_id, delivery_item_id, invoice_item_id)
                NULLS NOT DISTINCT
        """))

    # migration 0086: company-scoped access control.
    #
    # ck_users_company_scope lives only in the migration — the model keeps the
    # column a plain VARCHAR, matching how ck_fuel_adjustment_type is handled.
    # Without this block a test could store company_scope = 'EVERYTHING' and
    # pass while production refused it, so a typo in a scope name would ship.
    with engine.begin() as conn:
        # The column itself has to be added here as well. hmh_test persists
        # between runs, and create_all() does not alter a table that already
        # exists — so on every database that predates 0086 the column would
        # simply be absent and the CHECK below would fail to attach.
        conn.execute(_t(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS company_scope "
            "VARCHAR(20) NOT NULL DEFAULT 'ALL_COMPANIES'"
        ))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                               WHERE conname = 'ck_users_company_scope')
                THEN ALTER TABLE users ADD CONSTRAINT ck_users_company_scope
                     CHECK (company_scope IN ('ALL_COMPANIES', 'LISTED_COMPANIES'));
                END IF;
            END $$;
        """))

    # migration 0087: consolidated invoices across several purchase orders.
    #
    # The CHECKs and the NULLS NOT DISTINCT index live only in the migration.
    # uq_ipo_allocation_pair is the one that matters: create_all() emits nothing
    # for it, so without this swap two header-level allocations against the same
    # committed line would be accepted here and refused in production — the
    # double-claim on a commitment that the index exists to stop.
    with engine.begin() as conn:
        for name, table, check in (
            ("ck_ipo_link_status", "invoice_purchase_order_links",
             "status IN ('PROPOSED', 'CONFIRMED', 'REJECTED')"),
            ("ck_ipo_link_confidence", "invoice_purchase_order_links",
             "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)"),
            ("ck_ipo_alloc_quantity_positive", "invoice_po_allocations",
             "quantity IS NULL OR quantity > 0"),
            ("ck_ipo_alloc_amount_sign", "invoice_po_allocations",
             "amount IS NULL OR amount >= 0"),
            ("ck_ipo_alloc_has_a_figure", "invoice_po_allocations",
             "quantity IS NOT NULL OR amount IS NOT NULL"),
        ):
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}')
                    THEN ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check});
                    END IF;
                END $$;
            """))
        conn.execute(_t("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_ipo_allocation_pair
                ON invoice_po_allocations (link_id, po_item_id, invoice_item_id)
                NULLS NOT DISTINCT
        """))

    # migration 0088: credit note allocations.
    #
    # Two reasons this has to be here, both of which have bitten before.
    # create_all() emits no CHECK that lives only in a migration, and it will
    # not ALTER a table that already exists -- and hmh_test persists between
    # runs, so ADD COLUMN IF NOT EXISTS is needed for the two columns 0088
    # puts on `invoices` as well.
    #
    # uq_cna_target is the one that matters most: without the NULLS NOT
    # DISTINCT index, two header-level allocations of the same credit to the
    # same invoice would both be accepted here and refused in production,
    # which is exactly the double-credit the index exists to stop.
    with engine.begin() as conn:
        conn.execute(_t("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS credit_reason VARCHAR(20)"))
        conn.execute(_t(
            "ALTER TABLE invoices ADD COLUMN IF NOT EXISTS involves_stock_return "
            "BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        for name, table, check in (
            ("ck_cna_amount_positive", "credit_note_allocations", "amount > 0"),
            ("ck_cna_not_self", "credit_note_allocations",
             "credit_note_id <> invoice_id"),
            ("ck_invoice_credit_reason", "invoices",
             "credit_reason IS NULL OR credit_reason IN ('RETURN', "
             "'PRICE_ADJUSTMENT', 'DAMAGED', 'SHORT_DELIVERY', 'OVERCHARGE', 'OTHER')"),
            ("ck_invoice_credit_reason_kind", "invoices",
             "credit_reason IS NULL OR document_kind = 'CREDIT_NOTE'"),
        ):
            conn.execute(_t(f"""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}')
                    THEN ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check});
                    END IF;
                END $$;
            """))
        conn.execute(_t("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_cna_target
                ON credit_note_allocations (credit_note_id, invoice_id, invoice_item_id)
                NULLS NOT DISTINCT
        """))

    # migration 0089: a purchase order settled without an invoice.
    #
    # hmh_test persists between runs, so create_all() will not add the three
    # columns to a purchase_orders table that already exists -- and it never
    # emits a CHECK that lives only in migration DDL, which is the whole of
    # ck_po_invoice_skip_coherent. Without this block the skip reads as
    # "column does not exist" here and works in production, or worse passes
    # here while production refuses the row.
    with engine.begin() as conn:
        conn.execute(_t("""
            ALTER TABLE purchase_orders
                ADD COLUMN IF NOT EXISTS invoice_skipped_at  TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS invoice_skipped_by  UUID
                                         REFERENCES users(id) ON DELETE SET NULL,
                ADD COLUMN IF NOT EXISTS invoice_skip_reason TEXT
        """))
        conn.execute(_t("""
            DO $$ BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                     WHERE conname = 'ck_po_invoice_skip_coherent'
                ) THEN
                    ALTER TABLE purchase_orders
                        ADD CONSTRAINT ck_po_invoice_skip_coherent CHECK (
                            invoice_skipped_at IS NOT NULL
                            OR (invoice_skipped_by IS NULL
                                AND invoice_skip_reason IS NULL)
                        );
                END IF;
            END $$;
        """))

    # migration 0076: partial unique index on live AI import jobs.
    # create_all() cannot express a WHERE-filtered unique index, so add it
    # here; without it the duplicate-concurrent-job guard is untested.
    with engine.begin() as conn:
        conn.execute(_t("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_import_jobs_active
            ON ai_import_jobs (document_id, job_type)
            WHERE status IN ('PENDING', 'RUNNING')
        """))

    yield


@pytest.fixture()
def db():
    """Yield a DB session that is rolled back after each test."""
    connection = engine.connect()
    transaction = connection.begin()
    # create_savepoint makes commit/rollback inside application code behave as it
    # does in production: a commit survives a later rollback. The default mode
    # rolls the whole fixture transaction back, which hides real bugs and
    # invents fake ones.
    session = Session(bind=connection, join_transaction_mode="create_savepoint")

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture()
def client(db):
    """Return a TestClient that uses the rolled-back test session."""
    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


# ── Factory helpers ────────────────────────────────────────────────────────────

def _now():
    return datetime.now(timezone.utc)


def make_user(db: Session, email: str = None, role: str = "OFFICE_USER", password: str = "Test@1234") -> dict:
    from app.models.user import User
    from app.models.enums import UserRole
    email = email or f"test_{uuid.uuid4().hex[:8]}@test.com"
    u = User(
        full_name="Test User",
        email=email,
        password_hash=hash_password(password),
        role=UserRole(role),
        is_active=True,
        must_reset_password=False,
        created_at=_now(), updated_at=_now(),
    )
    db.add(u)
    db.flush()
    return {"id": str(u.id), "email": email, "password": password, "role": role}


def make_project(db: Session, owner_id: str) -> dict:
    from app.models.project import Project
    from app.models.enums import ProjectStatus
    code = f"TST-{uuid.uuid4().hex[:6].upper()}"
    p = Project(
        name=f"Test Project {code}",
        code=code,
        status=ProjectStatus.ACTIVE,
        created_by=uuid.UUID(owner_id),
        created_at=_now(), updated_at=_now(),
    )
    db.add(p)
    db.flush()
    return {"id": str(p.id), "code": code}


def make_site(db: Session, project_id: str, name: str = "Test Site") -> dict:
    from app.models.site import Site
    s = Site(
        project_id=uuid.UUID(project_id),
        name=name,
        site_type="construction_site",
        is_active=True,
        created_at=_now(), updated_at=_now(),
    )
    db.add(s)
    db.flush()
    return {"id": str(s.id), "name": name}


def make_lot(db: Session, project_id: str, site_id, lot_number: str = "1") -> dict:
    """site_id may be None for freestanding lots."""
    from app.models.lot import Lot
    from app.models.enums import LotStatus
    l = Lot(
        project_id=uuid.UUID(project_id),
        site_id=uuid.UUID(site_id) if site_id else None,
        lot_number=lot_number,
        status=LotStatus.IN_PROGRESS,
        created_at=_now(), updated_at=_now(),
    )
    db.add(l)
    db.flush()
    return {"id": str(l.id), "lot_number": lot_number, "site_id": site_id}


def make_item(db: Session, name: str = "Test Cement", unit: str = "bag", item_type: str = "MATERIAL") -> dict:
    from app.models.item import Item
    from app.models.enums import ItemType
    normalized = name.lower().replace(" ", "_")
    # Avoid unique constraint on normalized_name
    normalized = f"{normalized}_{uuid.uuid4().hex[:4]}"
    it = Item(
        name=name,
        normalized_name=normalized,
        default_unit=unit,
        item_type=ItemType(item_type),
        is_active=True,
        created_at=_now(), updated_at=_now(),
    )
    db.add(it)
    db.flush()
    return {"id": str(it.id), "name": name, "unit": unit}


def make_boq_item(db: Session, project_id: str, lot_id: str, item_id: str,
                  qty: float = 10.0, rate: float = 300.0) -> dict:
    """Create a BOQ allocation for a lot without triggering the GENERATED column."""
    from sqlalchemy import insert
    from app.models.boq import BOQHeader, BOQSection, BOQItem
    from app.models.enums import BoqStatus

    # Header
    h = BOQHeader(
        project_id=uuid.UUID(project_id),
        version_name="Test BOQ",
        source_type="test",
        status=BoqStatus.ACTIVE,
        is_active_version=True,
        is_template=False,
        uploaded_by=None,
        uploaded_at=_now(),
    )
    db.add(h)
    db.flush()

    # Section
    s = BOQSection(
        boq_header_id=h.id,
        section_name="Test Section",
        sequence_order=1,
        created_at=_now(), updated_at=_now(),
    )
    db.add(s)
    db.flush()

    # Item — core INSERT to skip GENERATED column
    item_id_obj = uuid.uuid4()
    db.execute(
        insert(BOQItem).values(
            id=item_id_obj,
            boq_section_id=s.id,
            project_id=uuid.UUID(project_id),
            lot_id=uuid.UUID(lot_id),
            item_id=uuid.UUID(item_id),
            raw_description="Test Item",
            item_type="MATERIAL",
            unit="bag",
            planned_quantity=qty,
            planned_rate=rate,
            sort_order=1,
            is_active=True,
            created_at=_now(),
            updated_at=_now(),
        )
    )
    db.flush()
    return {"boq_item_id": str(item_id_obj), "header_id": str(h.id), "section_id": str(s.id)}


_SUPPLIER_EMAIL_UNSET = object()  # sentinel: generate random email when not provided

def make_supplier(db: Session, name: str = None, email=_SUPPLIER_EMAIL_UNSET) -> dict:
    from app.models.supplier import Supplier
    name = name or f"Test Supplier {uuid.uuid4().hex[:6]}"
    if email is _SUPPLIER_EMAIL_UNSET:
        email = f"supplier_{uuid.uuid4().hex[:6]}@test.com"
    # email=None means "store no email"
    s = Supplier(
        name=name,
        email=email,
        is_active=True,
        created_at=_now(), updated_at=_now(),
    )
    db.add(s)
    db.flush()
    return {"id": str(s.id), "name": name, "email": email}


def make_stock(db: Session, project_id: str, site_id, item_id: str,
               qty: float = 100.0, lot_id: str = None) -> None:
    """Add opening balance to stock ledger.

    site_id may be None for project-level (warehouse) entries.
    """
    from app.models.stock import StockLedger
    from app.models.enums import MovementType
    db.add(StockLedger(
        project_id=uuid.UUID(project_id),
        site_id=uuid.UUID(site_id) if site_id else None,
        lot_id=uuid.UUID(lot_id) if lot_id else None,
        item_id=uuid.UUID(item_id),
        movement_type=MovementType.OPENING_BALANCE,
        reference_type="test_opening",
        quantity_in=qty,
        quantity_out=0,
        unit="bag",
        movement_date=_now(),
        entered_by=None,
        created_at=_now(),
    ))
    db.flush()


def make_user_project_access(
    db: Session,
    user_id: str,
    project_id: str,
    can_view: bool = True,
    can_edit: bool = True,
    can_approve: bool = True,
) -> None:
    """Grant a non-OWNER user explicit access to a project.

    Required for any test that uses a non-OWNER user to access project-scoped
    resources.  OWNER role bypasses the check automatically; all other roles
    need a UserProjectAccess record.
    """
    from app.models.access import UserProjectAccess
    db.add(UserProjectAccess(
        user_id=uuid.UUID(user_id),
        project_id=uuid.UUID(project_id),
        can_view=can_view,
        can_edit=can_edit,
        can_approve=can_approve,
        created_at=_now(),
    ))
    db.flush()


def login(client: TestClient, email: str, password: str) -> str:
    """Return bearer token."""
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, f"Login failed: {r.text}"
    return r.json()["access_token"]


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}

