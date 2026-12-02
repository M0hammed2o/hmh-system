"""Credit notes: allocate them, bound them, and say what they were for.

Revision ID: 0088
Revises: 0087
Create Date: 2026-12-02

What was wrong
--------------
`create_credit_note` applied no amount test at all, and
`receipt_evidence_service.outstanding_on_invoice` never looked at
`credits_invoice_id`. Two consequences, recorded as finding 13 of
docs/FINANCIAL_INTEGRITY_AUDIT.md and both real:

* A R15 000 credit against a R11 500 invoice was accepted, leaving that
  invoice net −R3 500. Forty lines away in the same codebase,
  `_settle_existing_invoice` refuses the arithmetically identical case for a
  *payment*. An asymmetry like that is not a policy, it is an omission.
* A credit note did not reduce the balance receipt matching works from, so an
  invoice part-credited and then paid in full read as part-unpaid for ever.

Why over-crediting was not simply banned
----------------------------------------
Because it is often legitimate. A supplier issues one credit covering several
invoices and prints the largest invoice's number on it; another credits the
*account* rather than any named document, which is why `credits_invoice_id`
has always been nullable. Refusing every credit larger than the invoice it
names would reject real paperwork, and the business would go back to
capturing it by hand.

So the shape here is: a credit note may be spread across the invoices it
actually covers, and whatever is not spread stays as a credit on the
supplier's account. Over-crediting a *particular* invoice becomes
impossible; crediting more than one invoice's worth stays possible, as it
must, but now has somewhere truthful to go.

Shape
-----
  credit_note_allocations     how much of this credit note applies to this
                              invoice, and optionally to which of its lines

One table, mirroring the header/line pair that 0083/0084 and 0087 established
for the other many-to-many financial relationships. A row with `invoice_item_id`
set is a line-level allocation -- which is what makes a credit traceable to the
material it concerns rather than to a document total.

Two columns on `invoices`, for credit notes only:

  credit_reason               why the supplier issued it: RETURN,
                              PRICE_ADJUSTMENT, DAMAGED, SHORT_DELIVERY,
                              OVERCHARGE, OTHER
  involves_stock_return       whether material physically went back

`involves_stock_return` is recorded and **acted on by nobody**. That is the
point of it. A credit note is a financial document, and a great many of them
are issued for a price adjustment or an overcharge where nothing moved. Letting
an uploaded credit note reverse a stock movement would take material off a
site that still has it. The flag exists so the two cases are distinguishable
when someone comes to reconcile stock by hand, not so that code can act on it.

Backward compatibility
----------------------
`invoices.credits_invoice_id` is kept and keeps working. The back-fill creates
one allocation, for the credit's full value, for every credit note that already
names an invoice -- so nothing needs manual reconstruction and every existing
reader returns what it did before. Going forward the column holds the first
invoice a credit was allocated to, exactly as 0087 left
`invoices.purchase_order_id` holding the first confirmed purchase order.

Rollback
--------
`downgrade()` drops the table and the two columns, which **loses** every
allocation and every recorded reason. The credit notes themselves survive
untouched -- they are rows in `invoices` and this migration does not alter
them -- so what is lost is the apportionment, not the money. That is still
data loss and is not a safe production rollback on its own; take a backup
first. See docs/EXTERNAL_PROCUREMENT_SECURITY_REVIEW.md.
"""

from alembic import op
from sqlalchemy import text

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None


CREDIT_REASONS = (
    "RETURN",
    "PRICE_ADJUSTMENT",
    "DAMAGED",
    "SHORT_DELIVERY",
    "OVERCHARGE",
    "OTHER",
)


