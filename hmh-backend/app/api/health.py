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
"""

import os

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.core.config import settings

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
EXPECTED_MIGRATION_HEAD = "0088"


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
