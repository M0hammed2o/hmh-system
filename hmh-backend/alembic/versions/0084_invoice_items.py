"""Give supplier invoices line items, and credit notes somewhere to live.

Until now an Invoice was a header and a total. app/models/invoice.py has no
child table, so "which materials did we pay for on this invoice" could only
ever be answered from the delivery note beside it. Migration 0083 said so in
its own docstring and anchored its allocations on delivery_items for exactly
that reason.

That asymmetry is what this migration removes.

Three changes, in order of how much they can break:

1. invoice_items -- new table, so nothing can break. Every column is
   nullable except the ones a line is meaningless without (invoice, line
   number, description). A supplier line routinely has no stock code, no
   unit and no quantity: "Transport", "Fuel levy", "Discount" and
   "Rounding" are all real invoice lines with nothing but an amount.

2. invoices.document_kind -- defaults to 'TAX_INVOICE', so every existing
   row keeps its present meaning and every existing query keeps its present
   answer. A credit note is recorded as an invoice of kind CREDIT_NOTE with
   a negative total, which is what makes supplier balances and project
   spend net correctly without a second ledger: every consumer of
   invoices.total_amount already sums the column (dashboard_service,
   suppliers.py, po_service, procurement_analytics_service), so a negative
   row nets in all of them at once. A parallel credit_notes table would
   have had to be added to each of those sums by hand, and whichever one
   was missed would overstate what is owed.

3. invoice_delivery_allocations.invoice_item_id -- nullable, so the rows
   written by 0083 stay valid and keep meaning what they meant: an
   allocation of the whole invoice against a delivered line. With the
   column set, the same row means a specific invoice line against a
   specific delivered line, which is the line-to-line reconciliation 0083
   could not express.

The header stays authoritative. Nothing here recomputes
invoices.total_amount from the lines, and nothing back-fills lines for
historical invoices -- there is no source for them, and inventing them would
put fabricated figures into financial reports. invoice_item_service reports
the difference between the two and refuses to resolve it silently.

Money is NUMERIC, never float: NUMERIC(14,4) for a unit price, because
suppliers quote four decimals on small components, and NUMERIC(14,2) for a
line total, matching invoices.total_amount so a sum of lines can be compared
with the header without an implicit cast.

VARCHAR + CHECK rather than a PostgreSQL enum, matching 0083 and
ck_fuel_adjustment_type: extending the value set is then an ordinary
migration instead of an ALTER TYPE that cannot run in a transaction.

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-01
"""

from alembic import op
from sqlalchemy import text

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None


VAT_TREATMENTS = ("STANDARD", "ZERO_RATED", "EXEMPT", "NON_VATABLE")
LINE_TYPES = ("MATERIAL", "TRANSPORT", "FUEL_LEVY", "DISCOUNT", "ROUNDING", "OTHER")
LINE_SOURCES = ("MANUAL", "AI_EXTRACTED", "IMPORTED")
DOCUMENT_KINDS = ("TAX_INVOICE", "CREDIT_NOTE")


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join("'" + v + "'" for v in values)


