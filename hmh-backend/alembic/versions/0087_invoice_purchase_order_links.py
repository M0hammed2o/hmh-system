"""Consolidated invoices: many purchase orders to one invoice, and back.

Revision ID: 0087
Revises: 0086
Create Date: 2026-12-01

The limit this removes
----------------------
`invoices.purchase_order_id` is a single nullable column, so an invoice could
reference exactly one purchase order. Suppliers do not work that way: a merchant
delivering to one site all month issues **one** month-end invoice covering every
order placed in it. Until now that invoice could only be attached to the first
of them, and the rest stayed open forever as committed-but-never-invoiced.

The inverse is just as common and was equally unexpressible: one large purchase
order invoiced in instalments as the material is released.

Shape
-----
Two tables, mirroring exactly the pair that migration 0083/0084 established for
invoices and delivery notes, because this is the same problem one relationship
over:

  invoice_purchase_order_links   header level: this invoice relates to this PO,
                                 with a status so a proposal is not a fact
  invoice_po_allocations         line level: this invoice line covers this much
                                 of this PO line

This is deliberately **not** an extension of `procurement_reconciliation`. That
table is one nullable foreign key per document type — right for the one-of-each
flow it was built for, and incapable of many-of-each without becoming a second
set of join tables beside these. The division stays: purchase-order-anchored
reconciliation of a complete document set lives there, and the many-to-many
relationships live in their own link tables, one per relationship.

Backward compatibility
----------------------
`invoices.purchase_order_id` is **kept and keeps working**. The back-fill below
creates a CONFIRMED link for every invoice that already carries one, so existing
invoices need no manual reconstruction and every existing reader — `po_service`,
the proof pack, the analytics queries — returns exactly what it did before.

Going forward the column holds the *first* confirmed purchase order rather than
being cleared when a second is added. Clearing it would be the tidier model and
would silently break every one of those readers for consolidated invoices, which
is a worse outcome than a column that is merely incomplete. The link table is
authoritative; the column is a compatibility view onto it.

Reversibility
-------------
The downgrade drops both tables. `invoices.purchase_order_id` is untouched
throughout, so a rollback returns to exactly the pre-0087 behaviour with no data
loss **for single-PO invoices**. Allocations and any second or later PO link are
lost, because there was nowhere to hold them before. Dump both tables first.
"""

from alembic import op
from sqlalchemy import text

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None

_LINK_CHECKS = {
    "ck_ipo_link_status":
        "status IN ('PROPOSED', 'CONFIRMED', 'REJECTED')",
    "ck_ipo_link_confidence":
        "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
}

_ALLOCATION_CHECKS = {
    # A zero allocation says nothing and would sit in the way of a real one.
    "ck_ipo_alloc_quantity_positive":
        "quantity IS NULL OR quantity > 0",
    "ck_ipo_alloc_amount_sign":
        "amount IS NULL OR amount >= 0",
    # An allocation that claims neither quantity nor money is not an allocation.
    "ck_ipo_alloc_has_a_figure":
        "quantity IS NOT NULL OR amount IS NOT NULL",
}


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text(
        """
        CREATE TABLE IF NOT EXISTS invoice_purchase_order_links (
            id                 UUID PRIMARY KEY,
            invoice_id         UUID NOT NULL REFERENCES invoices(id)        ON DELETE CASCADE,
            purchase_order_id  UUID NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
            status             VARCHAR(20)  NOT NULL DEFAULT 'PROPOSED',
            confidence         NUMERIC(4,3),
            basis              TEXT,
            notes              TEXT,
            created_by         UUID REFERENCES users(id) ON DELETE SET NULL,
            confirmed_by       UUID REFERENCES users(id) ON DELETE SET NULL,
            confirmed_at       TIMESTAMPTZ,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    ))
    for name, check in _LINK_CHECKS.items():
        conn.execute(text(
            "DO $$ BEGIN "
            f"  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}') THEN "
            f"    ALTER TABLE invoice_purchase_order_links ADD CONSTRAINT {name} CHECK ({check}); "
            "  END IF; "
            "END $$;"
        ))
    conn.execute(text(
        "DO $$ BEGIN "
        "  IF NOT EXISTS (SELECT 1 FROM pg_constraint "
        "                 WHERE conname = 'uq_invoice_po_link') THEN "
        "    ALTER TABLE invoice_purchase_order_links ADD CONSTRAINT uq_invoice_po_link "
        "      UNIQUE (invoice_id, purchase_order_id); "
        "  END IF; "
        "END $$;"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_ipo_link_invoice "
        "ON invoice_purchase_order_links (invoice_id)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_ipo_link_po "
        "ON invoice_purchase_order_links (purchase_order_id)"
    ))

    conn.execute(text(
        """
        CREATE TABLE IF NOT EXISTS invoice_po_allocations (
            id               UUID PRIMARY KEY,
            link_id          UUID NOT NULL
                               REFERENCES invoice_purchase_order_links(id) ON DELETE CASCADE,
            po_item_id       UUID NOT NULL
                               REFERENCES purchase_order_items(id) ON DELETE CASCADE,
            invoice_item_id  UUID
                               REFERENCES invoice_items(id) ON DELETE CASCADE,
            quantity         NUMERIC(14,3),
            amount           NUMERIC(14,2),
            notes            TEXT,
            created_by       UUID REFERENCES users(id) ON DELETE SET NULL,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    ))
    for name, check in _ALLOCATION_CHECKS.items():
        conn.execute(text(
            "DO $$ BEGIN "
            f"  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}') THEN "
            f"    ALTER TABLE invoice_po_allocations ADD CONSTRAINT {name} CHECK ({check}); "
            "  END IF; "
            "END $$;"
        ))
    # NULLS NOT DISTINCT so that two header-level allocations (no invoice line)
    # against the same PO line collide, exactly as uq_invoice_delivery_allocation_pair
    # does on the delivery side. Without it the same committed quantity could be
    # claimed twice by two rows that differ only in being both NULL.
    conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ipo_allocation_pair "
        "ON invoice_po_allocations (link_id, po_item_id, invoice_item_id) "
        "NULLS NOT DISTINCT"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_ipo_alloc_po_item "
        "ON invoice_po_allocations (po_item_id)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_ipo_alloc_invoice_item "
        "ON invoice_po_allocations (invoice_item_id)"
    ))

    # Back-fill: every existing single-PO invoice becomes a confirmed link, so
    # nothing has to be reconstructed by hand and the new reads agree with the
    # old column from the first request.
    result = conn.execute(text(
        """
        INSERT INTO invoice_purchase_order_links
               (id, invoice_id, purchase_order_id, status, confidence, basis, confirmed_at)
        SELECT gen_random_uuid(), i.id, i.purchase_order_id, 'CONFIRMED', 1.000,
               'Carried over from invoices.purchase_order_id by migration 0087.',
               now()
          FROM invoices i
         WHERE i.purchase_order_id IS NOT NULL
        ON CONFLICT (invoice_id, purchase_order_id) DO NOTHING
        RETURNING id
        """
    ))
    print(f"[0087] carried {len(list(result))} existing invoice-to-PO relationship(s) into links.")


def downgrade() -> None:
    conn = op.get_bind()
    # invoices.purchase_order_id is deliberately untouched, so single-PO invoices
    # survive this intact. Second and later links, and all allocations, are lost.
    conn.execute(text("DROP TABLE IF EXISTS invoice_po_allocations"))
    conn.execute(text("DROP TABLE IF EXISTS invoice_purchase_order_links"))
