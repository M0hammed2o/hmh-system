"""Recognise receipts and supplier statements.

Revision ID: 0085
Revises: 0084
Create Date: 2026-12-01

The last two document types in a real envelope of supplier paperwork that
this system had no category for. Both were landing on UNKNOWN or, worse,
being classified as SUPPLIER_INVOICE -- and both are dangerous there for
opposite reasons:

  RECEIPT              A till slip for a cash purchase. It is evidence of
                       the purchase and of its settlement in the same
                       moment, which no other document here is. Posted as a
                       supplier invoice it creates an unpaid liability for
                       money that has already left the account, and the
                       business then pays it a second time.

  SUPPLIER_STATEMENT   A month-end list of documents the supplier believes
                       are outstanding. Every line on it normally restates
                       an invoice this system already holds. Posted as a
                       liability it doubles every one of them at once --
                       the single largest double-count this pipeline could
                       produce from one document.

Additive, like 0080: two new values on an existing enum. PostgreSQL has no
DROP VALUE, so the downgrade is a deliberate no-op for the same reasons 0080
gives.
"""

from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None


NEW_TYPES = ("RECEIPT", "SUPPLIER_STATEMENT")


def upgrade() -> None:
    conn = op.get_bind()
    for value in NEW_TYPES:
        conn.exec_driver_sql(
            f"ALTER TYPE ai_import_document_type_enum ADD VALUE IF NOT EXISTS '{value}'"
        )


def downgrade() -> None:
    """
    Deliberately does nothing -- see 0080.

    Removing an enum value means recreating the type and rewriting every
    column that uses it, and any document already classified as a receipt
    would have to be reassigned to something untrue. An unused label costs
    nothing.
    """