def upgrade() -> None:
    conn = op.get_bind()

    # -- 1. invoice_items ----------------------------------------------------
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS invoice_items (
            id                  UUID PRIMARY KEY,
            invoice_id          UUID NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            line_number         INTEGER NOT NULL,

            -- What the supplier printed, kept verbatim. The normalised form is
            -- a separate column so a correction never destroys the original.
            supplier_product_code  VARCHAR(100),
            description            TEXT NOT NULL,
            normalised_description TEXT,
            item_id             UUID REFERENCES items(id) ON DELETE SET NULL,

            quantity            NUMERIC(14, 3),
            unit                VARCHAR(50),
            unit_price_excl_vat NUMERIC(14, 4),
            discount_amount     NUMERIC(14, 2),
            discount_percent    NUMERIC(6, 3),

            vat_treatment       VARCHAR(20) NOT NULL DEFAULT 'STANDARD',
            vat_rate            NUMERIC(5, 2),
            vat_amount          NUMERIC(14, 2),
            line_total_excl_vat NUMERIC(14, 2),
            line_total_incl_vat NUMERIC(14, 2),
            line_type           VARCHAR(20) NOT NULL DEFAULT 'MATERIAL',

            -- Allocation. project_id is nullable: an unallocated line belongs
            -- to the invoice's project by inheritance, and forcing a value
            -- here would make the inherited case indistinguishable from a
            -- deliberate split.
            project_id          UUID REFERENCES projects(id) ON DELETE SET NULL,
            site_id             UUID REFERENCES sites(id) ON DELETE SET NULL,
            boq_item_id         UUID REFERENCES boq_items(id) ON DELETE SET NULL,

            source_document_id  UUID REFERENCES ai_import_documents(id) ON DELETE SET NULL,
            extraction_confidence NUMERIC(4, 3),
            source              VARCHAR(20) NOT NULL DEFAULT 'MANUAL',

            notes               TEXT,
            created_by          UUID REFERENCES users(id) ON DELETE SET NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoice_items_invoice_id
            ON invoice_items (invoice_id)
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoice_items_item_id
            ON invoice_items (item_id)
    """))
    # Line numbers identify a line to a human reading the paper document, so
    # two lines cannot share one.
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_item_line_number
            ON invoice_items (invoice_id, line_number)
    """))

    checks = {
        "ck_invoice_item_vat_treatment":
            "vat_treatment IN (" + _quoted(VAT_TREATMENTS) + ")",
        "ck_invoice_item_line_type":
            "line_type IN (" + _quoted(LINE_TYPES) + ")",
        "ck_invoice_item_source":
            "source IN (" + _quoted(LINE_SOURCES) + ")",
        # A quantity of zero on a material line is not a line; a negative one
        # is a return, which belongs on a credit note, not inside a tax
        # invoice where it would silently reduce the invoiced quantity.
        "ck_invoice_item_quantity_positive":
            "quantity IS NULL OR quantity > 0",
        "ck_invoice_item_unit_price_not_negative":
            "unit_price_excl_vat IS NULL OR unit_price_excl_vat >= 0",
        # A discount line's own total is negative, so only the discount
        # fields are constrained here, never the line total.
        "ck_invoice_item_discount_not_negative":
            "(discount_amount IS NULL OR discount_amount >= 0)"
            " AND (discount_percent IS NULL OR (discount_percent >= 0 AND discount_percent <= 100))",
        "ck_invoice_item_vat_rate_range":
            "vat_rate IS NULL OR (vat_rate >= 0 AND vat_rate <= 100)",
        "ck_invoice_item_line_number_positive":
            "line_number > 0",
        "ck_invoice_item_confidence_range":
            "extraction_confidence IS NULL"
            " OR (extraction_confidence >= 0 AND extraction_confidence <= 1)",
        # Zero-rated and exempt lines carry no VAT. A rate printed beside
        # them is a transcription error, and letting it through is how a
        # zero-rated line ends up adding 15% to a VAT return.
        "ck_invoice_item_zero_rated_has_no_vat":
            "vat_treatment = 'STANDARD'"
            " OR ((vat_amount IS NULL OR vat_amount = 0)"
            "     AND (vat_rate IS NULL OR vat_rate = 0))",
    }
    for name, expression in checks.items():
        conn.execute(text(
            "DO $$ BEGIN"
            "    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '" + name + "') THEN"
            "        ALTER TABLE invoice_items"
            "            ADD CONSTRAINT " + name + " CHECK (" + expression + ");"
            "    END IF;"
            " END $$;"
        ))

    # -- 2. invoices.document_kind -------------------------------------------
    conn.execute(text("""
        ALTER TABLE invoices
            ADD COLUMN IF NOT EXISTS document_kind VARCHAR(20) NOT NULL DEFAULT 'TAX_INVOICE'
    """))
    conn.execute(text(
        "DO $$ BEGIN"
        "    IF NOT EXISTS (SELECT 1 FROM pg_constraint"
        "                   WHERE conname = 'ck_invoice_document_kind') THEN"
        "        ALTER TABLE invoices"
        "            ADD CONSTRAINT ck_invoice_document_kind"
        "            CHECK (document_kind IN (" + _quoted(DOCUMENT_KINDS) + "));"
        "    END IF;"
        " END $$;"
    ))
    # A credit note that credits a specific invoice. Nullable: a supplier
    # routinely issues one against the account rather than a document.
    conn.execute(text("""
        ALTER TABLE invoices
            ADD COLUMN IF NOT EXISTS credits_invoice_id UUID
                REFERENCES invoices(id) ON DELETE SET NULL
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoices_credits_invoice_id
            ON invoices (credits_invoice_id)
    """))
    # The sign of the total is what makes a credit note net correctly in the
    # sums that already exist. Enforcing it here means no later code path can
    # write a positive credit note that quietly increases what is owed.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_kind_sign') THEN
                ALTER TABLE invoices
                    ADD CONSTRAINT ck_invoice_kind_sign
                    CHECK (
                        (document_kind = 'TAX_INVOICE' AND total_amount >= 0)
                        OR (document_kind = 'CREDIT_NOTE' AND total_amount <= 0)
                    );
            END IF;
        END $$;
    """))

    # -- 3. Line-level allocation --------------------------------------------
    conn.execute(text("""
        ALTER TABLE invoice_delivery_allocations
            ADD COLUMN IF NOT EXISTS invoice_item_id UUID
                REFERENCES invoice_items(id) ON DELETE CASCADE
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoice_delivery_allocations_invoice_item
            ON invoice_delivery_allocations (invoice_item_id)
    """))
    # 0083's unique index was (link_id, delivery_item_id): one allocation per
    # delivered line per link. Line-to-line matching needs several -- one
    # invoice line can cover part of a delivered line while another covers
    # the rest. The replacement keys on the invoice line as well.
    #
    # NULLS NOT DISTINCT is what preserves 0083's guarantee for header-level
    # rows: without it, two rows with a NULL invoice_item_id would both be
    # permitted and the same delivered line could be allocated twice over.
    conn.execute(text("DROP INDEX IF EXISTS uq_invoice_delivery_allocation_line"))
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_delivery_allocation_pair
            ON invoice_delivery_allocations (link_id, delivery_item_id, invoice_item_id)
            NULLS NOT DISTINCT
    """))


def downgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("DROP INDEX IF EXISTS uq_invoice_delivery_allocation_pair"))
    conn.execute(text("DROP INDEX IF EXISTS ix_invoice_delivery_allocations_invoice_item"))
    conn.execute(text("""
        ALTER TABLE invoice_delivery_allocations DROP COLUMN IF EXISTS invoice_item_id
    """))
    # Restore 0083's index so a downgrade leaves that migration's guarantee
    # intact rather than a table with no uniqueness at all.
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_delivery_allocation_line
            ON invoice_delivery_allocations (link_id, delivery_item_id)
    """))

    for name in ("ck_invoice_kind_sign", "ck_invoice_document_kind"):
        conn.execute(text("ALTER TABLE invoices DROP CONSTRAINT IF EXISTS " + name))
    conn.execute(text("DROP INDEX IF EXISTS ix_invoices_credits_invoice_id"))
    conn.execute(text("ALTER TABLE invoices DROP COLUMN IF EXISTS credits_invoice_id"))
    conn.execute(text("ALTER TABLE invoices DROP COLUMN IF EXISTS document_kind"))

    conn.execute(text("DROP TABLE IF EXISTS invoice_items"))
