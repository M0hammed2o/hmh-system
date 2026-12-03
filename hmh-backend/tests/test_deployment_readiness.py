"""
The release gate: a build must refuse to serve a schema it was not written for.

Why this exists
---------------
On 2026-12-03 the production backend served commit b518d6f, which expects
Alembic revision 0088, against a database still at 0082. Migration 0086 adds
`users.company_scope`; the ORM declares that column, and every authenticated
request reads `users`, so **every login returned 500**. It had been that way
for at least two releases.

Three things each failed to catch it, and all three are covered here:

1. The repository's `render.yaml` declared a fail-closed start command. The
   real Render service used `uvicorn main:app ...` with no migration step. The
   blueprint is not synced to that service, so the file said one thing and
   production did another, for months, silently.
2. `/health` answered `"status": "ok"` throughout. Correct -- it measures
   process liveness -- and useless as a release gate.
3. Nothing compared the applied revision with the expected one until PR #12
   added it to `/health/db`, which is a monitoring endpoint nobody was
   watching.

So: `/health/ready` is the refusal, and the second half of this file asserts
the deployment configuration cannot quietly drift back.
"""

import re
from pathlib import Path

import pytest
import yaml

from app.api import health
from tests.conftest import TestSessionLocal, engine

REPO_ROOT = Path(__file__).resolve().parents[2]
RENDER_YAML = REPO_ROOT / "render.yaml"


# ── Fixtures ────────────────────────────────────────────────────────────────

def _set_applied_revision(value):
    """
    Write alembic_version directly. `value=None` empties the table.

    Uses the test engine, not the application's, and commits -- the endpoint
    reads on a separate session, so an uncommitted change would be invisible
    to it and the test would pass for the wrong reason.
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS alembic_version ("
            "  version_num VARCHAR(32) NOT NULL CONSTRAINT alembic_version_pkc PRIMARY KEY"
            ")"
        ))
        conn.execute(text("DELETE FROM alembic_version"))
        if value is not None:
            conn.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:v)"),
                {"v": value},
            )


@pytest.fixture(autouse=True)
def readiness_env(monkeypatch):
    """
    Point the gate at the test database, and put the revision back afterwards.

    `health._read_applied_revision` opens its own session from the application
    `SessionLocal` on purpose -- a `Depends(get_db)` parameter would take a
    connection on every health probe, which is the coupling the endpoint exists
    to avoid. That means the test has to redirect it explicitly.

    The restore matters: in CI the test database is built by `alembic upgrade
    head`, so leaving a stamped-wrong revision behind would corrupt the
    schema-parity guard that runs beside this.
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        try:
            row = conn.execute(text("SELECT version_num FROM alembic_version")).first()
            original = row[0] if row else None
            existed = True
        except Exception:
            original = None
            existed = False

    monkeypatch.setattr(health, "SessionLocal", TestSessionLocal)
    health.reset_schema_cache()
    try:
        yield
    finally:
        health.reset_schema_cache()
        if existed:
            _set_applied_revision(original)
        else:
            with engine.begin() as conn:
                conn.execute(text("DROP TABLE IF EXISTS alembic_version"))


# ── The gate ────────────────────────────────────────────────────────────────

def test_ready_is_200_when_the_database_is_the_revision_this_build_expects(client):
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    # The app's startup hook already took a reading; discard it so this test
    # measures the revision it just set rather than whatever boot found.
    health.reset_schema_cache()

    response = client.get("/health/ready")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "ready"
    assert data["migration_in_sync"] is True
    assert data["applied_migration"] == health.EXPECTED_MIGRATION_HEAD


def test_ready_is_503_and_names_both_revisions_when_the_schema_is_behind(client):
    """
    The production case, reproduced: code at 0088, database at 0082.

    503 rather than 500: the service is up and declining to serve, which is
    what tells a deploying platform to keep the previous version in place.
    The message has to name both numbers, because the operator's next action
    depends on knowing which direction the gap runs.
    """
    _set_applied_revision("0082")
    health.reset_schema_cache()

    response = client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["success"] is False
    assert body["data"]["status"] == "not_ready"
    assert body["data"]["migration_in_sync"] is False
    assert "0082" in body["message"]
    assert health.EXPECTED_MIGRATION_HEAD in body["message"]
    assert "alembic upgrade head" in body["message"]


