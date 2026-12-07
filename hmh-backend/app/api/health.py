"""
Health check endpoints.
GET /health — process liveness only, no DB call. This is what Render's
    healthCheckPath probes; it must stay fast and independent of the DB
    connection pool, or a burst of application traffic that exhausts the
    pool takes the liveness check down with it and triggers a restart on
    top of the original problem.
GET /health/db — DB readiness check, for manual/monitoring use. Uses the
    same pool as application requests, so it can time out under load —
    that's expected and is why Render's restart trigger must not depend on it.
GET /health/ready — the deployment gate. 200 only when the database's Alembic
    revision matches the one this build was written against; 503 otherwise.
    This is what `healthCheckPath` should point at, so a build whose
    migrations have not run never becomes healthy and never takes traffic.
    It answers from a cached reading rather than a query per request — see
    the long comment above `schema_state`.

Why /health/ready exists
------------------------
On 2026-12-03 the production backend served commit b518d6f, which expects
revision 0088, against a database still at 0082. Migration 0086 adds
`users.company_scope`; the ORM declares it, so every query against `users`
failed, so **every login returned 500**. The cause was that the Render
service's Start Command was `uvicorn main:app ...` with no `alembic upgrade
head` — the repository's render.yaml declared the fail-closed form, and the
service did not use it.

Nothing in the running application refused to serve. It answered /health with
`"status": "ok"` throughout, because liveness was all /health ever claimed to
check. This endpoint is the missing refusal.
"""

import logging
import os
import threading
import time
from typing import Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import SessionLocal, get_db
from app.core.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


def _build() -> dict:
    """
    Which build is actually serving, and which schema it expects.

    `version` was a hardcoded "1.0.0", which made the deployed commit
    unknowable from outside. Establishing it on 2026-12-02 took probing
    /openapi.json for the presence of individual routes -- and that probe
    found the production backend running pre-0083 code while the production
    frontend was at the PR #11 merge, so every invoice line item call on
    the live site was returning 404. A deploy that cannot report its own
    commit makes a skew like that invisible.

    Both platform variables are injected by the host, not by us: Render
    sets RENDER_GIT_COMMIT, Vercel sets VERCEL_GIT_COMMIT_SHA. `expects`
    is the Alembic revision this code was written against; it is the
    revision the release command upgrades to, not a reading of the
    database -- /health must not touch the DB.
    """
    commit = (
        os.environ.get("RENDER_GIT_COMMIT")
        or os.environ.get("VERCEL_GIT_COMMIT_SHA")
        or os.environ.get("GIT_COMMIT")
        or "unknown"
    )
    return {
        "commit": commit[:12],
        "expects_migration": EXPECTED_MIGRATION_HEAD,
    }


# Bump with every migration. Checked by tests/test_migration_head_pin.py so
# it cannot drift from alembic/versions/ unnoticed.
EXPECTED_MIGRATION_HEAD = "0089"


@router.get("/health")
async def health_check() -> dict:
    """
    Liveness only — the process is up and serving requests. No DB call, and
    defined as `async def` (not `def`) on purpose: FastAPI runs plain `def`
    routes in Starlette's threadpool executor, which is a separate finite
    resource from the DB pool — a burst of synchronous, DB-blocked route
    handlers can saturate that threadpool too, and a `def` health check
    would queue behind them right along with everything else. `async def`
    with no `await` runs directly on the event loop, so it stays responsive
    regardless of what the threadpool or DB pool are doing.
    """
    return {
        "success": True,
        "data": {
            "status": "ok",
            "env": settings.APP_ENV,
            "version": "1.0.0",
            **_build(),
        },
    }


@router.get("/health/db")
def health_check_db(db: Session = Depends(get_db)) -> dict:
    """
    Readiness — confirms the DB is reachable through the application's own
    connection pool. Returns "degraded" (not an error status) if the pool is
    exhausted or the DB is unreachable, so callers can distinguish "process
    is down" (checked by /health) from "DB is unavailable right now".
    """
    db_status = "connected"
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        db_status = f"error: {exc}"

    # Unlike /health, this one may read the schema: it already holds a
    # session. Reporting the *applied* head beside the expected one is what
    # turns a version skew into something a monitor can alert on.
    applied = None
    try:
        row = db.execute(text("SELECT version_num FROM alembic_version")).first()
        applied = row[0] if row else None
    except Exception:
        applied = "unreadable"

    return {
        "success": True,
        "data": {
            "status": "ok" if db_status == "connected" else "degraded",
            "db": db_status,
            "env": settings.APP_ENV,
            "version": "1.0.0",
            **_build(),
            "applied_migration": applied,
            "migration_in_sync": applied == EXPECTED_MIGRATION_HEAD,
        },
    }


