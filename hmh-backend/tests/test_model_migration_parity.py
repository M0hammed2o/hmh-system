"""
The models and the migrations must agree about what may be null.

Why this exists
---------------
The test database is built by `create_all()` from the ORM models. Production is
built by Alembic. So any disagreement between the two is **invisible to the
entire test suite** — every test passes against a schema that does not exist
anywhere else.

That is not hypothetical. `Payment.payment_date` was declared
`nullable=True` in the model and `nullable=False` by migration 0001. The
request schema accepts the field as optional, the service passed it straight
through, and the payments screen sends `null` when the date box is left blank.
Result: 2174 tests passed against a `create_all()` database, and **every
payment submitted without a date was a 500 in production**. It took running the
suite against a migrated database to see it — fifteen failures, all one
`NotNullViolation`.

What this test does
-------------------
Reads the nullability of every column from the live test database and compares
it with the ORM's own metadata, and fails naming each column where they differ.

It is deliberately only about nullability. Types, defaults and constraints
diverge for reasons that are sometimes legitimate (a `VARCHAR` plus a CHECK
where the model has an enum, for instance), and a test that flagged all of
those would be noise. A column that one half of the system thinks is optional
and the other half requires is never legitimate: one of them is wrong, and
whichever it is, something will fail only in the environment that is not
covered by tests.

**Running this against a `create_all()` database proves nothing** — the two
sides are the same by construction, so it passes trivially. It earns its keep
when the test database is built by `alembic upgrade head`, which is how CI
builds it and how the release candidate was verified. The skip below says so
rather than letting a vacuous pass look like evidence.
"""

import os

import pytest
from sqlalchemy import inspect

from app.db.base import Base

# Tables the ORM does not own, or that exist only to be migrated.
IGNORED_TABLES = {"alembic_version"}

# Columns where a difference is known and accepted, each with its reason.
# Every entry is a hole, so adding one requires writing down why.
ACCEPTED: dict[tuple[str, str], str] = {}

# NOT NULL columns with no default that the models do not declare at all.
#
# These are a worse trap than a nullability disagreement, because the model
# cannot populate a column it has never heard of: the first insert from the
# ORM fails, in production, having passed every test. `create_all()` builds the
# table from the model, so the column does not exist in the test database and
# nothing can notice.
#
# Both of these are legacy columns superseded by a newer one, and **no service
# writes either table today** -- they are declared in models and written
# nowhere, which is why this is latent rather than live. The fix is one
# migration dropping NOT NULL from both, and it is deliberately not in this
# release: the release is anchored on head 0088 and is about to be deployed,
# and a schema change nothing currently needs is not worth adding to that.
#
# If a feature ever writes an item alias or a usage-remaining proof, this is
# the first thing to fix, and the guard below will say so by name.
KNOWN_UNDECLARED_NOT_NULL: dict[tuple[str, str], str] = {
    ("item_aliases", "alias"): "superseded by alias_name; no service writes this table",
    ("usage_remaining_proofs", "image_url"):
        "superseded by photo_attachment_id; no service writes this table",
}


def _schema_built_by_alembic(db) -> bool:
    """
    Did this database come from the migrations, or from create_all()?

    `alembic_version` holding a revision is the only honest signal. A
    create_all() database has the tables and no revision row.
    """
    from sqlalchemy import text

    try:
        row = db.execute(text("SELECT version_num FROM alembic_version")).fetchone()
    except Exception:
        return False
    return bool(row and row[0])