def test_an_empty_revision_table_is_not_ready(client):
    """A database with the table but no row is unmigrated, not acceptable."""
    _set_applied_revision(None)
    health.reset_schema_cache()

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["data"]["migration_in_sync"] is False


def test_the_gate_is_closed_before_any_reading_has_succeeded(client, monkeypatch):
    """
    Fail-closed at startup. A build that cannot confirm its schema does not
    take traffic -- it must not default to ready just because it has no news.
    """
    def _boom():
        raise RuntimeError("database not accepting connections yet")

    monkeypatch.setattr(health, "_read_applied_revision", _boom)
    health.reset_schema_cache()

    response = client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["data"]["migration_in_sync"] is False
    assert "has not been read yet" in body["message"]
    assert "database not accepting connections yet" in body["data"]["last_read_error"]


def test_a_failed_read_does_not_cancel_a_good_reading(monkeypatch):
    """
    The one that keeps this endpoint from causing its own outage.

    A database blip is not a schema mismatch. If a failed query flipped the
    gate to 503, a brief pool exhaustion would fail the platform health check,
    the platform would restart the service, and the restart would land on the
    same exhausted database -- a restart loop caused by the safety mechanism.
    So only a *successful* read showing the wrong revision closes the gate.
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    first = health.schema_state(now=1000.0)
    assert first["migration_in_sync"] is True

    calls = []

    def _boom():
        calls.append(1)
        raise RuntimeError("connection pool exhausted")

    monkeypatch.setattr(health, "_read_applied_revision", _boom)
    # Past the 60s cache so a refresh is genuinely attempted, but inside the
    # 10-minute staleness window -- a blip, not an outage. The window itself is
    # covered by test_a_good_reading_expires_during_a_sustained_outage, which
    # is the bound on this rule rather than an exception to it.
    later = health.schema_state(now=1000.0 + 120.0)

    assert calls, "the refresh must actually have been attempted"
    assert later["migration_in_sync"] is True, (
        "a failed read must not undo a known-good reading"
    )
    assert "connection pool exhausted" in later["last_read_error"]


def test_the_reading_is_cached_rather_than_queried_on_every_probe(client, monkeypatch):
    """
    The claim that makes this safe to use as `healthCheckPath`.

    The platform probes a health check every few seconds. If each probe took a
    connection, the liveness of the service would be tied to the state of the
    pool -- exactly what the module docstring on /health warns against. So
    repeated probes inside the cache window must cause one read, not five.
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    real = health._read_applied_revision
    calls = []

    def _counting():
        calls.append(1)
        return real()

    monkeypatch.setattr(health, "_read_applied_revision", _counting)
    health.reset_schema_cache()

    for _ in range(5):
        assert client.get("/health/ready").status_code == 200

    assert len(calls) == 1, f"expected one read for five probes, got {len(calls)}"