# ── The deployment gate ──────────────────────────────────────────────────────
#
# How long a successful reading of alembic_version stays good.
_SCHEMA_TTL_SECONDS = 60.0
# How soon to retry when we have never managed to read it at all. Shorter than
# the TTL so a database that starts slower than the application is picked up
# quickly, but not per-request, so a database that is down is not hammered by
# the platform's health probe.
_SCHEMA_RETRY_FLOOR_SECONDS = 5.0
# How long a good reading may go unconfirmed before the gate closes anyway.
#
# A failed read deliberately does not cancel a good one, so a database blip does
# not fail the health check and trigger a restart onto the same sick database.
# Left there, though, that means a *sustained* outage keeps the last good
# reading valid for ever: the gate would keep answering 200 an hour into an
# outage, on the strength of a reading nobody can confirm any more.
#
# So a good reading expires. Ten minutes is well past any blip, restart or
# failover worth riding out, and well short of "indefinitely". Recovery is
# immediate: the first successful read makes it current again.
_SCHEMA_MAX_STALENESS_SECONDS = 600.0

_schema_lock = threading.Lock()
_schema_checked_at: float = 0.0      # last *attempt*, successful or not
_schema_applied: Optional[str] = None  # last *successful* reading, or None
_schema_applied_at: float = 0.0      # when that successful reading was taken
_schema_last_error: Optional[str] = None
# Whether the verdict has been written to the log yet. Logged once, from the
# first real reading, rather than from a startup hook: the platform probes the
# health check within a second of boot so it still appears at the top of the
# deploy log, and the application never opens a connection at startup purely
# to write a log line.
_schema_verdict_logged: bool = False


def _read_applied_revision() -> str:
    """
    Read alembic_version on a session of our own.

    Deliberately not a `Depends(get_db)` parameter. A dependency acquires a
    connection on every request, which would make the platform's health probe
    a steady load on the same pool application traffic uses -- the exact
    coupling /health was written to avoid. This is called only when the cached
    reading is stale.
    """
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT version_num FROM alembic_version")).first()
        return row[0] if row and row[0] else ""
    finally:
        db.close()


def reset_schema_cache() -> None:
    """Drop the cached reading. For tests; never called by application code."""
    global _schema_checked_at, _schema_applied, _schema_applied_at
    global _schema_last_error, _schema_verdict_logged
    with _schema_lock:
        _schema_checked_at = 0.0
        _schema_applied = None
        _schema_applied_at = 0.0
        _schema_last_error = None
        _schema_verdict_logged = False