def test_the_models_and_the_migrations_agree_on_what_may_be_null(db):
    if not _schema_built_by_alembic(db):
        pytest.skip(
            "This database was built by create_all() from the models, so the "
            "two sides are identical by construction and this test would pass "
            "without checking anything. It is meaningful only against a "
            "database built by `alembic upgrade head` -- which is how CI builds "
            "it, and how the release candidate is verified."
        )

    inspector = inspect(db.get_bind())
    actual_tables = set(inspector.get_table_names())
    dangerous: list[str] = []
    stricter: list[str] = []

    for table_name, table in sorted(Base.metadata.tables.items()):
        if table_name in IGNORED_TABLES or table_name not in actual_tables:
            continue
        in_db = {c["name"]: c for c in inspector.get_columns(table_name)}
        for column in table.columns:
            if column.name not in in_db:
                continue
            if (table_name, column.name) in ACCEPTED:
                continue
            db_nullable = bool(in_db[column.name]["nullable"])
            model_nullable = bool(column.nullable)
            if db_nullable == model_nullable:
                continue
            if model_nullable:
                dangerous.append(f"{table_name}.{column.name}")
            else:
                stricter.append(f"{table_name}.{column.name}")

    # Only one direction is a defect waiting to happen.
    #
    # Model stricter than the database is safe: the application refuses before
    # the database is asked, so the behaviour is the same either way. There are
    # 21 of those and they are pre-existing; failing on them would make this
    # test a wall nobody reads.
    #
    # Model *looser* than the database is the dangerous one, and it is exactly
    # what `Payment.payment_date` was. The application offers something the
    # database then rejects, and because the test database is built from the
    # models, the only place it fails is the one the tests do not cover.
    assert not dangerous, (
        "these columns are optional in the model and required in the database, "
        "so the application will accept a value the database rejects -- and the "
        "test suite cannot see it, because the test schema is built from the "
        "models:\n  " + "\n  ".join(dangerous)
    )


def test_no_undeclared_not_null_column_can_be_inserted_into(db):
    """
    A NOT NULL column with no default that the model does not declare is an
    insert that cannot succeed.

    Worse than a nullability disagreement: the model cannot supply a value for
    a column it has never heard of, and `create_all()` leaves the column out of
    the test database entirely, so the first failure is in production.

    The two known cases are listed with their reasons and are latent -- no
    service writes either table. A third would be a defect waiting on whoever
    writes the next feature, so it fails here.
    """
    if not _schema_built_by_alembic(db):
        pytest.skip(
            "Only meaningful against a database built by `alembic upgrade head`: "
            "a create_all() database is built from the models, so a column the "
            "models do not declare is not there to find."
        )

    inspector = inspect(db.get_bind())
    actual_tables = set(inspector.get_table_names())
    undeclared: list[str] = []

    for table_name, table in sorted(Base.metadata.tables.items()):
        if table_name in IGNORED_TABLES or table_name not in actual_tables:
            continue
        declared = {c.name for c in table.columns}
        for column in inspector.get_columns(table_name):
            name = column["name"]
            if name in declared or column["nullable"]:
                continue
            if column.get("default") is not None:
                continue
            if (table_name, name) in KNOWN_UNDECLARED_NOT_NULL:
                continue
            undeclared.append(f"{table_name}.{name}")

    assert not undeclared, (
        "the database requires these columns and the models do not declare "
        "them, so any insert from the ORM will fail -- in production, after "
        "passing every test:\n  " + "\n  ".join(undeclared)
    )


def test_a_payment_without_a_date_is_refused_in_words(db, client):
    """
    The specific defect, pinned at the boundary a caller actually touches.

    This passes on either kind of database, because the refusal is now in the
    service rather than left to the database -- which is the point: the caller
    gets a sentence instead of a 500.
    """
    from app.core.exceptions import ValidationError
    from app.schemas.payment import PaymentCreate
    from app.services import payment_service
    from tests.conftest import make_project, make_supplier, make_user

    owner = make_user(db, role="OWNER")
    project = make_project(db, owner["id"])
    supplier = make_supplier(db, name="Dateless Supplies")
    db.commit()

    import uuid

    with pytest.raises(ValidationError) as exc:
        payment_service.create_payment(
            db,
            uuid.UUID(project["id"]),
            PaymentCreate(
                payment_type="SUPPLIER",
                amount_paid=1000.0,
                supplier_id=uuid.UUID(supplier["id"]),
                payment_date=None,
            ),
            uuid.UUID(owner["id"]),
        )
    assert "payment date is required" in str(exc.value).lower()