def upgrade() -> None:
    conn = op.get_bind()

    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS credit_note_allocations (
            id                  UUID PRIMARY KEY,
            credit_note_id      UUID NOT NULL
                                REFERENCES invoices(id) ON DELETE CASCADE,
            invoice_id          UUID NOT NULL
                                REFERENCES invoices(id) ON DELETE CASCADE,
            invoice_item_id     UUID
                                REFERENCES invoice_items(id) ON DELETE CASCADE,
            amount              NUMERIC(14, 2) NOT NULL,
            note                TEXT,
            created_by_user_id  UUID REFERENCES users(id) ON DELETE SET NULL,
            created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """))

    # Positive amounts only. The credit note's own total carries the sign (see
    # ck_invoice_kind_sign from 0084); an allocation is a magnitude applied to
    # an invoice, and allowing both signs here would let two allocations net
    # to zero while both appearing to credit something.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_cna_amount_positive'
            ) THEN
                ALTER TABLE credit_note_allocations
                    ADD CONSTRAINT ck_cna_amount_positive CHECK (amount > 0);
            END IF;
        END $$;
    """))

    # A credit note cannot credit itself.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_cna_not_self'
            ) THEN
                ALTER TABLE credit_note_allocations
                    ADD CONSTRAINT ck_cna_not_self
                    CHECK (credit_note_id <> invoice_id);
            END IF;
        END $$;
    """))

    # One allocation per (credit, invoice, line). NULLS NOT DISTINCT so that
    # two header-level allocations of the same credit to the same invoice --
    # both with a NULL invoice_item_id -- collide instead of silently
    # double-crediting it. PostgreSQL 15+.
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_cna_target
            ON credit_note_allocations (credit_note_id, invoice_id, invoice_item_id)
            NULLS NOT DISTINCT;
    """))

    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_cna_invoice
            ON credit_note_allocations (invoice_id);
    """))
    conn.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_cna_credit_note
            ON credit_note_allocations (credit_note_id);
    """))

    conn.execute(text("""
        ALTER TABLE invoices
            ADD COLUMN IF NOT EXISTS credit_reason VARCHAR(20);
    """))
    conn.execute(text("""
        ALTER TABLE invoices
            ADD COLUMN IF NOT EXISTS involves_stock_return BOOLEAN
            NOT NULL DEFAULT FALSE;
    """))

    # VARCHAR + CHECK rather than a PostgreSQL enum, following
    # ck_fuel_adjustment_type: adding a reason later is then an ordinary
    # migration instead of an ALTER TYPE that cannot run in a transaction.
    reasons = ", ".join(f"'{r}'" for r in CREDIT_REASONS)
    conn.execute(text(f"""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_credit_reason'
            ) THEN
                ALTER TABLE invoices
                    ADD CONSTRAINT ck_invoice_credit_reason
                    CHECK (
                        credit_reason IS NULL
                        OR credit_reason IN ({reasons})
                    );
            END IF;
        END $$;
    """))

    # A reason belongs to a credit note. A tax invoice carrying one would be
    # a capture error, and the constraint says so rather than leaving it to
    # be noticed in a report.
    conn.execute(text("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'ck_invoice_credit_reason_kind'
            ) THEN
                ALTER TABLE invoices
                    ADD CONSTRAINT ck_invoice_credit_reason_kind
                    CHECK (
                        credit_reason IS NULL
                        OR document_kind = 'CREDIT_NOTE'
                    );
            END IF;
        END $$;
    """))

    # Back-fill: every credit note that already names an invoice gets one
    # header-level allocation for its full value.
    #
    # ON CONFLICT DO NOTHING so a re-run is a no-op, and a LEFT JOIN so a
    # second run does not duplicate. The amount is taken as the absolute
    # value of the credit's total, because the row is stored negative.
    conn.execute(text("""
        INSERT INTO credit_note_allocations
            (id, credit_note_id, invoice_id, invoice_item_id, amount,
             note, created_by_user_id, created_at)
        SELECT
            gen_random_uuid(),
            c.id,
            c.credits_invoice_id,
            NULL,
            ABS(c.total_amount),
            'Back-filled by migration 0088 from invoices.credits_invoice_id.',
            c.captured_by,
            COALESCE(c.captured_at, now())
        FROM invoices c
        LEFT JOIN credit_note_allocations a
               ON a.credit_note_id = c.id
        WHERE c.document_kind = 'CREDIT_NOTE'
          AND c.credits_invoice_id IS NOT NULL
          AND c.total_amount IS NOT NULL
          AND ABS(c.total_amount) > 0
          AND a.id IS NULL
        ON CONFLICT DO NOTHING;
    """))

    # Existing credit notes have no recorded reason and nothing to infer one
    # from. Left NULL on purpose: OTHER would read as "someone chose OTHER".
    conn.execute(text("""
        DO $$
        DECLARE
            n INTEGER;
        BEGIN
            SELECT COUNT(*) INTO n FROM credit_note_allocations;
            RAISE NOTICE 'migration 0088: % credit note allocation(s) present', n;
        END $$;
    """))


def downgrade() -> None:
    conn = op.get_bind()

    # Destructive: see the module docstring. The allocations and the recorded
    # reasons go; the credit notes themselves are untouched.
    conn.execute(text("DROP INDEX IF EXISTS uq_cna_target;"))
    conn.execute(text("DROP INDEX IF EXISTS ix_cna_invoice;"))
    conn.execute(text("DROP INDEX IF EXISTS ix_cna_credit_note;"))
    conn.execute(text("DROP TABLE IF EXISTS credit_note_allocations;"))

    for name in ("ck_invoice_credit_reason", "ck_invoice_credit_reason_kind"):
        conn.execute(text(f"ALTER TABLE invoices DROP CONSTRAINT IF EXISTS {name};"))
    conn.execute(text("ALTER TABLE invoices DROP COLUMN IF EXISTS credit_reason;"))
    conn.execute(text(
        "ALTER TABLE invoices DROP COLUMN IF EXISTS involves_stock_return;"
    ))
