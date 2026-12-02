"""
The migration head that /health reports must be the real one.

app/api/health.py reports `expects_migration` so a deployed instance can be
compared against its database without shell access. That number is only
useful if it cannot drift. On 2026-12-02 the production backend was found
running pre-0083 code behind a frontend built from the PR #11 merge, and the
only way to establish it was probing /openapi.json for individual routes --
precisely because nothing in the running app would say which schema it
expected.

So this reads alembic/versions/ and insists the constant agrees with it.
Forget to bump it and this fails, rather than a monitor quietly comparing
against a stale number for a release or two.
"""

import re
from pathlib import Path

from app.api.health import EXPECTED_MIGRATION_HEAD

VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _revisions() -> dict[str, str | None]:
    """revision -> down_revision, read from the files rather than imported."""
    out: dict[str, str | None] = {}
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        rev = re.search(r"^revision(?::\s*str)?\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
        if not rev:
            continue
        down = re.search(
            r"^down_revision(?::\s*[^=]+)?\s*=\s*(?:['\"]([^'\"]+)['\"]|None)", text, re.M
        )
        out[rev.group(1)] = down.group(1) if down and down.group(1) else None
    return out


def test_versions_directory_is_a_single_chain():
    """No branches, no orphans -- `alembic upgrade head` must be unambiguous."""
    revs = _revisions()
    assert revs, "no migration files found"
    parents = [d for d in revs.values() if d is not None]
    duplicated = {p for p in parents if parents.count(p) > 1}
    assert not duplicated, f"two migrations share a parent (a branch): {duplicated}"
    missing = {d for d in parents if d not in revs}
    assert not missing, f"down_revision points at a revision that does not exist: {missing}"


def test_health_expected_head_is_the_real_head():
    revs = _revisions()
    heads = sorted(set(revs) - {d for d in revs.values() if d is not None})
    assert len(heads) == 1, f"expected exactly one head, found {heads}"
    assert EXPECTED_MIGRATION_HEAD == heads[0], (
        f"app/api/health.py pins {EXPECTED_MIGRATION_HEAD!r} but "
        f"alembic/versions/ head is {heads[0]!r} -- bump the constant"
    )
