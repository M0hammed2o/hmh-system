"""Company-scoped access control.

Revision ID: 0086
Revises: 0085
Create Date: 2026-12-01

The gap this closes
-------------------
`check_project_access` let five roles through without any check at all --
OWNER, OFFICE_ADMIN, OFFICE_USER, PROCUREMENT_LEAD and READ_ONLY -- and its
docstring called that "company-wide access". It was not company-wide. The
`users` table carried no company reference of any kind, so there was no company
for it to be wide across: the access was **system-wide**, and every one of the
sixty-odd endpoints that calls that helper inherited it.

This migration gives the system somewhere to record the boundary:

  users.company_scope     ALL_COMPANIES | LISTED_COMPANIES
  user_company_access     the companies a LISTED_COMPANIES user may reach

Why the default is permissive
-----------------------------
`company_scope` defaults to ALL_COMPANIES, which reproduces today's behaviour
exactly. That is deliberate and it is the only safe choice for an in-place
migration: defaulting to LISTED_COMPANIES with an empty grant table would lock
every existing account out of every project the instant this ran -- including
the group management the system exists to serve -- and a migration that logs
people out of their own data is not a security improvement, it is an outage.

The back-fill then narrows every account whose companies can be **established
from evidence already in the database**, and leaves the rest alone.

The back-fill rule, and why it is this one
------------------------------------------
An account is narrowed to LISTED_COMPANIES, and granted exactly the companies
behind its projects, if and only if:

  * it has at least one row in user_project_access, and
  * every project it can reach has a non-null company_id.

Both conditions matter. Without the first, an office user with no project rows
would be narrowed to nothing. Without the second, a user who also works on a
project whose company has not been recorded would silently lose that project --
the data says nothing about who owns it, and inventing an answer is precisely
what the instruction "do not arbitrarily assign users to companies where their
correct access cannot be established" forbids.

Everyone else keeps ALL_COMPANIES and is listed in the review report produced
by `scripts/company_access_review.py`, which prints, per account, what is known
and what an administrator has to decide. Nothing in this migration guesses.

Reversibility
-------------
The downgrade drops the table and the column. That **loses the grants**: a
rollback followed by a re-upgrade returns every account to ALL_COMPANIES and
the back-fill runs again from project assignments, so any grant an
administrator added by hand afterwards is gone. Take a dump of
`user_company_access` and `users.company_scope` before rolling back. This is
recorded in the deployment plan rather than described as a safe round trip.
"""

from alembic import op
from sqlalchemy import text

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()

    # ── 1. The scope column ───────────────────────────────────────────────────
    conn.execute(text(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS company_scope "
        "VARCHAR(20) NOT NULL DEFAULT 'ALL_COMPANIES'"
    ))
    conn.execute(text(
        "DO $$ BEGIN "
        "  IF NOT EXISTS (SELECT 1 FROM pg_constraint "
        "                 WHERE conname = 'ck_users_company_scope') THEN "
        "    ALTER TABLE users ADD CONSTRAINT ck_users_company_scope "
        "      CHECK (company_scope IN ('ALL_COMPANIES', 'LISTED_COMPANIES')); "
        "  END IF; "
        "END $$;"
    ))

    # ── 2. The grant table ────────────────────────────────────────────────────
    conn.execute(text(
        """
        CREATE TABLE IF NOT EXISTS user_company_access (
            id          UUID PRIMARY KEY,
            user_id     UUID NOT NULL REFERENCES users(id)     ON DELETE CASCADE,
            company_id  UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            can_edit    BOOLEAN NOT NULL DEFAULT TRUE,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            granted_by  UUID REFERENCES users(id) ON DELETE SET NULL
        )
        """
    ))
    conn.execute(text(
        "DO $$ BEGIN "
        "  IF NOT EXISTS (SELECT 1 FROM pg_constraint "
        "                 WHERE conname = 'uq_uca_user_company') THEN "
        "    ALTER TABLE user_company_access ADD CONSTRAINT uq_uca_user_company "
        "      UNIQUE (user_id, company_id); "
        "  END IF; "
        "END $$;"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_user_company_access_user_id "
        "ON user_company_access (user_id)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_user_company_access_company_id "
        "ON user_company_access (company_id)"
    ))

    # ── 3. Evidence-based back-fill ───────────────────────────────────────────
    #
    # Grant each user the companies behind the projects they already hold. Only
    # projects with a company recorded can contribute; the WHERE clause below
    # then refuses to narrow anyone who also holds a project without one.
    conn.execute(text(
        """
        INSERT INTO user_company_access (id, user_id, company_id, can_edit, granted_by)
        SELECT gen_random_uuid(), upa.user_id, p.company_id, TRUE, NULL
          FROM user_project_access upa
          JOIN projects p ON p.id = upa.project_id
         WHERE p.company_id IS NOT NULL
         GROUP BY upa.user_id, p.company_id
        ON CONFLICT (user_id, company_id) DO NOTHING
        """
    ))

    # Narrow only the accounts whose picture is complete: at least one project,
    # and no project whose company is unknown. `bool_and` over the set does both
    # tests in one pass.
    result = conn.execute(text(
        """
        UPDATE users u
           SET company_scope = 'LISTED_COMPANIES'
         WHERE u.id IN (
               SELECT upa.user_id
                 FROM user_project_access upa
                 JOIN projects p ON p.id = upa.project_id
                GROUP BY upa.user_id
               HAVING bool_and(p.company_id IS NOT NULL)
         )
        RETURNING u.id
        """
    ))
    narrowed = len(list(result))

    remaining = conn.execute(text(
        "SELECT count(*) FROM users WHERE company_scope = 'ALL_COMPANIES'"
    )).scalar()

    print(
        f"[0086] company scoping: {narrowed} account(s) narrowed from evidence; "
        f"{remaining} left at ALL_COMPANIES for an administrator to review "
        f"(run scripts/company_access_review.py)."
    )


def downgrade() -> None:
    conn = op.get_bind()
    # Destructive: every grant and every narrowed scope is lost. See the module
    # docstring -- this is a schema rollback, not a safe round trip.
    conn.execute(text("DROP TABLE IF EXISTS user_company_access"))
    conn.execute(text(
        "ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_company_scope"
    ))
    conn.execute(text("ALTER TABLE users DROP COLUMN IF EXISTS company_scope"))
