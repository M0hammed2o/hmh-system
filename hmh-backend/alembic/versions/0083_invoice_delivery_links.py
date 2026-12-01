"""Link a supplier invoice to the delivery notes it covers.

Nothing in the system could say "this invoice is for that delivery".

Every existing match is anchored on a purchase order:
procurement_matching_service matches invoice->PO and delivery->PO, and
ai_import_matching_service's match_existing_invoice and
match_existing_delivery look for a record with the same reference in order
to refuse a duplicate — their docstrings say so in as many words ("this is
the duplicate-invoice signal, not a relationship to build").

That leaves externally procured material with no reconciliation at all. The
client buys outside the system, the paperwork arrives afterwards in no
particular order, and there is no purchase order for either document to hang
off. invoices.purchase_order_id and deliveries.purchase_order_id are both
nullable, so both records can already exist on their own; they simply could
never be connected to each other.

invoice_matching_results.delivery_id looks like it was meant for this. It is
read once, in build_proof_pack, and written nowhere in the codebase. It is
also one row per invoice, so it could not have expressed what follows.

Two tables, not a column:

  A column on invoices would permit one delivery per invoice. Real supplier
  behaviour is many-to-many in both directions — a monthly consolidated
  invoice covers a dozen delivery notes, and one bulk delivery note is split
  across several invoices when material is allocated to different projects.
  A join table is the only shape that holds both.

  The allocation table carries the line detail. Document-level matching
  answers "are these two related", which is not the question anyone actually
  has; the question is "which of the delivered lines has this invoice paid
  for", and with partial deliveries and split allocations that is a per-line
  quantity, not a flag.

Allocations reference delivery_items because deliveries have lines and
supplier invoices do not — invoices are a header with a total (see
app/models/invoice.py). That asymmetry is real and is not papered over here:
allocated_amount is what this invoice is claimed to cover of that delivered
line, which is a judgement recorded by whoever reconciled it, not an
extracted invoice line masquerading as one.

A rejected proposal is kept rather than deleted. Deleting it would let the
matcher propose the same wrong pair again on the next run, and the person
who rejected it would have to reject it forever.

status is VARCHAR with a CHECK rather than a PostgreSQL enum, matching
ck_fuel_adjustment_type: adding a value later is then an ordinary migration
instead of an ALTER TYPE that cannot run inside a transaction.

Revision ID: 0083
Revises: 0082
Create Date: 2026-12-01
"""

from alembic import op
from sqlalchemy import text

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS invoice_delivery_links (
            id              UUID PRIMARY KEY,
            -- Denormalised from the invoice so that every listing query can
            -- filter on the project without joining two documents first, and
            -- so project isolation is enforceable on this table directly.
            project_id      UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            invoice_id      UUID NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            delivery_id     UUID NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
            status          VARCHAR(20) NOT NULL DEFAULT 'PROPOSED',
            -- NULL for a link a person made by hand: there is no model
            -- confidence in a human decision, and 1.0 would claim one.
            confidence      NUMERIC(4, 3) NULL,
            method          VARCHAR(40) NOT NULL,
            -- The signals behind the score, in the words shown to the
            -- reviewer. A proposal nobody can check is not reviewable.
            rationale       JSONB NULL,
            created_by      UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            decided_by      UUID NULL REFERENCES users(id) ON DELETE SET NULL,
            decided_at      TIMESTAMPTZ NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))

    # One row per pair, whatever its state. Without this a re-run of the
    # matcher would stack a second PROPOSED row beside a CONFIRMED one and
    # the coverage sums below would double-count.
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_delivery_link_pair
            ON invoice_delivery_links (invoice_id, delivery_id)
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoice_delivery_link_delivery
            ON invoice_delivery_links (delivery_id)
    """))
    # Drives both "unmatched invoices" and "suggested matches" screens.
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_invoice_delivery_link_project_status
            ON invoice_delivery_links (project_id, status)
    """))
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_delivery_link_status'
            ) THEN
                ALTER TABLE invoice_delivery_links
                    ADD CONSTRAINT ck_invoice_delivery_link_status
                    CHECK (status IN ('PROPOSED', 'CONFIRMED', 'REJECTED'));
            END IF;
        END $$;
    """))
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_delivery_link_confidence'
            ) THEN
                ALTER TABLE invoice_delivery_links
                    ADD CONSTRAINT ck_invoice_delivery_link_confidence
                    CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1));
            END IF;
        END $$;
    """))

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS invoice_delivery_allocations (
            id                  UUID PRIMARY KEY,
            link_id             UUID NOT NULL
                                REFERENCES invoice_delivery_links(id) ON DELETE CASCADE,
            delivery_item_id    UUID NOT NULL
                                REFERENCES delivery_items(id) ON DELETE CASCADE,
            -- How much of that delivered line this invoice covers. Both are
            -- nullable because a reconciler may know the quantity without the
            -- money, or the money without a clean per-line split.
            allocated_quantity  NUMERIC(14, 3) NULL,
            allocated_amount    NUMERIC(14, 2) NULL,
            notes               TEXT NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_invoice_delivery_allocation_line
            ON invoice_delivery_allocations (link_id, delivery_item_id)
    """))
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_delivery_allocation_positive'
            ) THEN
                ALTER TABLE invoice_delivery_allocations
                    ADD CONSTRAINT ck_invoice_delivery_allocation_positive
                    CHECK (
                        (allocated_quantity IS NULL OR allocated_quantity > 0)
                        AND (allocated_amount IS NULL OR allocated_amount >= 0)
                    );
            END IF;
        END $$;
    """))
    # An allocation that says nothing is not a record of anything, and it
    # would be counted as a line "covered" by the coverage query below.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_delivery_allocation_not_empty'
            ) THEN
                ALTER TABLE invoice_delivery_allocations
                    ADD CONSTRAINT ck_invoice_delivery_allocation_not_empty
                    CHECK (allocated_quantity IS NOT NULL OR allocated_amount IS NOT NULL);
            END IF;
        END $$;
    """))


def downgrade() -> None:
    conn = op.get_bind()
    # Allocations first: they are the child side of the foreign key.
    conn.execute(text("DROP TABLE IF EXISTS invoice_delivery_allocations"))
    conn.execute(text("DROP TABLE IF EXISTS invoice_delivery_links"))