def test_drift_after_a_good_reading_is_noticed_once_the_cache_expires():
    """
    Caching must not mean the verdict is frozen. If somebody downgrades the
    schema under a running build, the next refresh has to catch it -- otherwise
    the gate protects deploys only, and the 2026-12-03 failure mode was a
    running service, not a deploy.
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    assert health.schema_state(now=1000.0)["migration_in_sync"] is True

    _set_applied_revision("0082")

    # Inside the window the old verdict still stands...
    assert health.schema_state(now=1030.0)["migration_in_sync"] is True
    # ...and past it, the new reading wins.
    drifted = health.schema_state(now=1061.0)
    assert drifted["migration_in_sync"] is False
    assert drifted["applied_migration"] == "0082"


def test_the_documented_cache_window_is_the_real_one():
    """The docstring states 60 seconds; a drifted constant makes it a lie."""
    assert health._SCHEMA_TTL_SECONDS == 60.0
    assert "60 seconds" in health.schema_state.__doc__


# ── The deployment configuration ────────────────────────────────────────────

def _backend_service() -> dict:
    spec = yaml.safe_load(RENDER_YAML.read_text(encoding="utf-8"))
    for service in spec.get("services", []):
        if service.get("name") == "hmh-backend":
            return service
    raise AssertionError("render.yaml no longer declares an hmh-backend service")


def test_migrations_have_their_own_deploy_step():
    """
    The missing step, pinned.

    `preDeployCommand` runs once per deploy and fails the deploy on its own.
    That is the property that was absent: the service had no migration step
    anywhere, so six revisions accumulated unapplied while deploys succeeded.
    """
    service = _backend_service()
    assert "alembic upgrade head" in (service.get("preDeployCommand") or ""), (
        "render.yaml must declare `preDeployCommand: alembic upgrade head`; "
        "without a migration step a deploy can succeed against a stale schema"
    )


def test_migrations_are_not_chained_onto_the_start_command():
    """
    Why not just put it back in startCommand: that runs on every start,
    including an autoscale event or a platform-initiated restart, so chaining
    means an unrelated restart can begin a migration. A deploy step runs once.
    """
    start = _backend_service().get("startCommand") or ""
    assert "uvicorn" in start
    assert "alembic" not in start, (
        "migrations belong in preDeployCommand, which runs once per deploy, "
        "not in startCommand, which runs on every restart"
    )


def test_the_health_check_is_the_readiness_gate_not_liveness():
    """
    `/health` returned "ok" for the whole incident. Pointing the platform's
    health check at it means an un-migrated build is reported healthy and
    takes traffic.
    """
    assert _backend_service().get("healthCheckPath") == "/health/ready"


def test_the_declared_health_check_path_is_a_route_that_exists():
    """
    A typo here would fail every deploy, with the cause several layers away
    from the symptom. So the declared path has to resolve against the real
    application, not just look plausible.
    """
    from main import app

    declared = _backend_service().get("healthCheckPath")
    paths = {getattr(route, "path", None) for route in app.routes}
    assert declared in paths, (
        f"render.yaml points healthCheckPath at {declared!r}, which this "
        f"application does not serve"
    )


def test_the_backend_does_not_auto_deploy():
    """
    Deliberate, and the reason is ordering rather than caution: the frontend
    auto-deploys from main on Vercel, and the backend must land first. An
    auto-deploying backend would race the frontend it has to precede.
    """
    assert _backend_service().get("autoDeploy") is False


def test_the_blueprint_matches_the_real_service_identity():
    service = _backend_service()
    assert service.get("branch") == "main"
    assert service.get("rootDir") == "hmh-backend"
    assert service.get("runtime") == "python"


def test_the_blueprint_says_it_is_not_synced():
    """
    The outage's root cause was a file that looked authoritative and was not.
    Anybody reading render.yaml has to learn that before trusting it, so the
    warning is load-bearing documentation rather than a comment.
    """
    text = RENDER_YAML.read_text(encoding="utf-8")
    assert re.search(r"NOT SYNCED TO THE RUNNING SERVICE", text), (
        "render.yaml must state that it is not applied automatically, or the "
        "next person will trust it the way the last one did"
    )


# ── Sustained outage: a good reading must not be good for ever ──────────────

def test_a_good_reading_expires_during_a_sustained_outage(monkeypatch):
    """
    The bound on rule 2.

    Keeping a good reading through a failed read is what stops a database blip
    from failing the health check and restarting the service onto the same sick
    database. Without a limit, though, that same rule lets a *sustained* outage
    keep the gate open indefinitely -- answering 200 an hour in, on the
    strength of a reading nobody can confirm any longer. At some point "the
    schema matched ten minutes ago" stops being evidence about now.
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    assert health.schema_state(now=1000.0)["migration_in_sync"] is True

    monkeypatch.setattr(
        health, "_read_applied_revision",
        lambda: (_ for _ in ()).throw(RuntimeError("database is down")),
    )

    # Inside the window, the good reading still stands -- that is rule 2.
    riding_it_out = health.schema_state(now=1000.0 + 300.0)
    assert riding_it_out["migration_in_sync"] is True, (
        "a five-minute outage must not fail the health check"
    )

    # Past it, the gate closes even though the last reading agreed.
    stale = health.schema_state(now=1000.0 + health._SCHEMA_MAX_STALENESS_SECONDS + 1)
    assert stale["migration_in_sync"] is False, (
        "a good reading must not stay valid for ever while the database is "
        "unreachable"
    )
    assert "cannot be confirmed now" in stale["reason"]
    assert "database is down" in stale["last_read_error"]
    # The agreeing revision is still reported -- the gate closed for staleness,
    # not because anything disagreed.
    assert stale["applied_migration"] == health.EXPECTED_MIGRATION_HEAD