def schema_state(*, now: Optional[float] = None) -> dict:
    """
    Is the database's schema the one this build expects?

    Three rules, each of which exists because of a specific failure mode:

    1. **A reading is cached for 60 seconds.** The platform probes a health check
       every few seconds; querying per probe would tie the liveness of the
       service to the state of the connection pool. Caching makes the steady
       state free and still notices drift within a minute.

    2. **A failed read never overwrites a good one.** A database blip is not a
       schema mismatch. If this flipped to 503 whenever a query failed, a brief
       pool exhaustion would fail the health check, the platform would restart
       the service, and the restart would land on the same exhausted database.
       Only a *successful* read showing the wrong revision closes the gate.

    3. **Never having read it is not ready.** At startup there is no good
       reading, so the gate is closed until one is obtained. That is the
       fail-closed direction: a build that cannot confirm its schema does not
       take traffic.

    4. **A good reading expires after 10 minutes.** Rule 2 on its own would let
       a sustained outage keep the gate open for ever, answering 200 an hour in
       on the strength of a reading nobody can confirm any more. Riding out a
       blip is the point; riding out an outage is not. Recovery is immediate --
       the first successful read makes the reading current again.

    Returns the applied and expected revisions, whether they agree, and the
    reason when they do not.
    """
    global _schema_checked_at, _schema_applied, _schema_applied_at
    global _schema_last_error

    moment = time.monotonic() if now is None else now

    with _schema_lock:
        age = moment - _schema_checked_at
        floor = (
            _SCHEMA_RETRY_FLOOR_SECONDS
            if _schema_applied is None
            else _SCHEMA_TTL_SECONDS
        )
        if _schema_checked_at == 0.0 or age >= floor:
            try:
                applied_now = _read_applied_revision()
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                # Rule 2: keep whatever good reading we already had.
                _schema_last_error = f"{type(exc).__name__}: {exc}"[:200]
            else:
                _schema_applied = applied_now
                _schema_applied_at = moment
                _schema_last_error = None
            _schema_checked_at = moment

        applied = _schema_applied
        applied_at = _schema_applied_at
        last_error = _schema_last_error
        checked_age = moment - _schema_checked_at

    # How long since the reading we are about to answer from was actually taken.
    confirmed_age = (moment - applied_at) if applied is not None else None

    if applied is None:
        reason = (
            "The applied migration revision has not been read yet, so this "
            "build cannot confirm the database matches it."
        )
        if last_error:
            reason += f" Last attempt failed with {last_error}"
        in_sync = False
    elif applied != EXPECTED_MIGRATION_HEAD:
        reason = (
            f"This build expects migration {EXPECTED_MIGRATION_HEAD} and the "
            f"database is at {applied or 'an empty revision'}. Run "
            f"`alembic upgrade head` against this database before serving "
            f"traffic from this build."
        )
        in_sync = False
    elif confirmed_age is not None and confirmed_age >= _SCHEMA_MAX_STALENESS_SECONDS:
        # The reading agreed, and it is too old to answer from.
        #
        # Riding out a blip is the point of keeping a good reading. Riding out
        # an outage is not: at some point "the schema matched ten minutes ago"
        # stops being evidence about now. This is that point.
        reason = (
            f"The database schema last confirmed as {applied} "
            f"{confirmed_age / 60:.0f} minute(s) ago and cannot be confirmed "
            f"now, so this build is not reporting itself ready."
        )
        if last_error:
            reason += f" Last attempt failed with {last_error}"
        in_sync = False
    else:
        reason = ""
        in_sync = True

    # Say it once, on the first real reading. A mismatch is an error: on
    # 2026-12-03 the deploy log carried no indication that the service was
    # serving 0088 code against an 0082 database, because /health reported
    # "ok" and nothing else looked.
    if applied is not None:
        global _schema_verdict_logged
        should_log = False
        with _schema_lock:
            if not _schema_verdict_logged:
                _schema_verdict_logged = True
                should_log = True
        if should_log:
            if in_sync:
                logger.info(
                    "migration=IN_SYNC applied=%s expects=%s",
                    applied, EXPECTED_MIGRATION_HEAD,
                )
            else:
                logger.error("migration=MISMATCH %s", reason)

    return {
        "applied_migration": applied,
        "expects_migration": EXPECTED_MIGRATION_HEAD,
        "migration_in_sync": in_sync,
        "reason": reason,
        # Age of the last *attempt*, and of the last reading that actually
        # succeeded. They differ exactly when the database is unreachable,
        # which is when the difference matters.
        "reading_age_seconds": round(checked_age, 1),
        "confirmed_age_seconds": (
            round(confirmed_age, 1) if confirmed_age is not None else None
        ),
        "last_read_error": last_error,
    }


@router.get("/health/ready")
def health_check_ready() -> JSONResponse:
    """
    The gate. 200 when the schema matches, 503 when it does not.

    Point `healthCheckPath` here rather than at /health. /health reports
    liveness and returned "ok" all the way through the 2026-12-03 incident,
    which is correct for what it measures and useless as a release gate.

    503 is the right code: the service is up and deliberately declining to
    serve, which is what tells a deploying platform to keep the previous
    version in place.
    """
    state = schema_state()
    ready = bool(state["migration_in_sync"])

    body: dict = {
        "success": ready,
        "data": {
            "status": "ready" if ready else "not_ready",
            "env": settings.APP_ENV,
            **_build(),
            "applied_migration": state["applied_migration"],
            "migration_in_sync": ready,
            "reading_age_seconds": state["reading_age_seconds"],
            "confirmed_age_seconds": state["confirmed_age_seconds"],
        },
    }
    if not ready:
        body["message"] = state["reason"]
        if state["last_read_error"]:
            body["data"]["last_read_error"] = state["last_read_error"]

    return JSONResponse(status_code=200 if ready else 503, content=body)
