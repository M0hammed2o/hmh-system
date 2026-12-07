"""Step 6: let a purchase order be settled without an invoice.

Revision ID: 0089
Revises: 0088
Create Date: 2026-12-07

What was wrong
--------------
The seven-step pipeline offered no action whatsoever on step 6. Step 5 sends
the purchase order; step 6 renders the invoice once one exists and renders
nothing at all when one does not, which is precisely the state every request
is in when it arrives there. So a request that reached "Invoice Received" had
no way forward from the screen that was telling it to go forward.

Reported from the pipeline for MR-86D34CE5-0003 (Fuel Up, PO-86D34CE5-0003,
R7 867.50), sitting on step 6 of 7 with no control of any kind.

Two of the three ways out of that state need no schema: capturing the invoice
with the supplier's document attached, and capturing it by hand, both write an
ordinary `invoices` row. The third does. Plenty of real purchases never
produce a supplier invoice that the office will capture here -- an account
purchase that is reconciled off the monthly statement, a cash collection, a
delivery that was invoiced on the delivery note itself. Those requests are
not waiting for anything, and nothing could say so.

Shape
-----
Three nullable columns on `purchase_orders`:

  invoice_skipped_at      when somebody decided no invoice would be captured
  invoice_skipped_by      who decided
  invoice_skip_reason     why -- the part that is useful in six months

Why on the purchase order and not the material request
------------------------------------------------------
Because invoices are per purchase order, not per request: a multi-supplier
request produces one PO per supplier and step 6 already renders one invoice
row per PO. A request-level flag would force the two suppliers to share one
answer, so skipping the merchant who invoices monthly would also silently
settle the one whose invoice is still in the post.

Why columns and not a log table
-------------------------------
Skipping an invoice is a single current fact about a purchase order -- it is
either settled this way or it is not -- unlike the supplier enquiry, whose
SKIPPED row joins an append-only log of every send attempt. Who and why are
also written to `audit_events`, so the history is not lost by storing the
state in one place.

What this does NOT do
---------------------
It posts nothing, pays nothing and creates no supplier liability. It records
that this purchase order is not waiting for an invoice to be captured here.
Capturing one later still works and takes precedence: the pipeline shows the
invoice rather than the skip wherever both exist, exactly as sending a
supplier email later takes precedence over having skipped it.

Rollback
--------
`downgrade()` drops the three columns, which loses the fact that a PO was
settled without an invoice and the recorded reason. Those purchase orders
return to showing step 6 as outstanding; no invoice, payment or ledger row is
touched, because this migration does not create or alter any. The audit
events survive, so the reasons remain readable.
"""

from alembic import op
from sqlalchemy import text

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("""
        ALTER TABLE purchase_orders
            ADD COLUMN IF NOT EXISTS invoice_skipped_at  TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS invoice_skipped_by  UUID
                                     REFERENCES users(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS invoice_skip_reason TEXT
    """))

    # A reason without a timestamp is not a skip, and a skip is read off the
    # timestamp alone -- so a row carrying only a reason would be invisible to
    # every reader while still looking deliberate in the table. The constraint
    # makes that row impossible rather than merely unlikely.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_po_invoice_skip_coherent'
            ) THEN
                ALTER TABLE purchase_orders
                    ADD CONSTRAINT ck_po_invoice_skip_coherent CHECK (
                        invoice_skipped_at IS NOT NULL
                        OR (invoice_skipped_by IS NULL AND invoice_skip_reason IS NULL)
                    );
            END IF;
        END $$;
    """))

    # The pipeline asks "which of this request's POs are settled?" on every
    # open of the panel, and the answer is read per PO. Partial, because the
    # rows that matter are the few that were skipped.
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_po_invoice_skipped
            ON purchase_orders (material_request_id)
            WHERE invoice_skipped_at IS NOT NULL
    """))


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(text("DROP INDEX IF EXISTS ix_po_invoice_skipped"))
    conn.execute(text(
        "ALTER TABLE purchase_orders "
        "DROP CONSTRAINT IF EXISTS ck_po_invoice_skip_coherent"
    ))
    conn.execute(text("""
        ALTER TABLE purchase_orders
            DROP COLUMN IF EXISTS invoice_skip_reason,
            DROP COLUMN IF EXISTS invoice_skipped_by,
            DROP COLUMN IF EXISTS invoice_skipped_at
    """))