def test_recovery_is_immediate_once_the_database_answers_again():
    """
    The other half: closing the gate must not latch. As soon as a read
    succeeds the build is ready again, with no restart and no cooldown.
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    health.schema_state(now=1000.0)

    real = health._read_applied_revision
    health._read_applied_revision = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    try:
        gone = health.schema_state(now=1000.0 + health._SCHEMA_MAX_STALENESS_SECONDS + 1)
        assert gone["migration_in_sync"] is False
    finally:
        health._read_applied_revision = real

    back = health.schema_state(now=1000.0 + health._SCHEMA_MAX_STALENESS_SECONDS + 120)
    assert back["migration_in_sync"] is True, (
        "the first successful read must restore readiness immediately"
    )
    assert back["last_read_error"] is None
    assert back["confirmed_age_seconds"] == 0.0


def test_the_two_ages_are_reported_separately():
    """
    `reading_age_seconds` is the last attempt; `confirmed_age_seconds` is the
    last reading that actually succeeded. They diverge exactly when the
    database is unreachable, which is when an operator needs to tell "checked
    recently and fine" from "checked recently and failing".
    """
    _set_applied_revision(health.EXPECTED_MIGRATION_HEAD)
    health.schema_state(now=1000.0)

    real = health._read_applied_revision
    health._read_applied_revision = lambda: (_ for _ in ()).throw(RuntimeError("down"))
    try:
        state = health.schema_state(now=1000.0 + 120.0)
    finally:
        health._read_applied_revision = real

    assert state["reading_age_seconds"] == 0.0, "the attempt was just made"
    assert state["confirmed_age_seconds"] == 120.0, "but it last succeeded 120s ago"
    assert state["migration_in_sync"] is True, "still inside the staleness window"


def test_the_documented_staleness_window_is_the_real_one():
    assert health._SCHEMA_MAX_STALENESS_SECONDS == 600.0
    assert "10 minutes" in health.schema_state.__doc__


def test_liveness_readiness_and_ordinary_requests_are_three_different_things(client):
    """
    The distinction, pinned so a later change cannot quietly collapse it.

    - `/health` is **liveness**: the process is up. No database call at all, so
      an exhausted pool cannot take it down and trigger a restart on top of the
      original problem. It answered "ok" throughout the 2026-12-03 incident,
      which is correct for what it measures.
    - `/health/ready` is **deployment readiness**: this build's schema
      expectation against the database's actual revision.
    - **Ordinary requests are gated by neither.** A request against a wrong
      schema still fails. The protection is indirect and it is the right shape:
      the platform routes traffic only to instances whose health check passes,
      so an incompatible build never takes traffic in the first place.
    """
    _set_applied_revision("0082")
    health.reset_schema_cache()

    live = client.get("/health")
    assert live.status_code == 200
    assert live.json()["data"]["status"] == "ok", (
        "liveness must not depend on the schema -- it reports whether the "
        "process is serving, and it is"
    )
    assert "applied_migration" not in live.json()["data"], (
        "/health must not read the database; reporting the applied revision "
        "would mean it had"
    )

    ready = client.get("/health/ready")
    assert ready.status_code == 503, "readiness must fail on the same instance"

    # And an ordinary route is unaffected by the gate: still reachable, still
    # answering its own way (401 without credentials, not 503).
    ordinary = client.get("/api/v1/suppliers/")
    assert ordinary.status_code != 503, (
        "the readiness gate must not start refusing application traffic -- "
        "that is the platform's job via the health check, not the app's"
    )
