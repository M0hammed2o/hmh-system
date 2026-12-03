"""
HMH Group Construction Management System — Backend API
Entry point for Uvicorn.

Run locally:
    uvicorn main:app --reload --host 0.0.0.0 --port 8000
"""

import logging
import os
import subprocess
import sys

from fastapi import Depends, FastAPI, Request
from sqlalchemy.orm import Session

from app.db.session import get_db
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.core.logging_config import configure_logging, get_logger
from app.core.config import settings

# Configure root logger before any other imports emit log records
configure_logging("DEBUG" if settings.DEBUG else "INFO")
_log = get_logger("hmh.startup")

# ── Fail fast if deployed to production with the default dev secret ────────────
_DEFAULT_SECRET = "dev_secret_change_before_production_minimum_64_chars_long!!"
if settings.is_production and settings.SECRET_KEY == _DEFAULT_SECRET:
    _log.critical(
        "SECURITY ERROR: SECRET_KEY is the default development value. "
        "Set a strong SECRET_KEY environment variable before deploying to production."
    )
    raise RuntimeError(
        "SECRET_KEY must be overridden in production. "
        "Set SECRET_KEY in your environment or .env file."
    )
elif settings.SECRET_KEY == _DEFAULT_SECRET:
    _log.warning(
        "SECRET_KEY is the default dev value. "
        "Override it with a strong random string before deploying."
    )

# ── Fail fast if WhatsApp is enabled in production with the default verify token
_DEFAULT_WA_TOKEN = "hmh_verify_token"
if settings.is_production and settings.WHATSAPP_ENABLED:
    if settings.WHATSAPP_VERIFY_TOKEN == _DEFAULT_WA_TOKEN:
        _log.critical(
            "SECURITY ERROR: WHATSAPP_VERIFY_TOKEN is the default value 'hmh_verify_token'. "
            "Anyone who knows this value can complete the Meta webhook verification against "
            "your endpoint. Set a strong random WHATSAPP_VERIFY_TOKEN in your environment."
        )
        raise RuntimeError(
            "WHATSAPP_VERIFY_TOKEN must be changed from the default before enabling WhatsApp "
            "in production. Set WHATSAPP_VERIFY_TOKEN in your environment."
        )
    if not settings.WHATSAPP_APP_SECRET:
        _log.warning(
            "WHATSAPP_APP_SECRET is not set. Webhook HMAC signature verification is disabled. "
            "Set WHATSAPP_APP_SECRET to your Meta App Secret to secure the webhook endpoint."
        )

from app.core.exceptions import HMHException
from app.api.health import router as health_router
from app.api.v1.auth import router as auth_router
from app.api.v1.users import router as users_router
from app.api.v1.projects import router as projects_router
from app.api.v1.cost_summary import router as cost_summary_router
from app.api.v1.sites import project_sites_router, sites_router
from app.api.v1.lots import project_lots_router, lots_router
from app.api.v1.stages import stages_router, project_stages_router
from app.api.v1.companies import router as companies_router
from app.api.v1.suppliers import router as suppliers_router
from app.api.v1.items import router as items_router, categories_router
from app.api.v1.boq import (
    project_boq_router,
    boq_sections_router,
    boq_items_router,
    boq_item_router,
)
from app.api.v1.material_requests import project_mr_router, mr_router
from app.api.v1.purchase_orders import project_po_router, po_router
from app.api.v1.deliveries import project_delivery_router, delivery_router
from app.api.v1.stock import router as stock_router
from app.api.v1.invoices import project_invoice_router, invoice_router
from app.api.v1.provisional_charges import (
    project_provisional_router, provisional_router,
)
from app.api.v1.payments import project_payment_router, payment_router
from app.api.v1.alerts import router as alerts_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.fuel import project_fuel_router, fuel_router
from app.api.v1.fuel_management import router as fuel_management_router, project_router as project_fuel_management_router
from app.api.v1.attachments import router as attachments_router
from app.api.v1.vehicles import router as vehicles_router
from app.api.v1.allocation import router as allocation_router
from app.api.v1.boq_templates import router as boq_templates_router
from app.api.v1.delivery_capture import router as delivery_capture_router
from app.api.v1.summary import router as summary_router
from app.api.v1.whatsapp_webhook import router as whatsapp_router
from app.api.v1.notification_settings import router as notification_settings_router
from app.api.v1.job_cards import project_jc_router, jc_router
from app.api.v1.site_dashboard import router as site_dashboard_router, project_lot_router as site_dashboard_lot_router
from app.api.v1.gmail import gmail_router, gmail_docs_router
from app.api.v1.proof_packs import router as proof_packs_router
from app.api.v1.site_capture import router as site_capture_router
from app.api.v1.document_ai import router as document_ai_router
from app.api.v1.vision import router as vision_router
from app.api.v1.expenses import router as expenses_router
from app.api.v1.work_done import project_wd_router, wd_router
from app.api.v1.muni_invoice import project_muni_router, muni_router
from app.dependencies import OWNER_ONLY


app = FastAPI(
    title="HMH Group API",
    description="Construction Management System — V1",
    version="1.0.0",
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
)

# ── CORS ─────────────────────────────────────────────────────────────────────
# Build allowed origins from the env var, then hard-code production origins so
# they can never be accidentally omitted by a Render env-var override.
_cors_origins: list[str] = settings.cors_origins_list

_required_origins = [
    # Production frontend
    "https://app.hmhgroup.co.za",
    "https://www.app.hmhgroup.co.za",
    # Local dev
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
]
for _o in _required_origins:
    if _o not in _cors_origins:
        _cors_origins.append(_o)

# Explicit methods and headers — do NOT use ["*"] when allow_credentials=True.
# The CORS spec forbids wildcard methods/headers with credentialed requests, and
# some browsers enforce this strictly causing preflight failures for POST/PATCH/DELETE.
_cors_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
_cors_headers = [
    "Authorization",
    "Content-Type",
    "Accept",
    "Accept-Language",
    "Origin",
    "X-Requested-With",
    "Access-Control-Request-Method",
    "Access-Control-Request-Headers",
    "Cache-Control",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=_cors_methods,
    allow_headers=_cors_headers,
    expose_headers=["Content-Length", "X-Total-Count", "X-Request-ID"],
    max_age=600,
)

from app.middleware.request_context import RequestContextMiddleware
app.add_middleware(RequestContextMiddleware)

# ── Exception handlers ────────────────────────────────────────────────────────
def _cors_headers_for(request: Request) -> dict[str, str]:
    """
    Return CORS headers matching the request's Origin (if allowed).
    Used to ensure ALL error responses include CORS headers — otherwise browsers
    report any backend error as a CORS failure and hide the real error message.
    """
    origin = request.headers.get("origin", "")
    if origin and origin in _cors_origins:
        return {
            "Access-Control-Allow-Origin":      origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary":                             "Origin",
        }
    return {}


@app.exception_handler(HMHException)
async def hmh_exception_handler(request: Request, exc: HMHException) -> JSONResponse:
    content: dict = {
        "success": False,
        "message": exc.message,
        "code": exc.error_code,
    }
    if exc.detail:
        content["detail"] = exc.detail
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        headers=_cors_headers_for(request),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """
    Catch-all for any unhandled Python exception.

    Gives specific, actionable messages for known database schema errors so the
    browser (and Render logs) show the real cause instead of a generic 500 / fake
    CORS error.  Always adds CORS headers.
    """
    import logging
    log = logging.getLogger(__name__)

    exc_str = str(exc)

    # ── Detect generated-column write attempts ─────────────────────────────────
    # PostgreSQL raises ProgrammingError with "cannot insert into column" when
    # application code tries to write to a GENERATED ALWAYS AS STORED column.
    if "cannot insert into column" in exc_str or "cannot update column" in exc_str:
        # Extract the column name from the error message when possible
        import re
        m = re.search(r'column "([^"]+)"', exc_str)
        col_name = m.group(1) if m else "unknown"
        log.error("Generated column write attempt: %s", exc_str)
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "message": (
                    f"Database schema error: '{col_name}' is a GENERATED ALWAYS column "
                    f"and cannot be written by the application. "
                    f"Fix: use SQLAlchemy Core INSERT (not ORM add) and omit the column."
                ),
                "code": "GENERATED_COLUMN_WRITE",
                "column": col_name,
            },
            headers=_cors_headers_for(request),
        )

    # ── Detect missing column (migration not applied) ──────────────────────────
    if "column" in exc_str and "does not exist" in exc_str:
        m = re.search(r'column "?([^"]+)"? of relation "?([^"]+)"?', exc_str)
        if not m:
            m = re.search(r'"([^"]+)" does not exist', exc_str)
        detail = m.group(0) if m else exc_str[:120]
        log.error("Missing DB column: %s", exc_str)
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "message": (
                    f"Database schema mismatch: {detail}. "
                    f"Run 'alembic upgrade head' to apply pending migrations."
                ),
                "code": "SCHEMA_MIGRATION_REQUIRED",
            },
            headers=_cors_headers_for(request),
        )

    # ── Detect missing table ───────────────────────────────────────────────────
    if "relation" in exc_str and "does not exist" in exc_str:
        log.error("Missing DB table: %s", exc_str)
        return JSONResponse(
            status_code=503,
            content={
                "success": False,
                "message": (
                    f"Database schema mismatch: {exc_str[:150]}. "
                    f"Run 'alembic upgrade head'."
                ),
                "code": "TABLE_MISSING",
            },
            headers=_cors_headers_for(request),
        )

    # ── Generic catch-all ──────────────────────────────────────────────────────
    log.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"success": False, "message": "Internal server error.", "code": "INTERNAL_ERROR"},
        headers=_cors_headers_for(request),
    )

# ── Routers ──────────────────────────────────────────────────────────────────
app.include_router(health_router)
app.include_router(auth_router, prefix="/api/v1")
app.include_router(users_router, prefix="/api/v1")
app.include_router(projects_router, prefix="/api/v1")
app.include_router(cost_summary_router, prefix="/api/v1")
app.include_router(project_sites_router, prefix="/api/v1")
app.include_router(sites_router, prefix="/api/v1")
app.include_router(project_lots_router, prefix="/api/v1")
app.include_router(lots_router, prefix="/api/v1")
app.include_router(stages_router, prefix="/api/v1")
app.include_router(project_stages_router, prefix="/api/v1")
app.include_router(companies_router, prefix="/api/v1")
app.include_router(suppliers_router, prefix="/api/v1")
app.include_router(items_router, prefix="/api/v1")
app.include_router(categories_router, prefix="/api/v1")
app.include_router(project_boq_router, prefix="/api/v1")
app.include_router(boq_sections_router, prefix="/api/v1")
app.include_router(boq_items_router, prefix="/api/v1")
app.include_router(boq_item_router, prefix="/api/v1")
app.include_router(project_mr_router, prefix="/api/v1")
app.include_router(mr_router, prefix="/api/v1")
app.include_router(project_po_router, prefix="/api/v1")
app.include_router(po_router, prefix="/api/v1")
app.include_router(project_delivery_router, prefix="/api/v1")
app.include_router(delivery_router, prefix="/api/v1")
app.include_router(stock_router, prefix="/api/v1")
app.include_router(project_invoice_router, prefix="/api/v1")
app.include_router(invoice_router, prefix="/api/v1")
# Pending supplier charges are routed separately from invoices on purpose:
# they are not payables, and an endpoint that can return both is one whose
# results eventually get summed into an Accounts Payable total.
app.include_router(project_provisional_router, prefix="/api/v1")
app.include_router(provisional_router, prefix="/api/v1")
app.include_router(project_payment_router, prefix="/api/v1")
app.include_router(payment_router, prefix="/api/v1")
app.include_router(alerts_router, prefix="/api/v1")
app.include_router(dashboard_router, prefix="/api/v1")
app.include_router(project_fuel_router, prefix="/api/v1")
app.include_router(fuel_router, prefix="/api/v1")
app.include_router(fuel_management_router, prefix="/api/v1")
app.include_router(project_fuel_management_router, prefix="/api/v1")
app.include_router(attachments_router, prefix="/api/v1")
app.include_router(vehicles_router, prefix="/api/v1")
app.include_router(allocation_router, prefix="/api/v1")
app.include_router(boq_templates_router, prefix="/api/v1")
app.include_router(delivery_capture_router, prefix="/api/v1")
app.include_router(summary_router, prefix="/api/v1")
app.include_router(whatsapp_router, prefix="/api/v1")
app.include_router(notification_settings_router, prefix="/api/v1")
app.include_router(project_jc_router, prefix="/api/v1")
app.include_router(jc_router, prefix="/api/v1")
app.include_router(site_dashboard_router, prefix="/api/v1")
app.include_router(site_dashboard_lot_router, prefix="/api/v1")
app.include_router(gmail_router, prefix="/api/v1")
app.include_router(gmail_docs_router, prefix="/api/v1")
app.include_router(proof_packs_router, prefix="/api/v1")
app.include_router(site_capture_router, prefix="/api/v1")
app.include_router(document_ai_router, prefix="/api/v1")
app.include_router(vision_router,     prefix="/api/v1")
app.include_router(expenses_router, prefix="/api/v1")
app.include_router(project_wd_router, prefix="/api/v1")
app.include_router(wd_router, prefix="/api/v1")
app.include_router(project_muni_router, prefix="/api/v1")
app.include_router(muni_router, prefix="/api/v1")

from app.api.v1.audit_log import router as audit_router
app.include_router(audit_router, prefix="/api/v1")

from app.api.v1.admin import router as admin_router
app.include_router(admin_router, prefix="/api/v1")

from app.api.v1.reconciliation import router as reconciliation_router
app.include_router(reconciliation_router, prefix="/api/v1")

from app.api.v1.quotations import router as quotations_router
app.include_router(quotations_router, prefix="/api/v1")

from app.api.v1.reconciliations import router as proc_reconciliations_router
app.include_router(proc_reconciliations_router, prefix="/api/v1")
from app.api.v1.invoice_delivery_links import (
    project_router as invoice_delivery_project_router,
    router as invoice_delivery_router,
)
app.include_router(invoice_delivery_router, prefix="/api/v1")
app.include_router(invoice_delivery_project_router, prefix="/api/v1")
from app.api.v1.invoice_items import (
    project_router as invoice_items_project_router,
    router as invoice_items_router,
)
app.include_router(invoice_items_router, prefix="/api/v1")
app.include_router(invoice_items_project_router, prefix="/api/v1")
from app.api.v1.supplier_statements import router as supplier_statements_router
app.include_router(supplier_statements_router, prefix="/api/v1")
from app.api.v1.company_access import router as company_access_router
app.include_router(company_access_router, prefix="/api/v1")
from app.api.v1.invoice_po_links import router as invoice_po_links_router
app.include_router(invoice_po_links_router, prefix="/api/v1")
from app.api.v1.credit_notes import router as credit_notes_router
app.include_router(credit_notes_router, prefix="/api/v1")
from app.api.v1.boq_financial import router as boq_financial_router
app.include_router(boq_financial_router, prefix="/api/v1")
from app.api.v1.procurement_analytics import router as procurement_analytics_router
app.include_router(procurement_analytics_router, prefix="/api/v1")

from app.api.v1.procurement_pipeline import router as procurement_pipeline_router
app.include_router(procurement_pipeline_router, prefix="/api/v1")

from app.api.v1.ops import router as ops_router
app.include_router(ops_router, prefix="/api/v1")

from app.api.v1.warehouse import router as warehouse_router, project_warehouse_router, global_warehouse_router
app.include_router(warehouse_router, prefix="/api/v1")
app.include_router(project_warehouse_router, prefix="/api/v1")
app.include_router(global_warehouse_router, prefix="/api/v1")

from app.api.v1.warehouse_transfers import router as wt_router, project_wt_router
app.include_router(wt_router, prefix="/api/v1")
app.include_router(project_wt_router, prefix="/api/v1")

from app.api.v1.lot_types import project_lot_types_router, lot_types_router
app.include_router(project_lot_types_router, prefix="/api/v1")
app.include_router(lot_types_router, prefix="/api/v1")

from app.api.v1.document_center import router as document_center_router
app.include_router(document_center_router)

from app.api.v1.workshop import router as workshop_router
app.include_router(workshop_router, prefix="/api/v1")

from app.api.v1.progress_claims import project_claim_router, claim_router
app.include_router(project_claim_router, prefix="/api/v1")
app.include_router(claim_router, prefix="/api/v1")

from app.api.v1.programme import programme_project_router, programme_router
app.include_router(programme_project_router, prefix="/api/v1")
app.include_router(programme_router, prefix="/api/v1")

from app.api.v1.weekly_plans import weekly_plan_project_router, weekly_plan_router
app.include_router(weekly_plan_project_router, prefix="/api/v1")
app.include_router(weekly_plan_router, prefix="/api/v1")

# AI Document Import & Reconciliation Engine
from app.api.v1.ai_import import router as ai_import_router
app.include_router(ai_import_router, prefix="/api/v1")

# ── Static file serving for uploaded documents (development/test only) ────────
# Use settings.UPLOAD_DIR (absolute path from env) so the static mount and all
# file-save calls (stages, deliveries, usage, gmail) reference the SAME directory.
# Previously this used os.path.dirname(__file__) + "/uploads" which resolved to
# hmh-backend/uploads, while files were saved to UPLOAD_DIR one level higher.
#
# This mount serves every file in UPLOAD_DIR with NO authentication or project
# check — the permission-checked GET /attachments/{id}/download endpoint is the
# only route that should ever be relied on. Outside development/test, config.py's
# validate_production_storage requires Supabase (private-bucket) storage, so
# nothing new is written under UPLOAD_DIR in production; this mount is disabled
# there as defense-in-depth against a future regression.
_uploads_dir = os.path.abspath(settings.UPLOAD_DIR)
os.makedirs(_uploads_dir, exist_ok=True)
_dev_like_envs = {"development", "dev", "test", "testing", "local"}
if settings.APP_ENV.strip().lower() in _dev_like_envs:
    app.mount("/uploads", StaticFiles(directory=_uploads_dir), name="uploads")
else:
    _log.warning("startup uploads_mount=SKIPPED app_env=%s — use /attachments/{id}/download instead", settings.APP_ENV)


# ── Internal cron endpoint ───────────────────────────────────────────────────

@app.post("/api/v1/internal/process-notifications", include_in_schema=False)
async def internal_process_notifications(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Lightweight endpoint for Render Cron Job / external scheduler.

    Validates X-Cron-Secret header against CRON_SECRET env var.
    Returns 404 if CRON_SECRET is not set (endpoint disabled), 403 if wrong secret.
    This is a secondary safety net — the primary drain runs in-process every 5 min.
    """
    if not settings.CRON_SECRET:
        return JSONResponse({"detail": "Not found"}, status_code=404)

    import secrets as _secrets
    header_secret = request.headers.get("X-Cron-Secret", "")
    if not _secrets.compare_digest(settings.CRON_SECRET, header_secret):
        _log.warning("internal_cron rejected invalid_secret ip=%s",
                     request.client.host if request.client else "unknown")
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    from app.services.notification_service import process_queue
    # The session comes from the dependency, not from SessionLocal().
    #
    # A session opened inside a handler cannot be redirected, so FastAPI's
    # dependency_overrides -- how every other route here is tested -- had no
    # effect on these five internal endpoints. That was not just a coverage
    # gap: test_whatsapp.py's call to /internal/process-notifications reached
    # past the test database and tried to connect to the developer's own
    # DATABASE_URL. On a machine where that database happens to be running,
    # the suite would have been reading and writing real development data.
    #
    # The body below is unchanged, including its rollback and close -- both
    # remain correct on an injected session, and close() is idempotent.
    _db = db
    try:
        result = process_queue(_db)
        _log.info("internal_cron queue_drain sent=%d mock=%d failed=%d skipped=%d",
                  result.get("sent", 0), result.get("mock_sent", 0),
                  result.get("failed", 0), result.get("skipped", 0))
        return JSONResponse(result)
    except Exception:
        _db.rollback()
        raise
    finally:
        _db.close()


# ── Internal: drain the AI document import queue ─────────────────────────────

@app.post("/api/v1/internal/process-ai-import", include_in_schema=False)
async def internal_process_ai_import(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    External safety net for the AI Document Import queue.

    The primary drain is the in-process loop below; this endpoint exists so a
    Render cron job can keep documents moving if the worker loop is disabled or
    the web process was restarted mid-batch. Both paths are safe to run at the
    same time: jobs are claimed with FOR UPDATE SKIP LOCKED.

    Validates X-Cron-Secret against CRON_SECRET. Returns 404 when CRON_SECRET is
    unset (endpoint disabled), 403 on a wrong secret.
    """
    if not settings.CRON_SECRET:
        return JSONResponse({"detail": "Not found"}, status_code=404)

    import secrets as _secrets
    header_secret = request.headers.get("X-Cron-Secret", "")
    if not _secrets.compare_digest(settings.CRON_SECRET, header_secret):
        _log.warning("internal_cron rejected invalid_secret endpoint=ai-import ip=%s",
                     request.client.host if request.client else "unknown")
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    from app.services.ai_import_worker import drain_once
    # The session comes from the dependency, not from SessionLocal().
    #
    # A session opened inside a handler cannot be redirected, so FastAPI's
    # dependency_overrides -- how every other route here is tested -- had no
    # effect on these five internal endpoints. That was not just a coverage
    # gap: test_whatsapp.py's call to /internal/process-notifications reached
    # past the test database and tried to connect to the developer's own
    # DATABASE_URL. On a machine where that database happens to be running,
    # the suite would have been reading and writing real development data.
    #
    # The body below is unchanged, including its rollback and close -- both
    # remain correct on an injected session, and close() is idempotent.
    _db = db
    try:
        result = drain_once(_db)
        if result.get("processed") or result.get("failed") or result.get("reclaimed"):
            _log.info("internal_cron ai_import processed=%s failed=%s reclaimed=%s",
                      result.get("processed"), result.get("failed"), result.get("reclaimed"))
        return JSONResponse(result)
    except Exception:
        _db.rollback()
        raise
    finally:
        _db.close()


# ── Internal: apply the AI document import retention policy ──────────────────

@app.post("/api/v1/internal/ai-import-retention", include_in_schema=False)
async def internal_ai_import_retention(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Scheduled retention cleanup for imported document files.

    Removes only the stored file and the raw extraction text once a document
    is past AI_IMPORT_RETENTION_DAYS. Document rows, postings and audit
    history are always kept, and a document behind a live posting is never
    touched — it is the evidence for a transaction.

    Defaults to a dry run so a schedule can be proven before it deletes
    anything: pass ?apply=true to act. Guarded by X-Cron-Secret like the
    other internal endpoints.
    """
    if not settings.CRON_SECRET:
        return JSONResponse({"detail": "Not found"}, status_code=404)

    import secrets as _secrets
    header_secret = request.headers.get("X-Cron-Secret", "")
    if not _secrets.compare_digest(settings.CRON_SECRET, header_secret):
        _log.warning("internal_cron rejected invalid_secret endpoint=ai-import-retention ip=%s",
                     request.client.host if request.client else "unknown")
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    apply = str(request.query_params.get("apply", "")).lower() in ("1", "true", "yes")

    from app.services.ai_import_service import purge_expired_documents
    # The session comes from the dependency, not from SessionLocal().
    #
    # A session opened inside a handler cannot be redirected, so FastAPI's
    # dependency_overrides -- how every other route here is tested -- had no
    # effect on these five internal endpoints. That was not just a coverage
    # gap: test_whatsapp.py's call to /internal/process-notifications reached
    # past the test database and tried to connect to the developer's own
    # DATABASE_URL. On a machine where that database happens to be running,
    # the suite would have been reading and writing real development data.
    #
    # The body below is unchanged, including its rollback and close -- both
    # remain correct on an injected session, and close() is idempotent.
    _db = db
    try:
        result = purge_expired_documents(_db, dry_run=not apply)
        if result.get("purged_count"):
            _log.info(
                "internal_cron ai_import_retention dry_run=%s purged=%d skipped=%d",
                result["dry_run"], result["purged_count"], len(result.get("skipped", [])),
            )
        return JSONResponse(result)
    except Exception:
        _db.rollback()
        raise
    finally:
        _db.close()


# ── Internal: send daily WhatsApp summary ────────────────────────────────────

@app.post("/api/v1/internal/send-daily-summary", include_in_schema=False)
async def internal_send_daily_summary(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Cron-triggered daily WhatsApp summary (6 pm).

    Protected by X-Cron-Secret header (same CRON_SECRET as process-notifications).
    Call via Windows Task Scheduler / server cron at 18:00 daily:

      Invoke-WebRequest -Uri http://localhost:8000/api/v1/internal/send-daily-summary `
          -Method POST -Headers @{"X-Cron-Secret"="<CRON_SECRET>"}

    Sends to every AlertRecipient with receives_daily_summary=True.
    """
    if not settings.CRON_SECRET:
        return JSONResponse({"detail": "Not found"}, status_code=404)

    import secrets as _sec
    header_secret = request.headers.get("X-Cron-Secret", "")
    if not _sec.compare_digest(settings.CRON_SECRET, header_secret):
        _log.warning("daily_summary_cron rejected invalid_secret ip=%s",
                     request.client.host if request.client else "unknown")
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    from app.services.notification_service import build_daily_summary_text, enqueue_for_alert, process_queue
    from app.services.alert_service import AlertStatus
    from app.models.alert import SystemAlert
    from app.models.enums import AlertSeverity, AlertType
    from datetime import datetime, timezone
    # The session comes from the dependency, not from SessionLocal().
    #
    # A session opened inside a handler cannot be redirected, so FastAPI's
    # dependency_overrides -- how every other route here is tested -- had no
    # effect on these five internal endpoints. That was not just a coverage
    # gap: test_whatsapp.py's call to /internal/process-notifications reached
    # past the test database and tried to connect to the developer's own
    # DATABASE_URL. On a machine where that database happens to be running,
    # the suite would have been reading and writing real development data.
    #
    # The body below is unchanged, including its rollback and close -- both
    # remain correct on an injected session, and close() is idempotent.
    _db = db
    try:
        now = datetime.now(timezone.utc)
        text = build_daily_summary_text(_db)

        summary_alert = SystemAlert(
            alert_type=AlertType.DAILY_SUMMARY,
            severity=AlertSeverity.LOW,
            title="Daily Business Summary",
            message=text,
            status=AlertStatus.OPEN,
            notification_channel="whatsapp",
            created_at=now,
        )
        _db.add(summary_alert)
        _db.flush()

        queued = enqueue_for_alert(_db, summary_alert)
        counts = process_queue(_db)
        _db.commit()

        _log.info("daily_summary_cron queued=%d sent=%d mock=%d failed=%d",
                  len(queued), counts.get("sent", 0),
                  counts.get("mock_sent", 0), counts.get("failed", 0))

        return JSONResponse({
            "summary_preview": text[:200],
            "recipients_queued": len(queued),
            "send_counts": counts,
        })
    except Exception:
        _db.rollback()
        raise
    finally:
        _db.close()


# ── Internal: scan invoices for approaching/overdue payment due dates ─────────

@app.post("/api/v1/internal/scan-payment-due", include_in_schema=False)
async def internal_scan_payment_due(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Cron-triggered daily scan for invoices approaching or past their payment due date.

    Protected by X-Cron-Secret. Run daily (e.g. at 08:00):
      Invoke-WebRequest -Uri http://localhost:8000/api/v1/internal/scan-payment-due `
          -Method POST -Headers @{"X-Cron-Secret"="<CRON_SECRET>"}

    Alerts recipients with receives_payment_alerts=True or receives_invoice_alerts=True.
    """
    if not settings.CRON_SECRET:
        return JSONResponse({"detail": "Not found"}, status_code=404)

    import secrets as _sec2
    header_secret = request.headers.get("X-Cron-Secret", "")
    if not _sec2.compare_digest(settings.CRON_SECRET, header_secret):
        _log.warning("scan_payment_due_cron rejected invalid_secret ip=%s",
                     request.client.host if request.client else "unknown")
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    from app.services.payment_due_service import scan_payment_due
    # The session comes from the dependency, not from SessionLocal().
    #
    # A session opened inside a handler cannot be redirected, so FastAPI's
    # dependency_overrides -- how every other route here is tested -- had no
    # effect on these five internal endpoints. That was not just a coverage
    # gap: test_whatsapp.py's call to /internal/process-notifications reached
    # past the test database and tried to connect to the developer's own
    # DATABASE_URL. On a machine where that database happens to be running,
    # the suite would have been reading and writing real development data.
    #
    # The body below is unchanged, including its rollback and close -- both
    # remain correct on an injected session, and close() is idempotent.
    _db = db
    try:
        result = scan_payment_due(_db)
        _log.info("scan_payment_due_cron %s", result)
        return JSONResponse(result)
    except Exception:
        _db.rollback()
        raise
    finally:
        _db.close()


# ── Debug routes ─────────────────────────────────────────────────────────────

@app.get("/api/v1/debug/db-schema", tags=["debug"], dependencies=[OWNER_ONLY])
def db_schema_check():
    """
    Admin-safe DB schema diagnostic: alembic revision, tables, generated columns, warnings.
    No secrets or row data are exposed.
    """
    import sqlalchemy as _sa
    from app.db.base import Base
    import app.models  # noqa

    engine      = _sa.create_engine(settings.DATABASE_URL, pool_pre_ping=True)
    inspector   = _sa.inspect(engine)
    live_tables = inspector.get_table_names()
    orm_tables  = list(Base.metadata.tables.keys())

    revision = None
    try:
        with engine.connect() as conn:
            row = conn.execute(_sa.text("SELECT version_num FROM alembic_version")).fetchone()
            revision = str(row[0]) if row else None
    except Exception:
        revision = "ERROR — alembic_version table not found"

    generated: dict = {}
    try:
        with engine.connect() as conn:
            rows = conn.execute(_sa.text("""
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND is_generated = 'ALWAYS'
                ORDER BY table_name, column_name
            """)).fetchall()
            for tbl, col in rows:
                generated.setdefault(tbl, []).append(col)
    except Exception as exc:
        generated = {"error": [str(exc)]}

    from app.models.boq import BOQItem
    boq_pt = BOQItem.__table__.columns.get("planned_total")
    has_computed = (
        boq_pt is not None
        and hasattr(boq_pt, "computed")
        and boq_pt.computed is not None
    )

    warnings_list = []
    if not has_computed:
        warnings_list.append(
            "boq_items.planned_total: ORM column lacks Computed() — "
            "ORM inserts will include planned_total=NULL and fail on "
            "PostgreSQL GENERATED ALWAYS columns"
        )
    missing = sorted(set(orm_tables) - set(live_tables))
    if missing:
        warnings_list.append(f"Tables in ORM but missing from DB: {missing} — run alembic upgrade head")

    return {
        "database_dialect":  engine.dialect.name,
        "alembic_revision":  revision,
        "live_tables_count": len(live_tables),
        "orm_tables_count":  len(orm_tables),
        "missing_tables":    missing,
        "generated_columns": generated,
        "boq_planned_total_has_computed_declaration": has_computed,
        "warnings":          warnings_list,
        "status":            "OK" if not warnings_list else "SCHEMA_WARNINGS",
    }


@app.get("/api/v1/debug/routes", tags=["debug"], dependencies=[OWNER_ONLY])
def list_routes():
    """
    Returns all registered route paths and their HTTP methods.
    Useful for production diagnostics without exposing secrets.
    """
    from fastapi.routing import APIRoute
    routes = [
        {
            "path":    r.path,
            "methods": sorted(list(r.methods or [])),
            "name":    r.name,
        }
        for r in app.routes
        if isinstance(r, APIRoute)
    ]
    return {
        "total_routes": len(routes),
        "app_env":       settings.APP_ENV,
        "cors_origins":  _cors_origins,
        "routes":        sorted(routes, key=lambda r: r["path"]),
    }


# ── Background notification queue drain ──────────────────────────────────────
import asyncio as _asyncio


async def _queue_drain_loop() -> None:
    """
    Drain the notification queue — woken immediately by new enqueues, or every 30s as fallback.

    Runs as a background asyncio task for the lifetime of the process.
    WHATSAPP_SUMMARY_INTERVAL_MINUTES=0 (default) means all severities have next_at=now,
    so messages send on the very next drain — typically within seconds of being enqueued.

    Set WHATSAPP_ENABLED=false to suppress all real sends; the loop still runs
    so queue rows are processed (marked MOCK_SENT / FAILED) and the system
    remains testable without real WhatsApp credentials.
    """
    from app.services import notification_service as _ns

    # Short startup delay so DB connections are established before first drain.
    await _asyncio.sleep(5)
    while True:
        try:
            from app.db.session import SessionLocal
            from app.services.notification_service import process_queue
            _db = SessionLocal()
            try:
                result = process_queue(_db)
                total = result.get("sent", 0) + result.get("mock_sent", 0) + result.get("failed", 0)
                if total > 0:
                    _log.info(
                        "queue_drain sent=%d mock_sent=%d failed=%d skipped=%d",
                        result.get("sent", 0), result.get("mock_sent", 0),
                        result.get("failed", 0), result.get("skipped", 0),
                    )
            finally:
                _db.close()
        except Exception:
            _log.exception("queue_drain background task error — will retry in 30s")

        # Clear the event (consume the wake signal), then wait up to 30s or until signalled.
        if _ns._drain_event is not None:
            _ns._drain_event.clear()
            try:
                await _asyncio.wait_for(_ns._drain_event.wait(), timeout=30)
            except _asyncio.TimeoutError:
                pass
        else:
            await _asyncio.sleep(30)


@app.on_event("startup")
async def _start_background_queue_drain() -> None:
    """Launch the background queue drain loop as a fire-and-forget asyncio task."""
    from app.services import notification_service as _ns
    _ns._drain_event = _asyncio.Event()
    _asyncio.create_task(_queue_drain_loop())
    _log.info("startup queue_drain_task=started interval=30s_or_immediate")


# ── Background AI document import worker ─────────────────────────────────────

async def _ai_import_worker_loop() -> None:
    """
    Drain the AI document import queue.

    Document extraction is a slow model call, so it never runs inside an HTTP
    request. This loop picks up queued documents, and because jobs are claimed
    with FOR UPDATE SKIP LOCKED it is safe to run alongside the Render cron
    endpoint and alongside other web instances.

    drain_once() also reclaims jobs whose worker died, which is what makes
    processing resume after a container restart.
    """
    from app.services.ai_import_worker import drain_once

    interval = max(5, int(settings.AI_IMPORT_WORKER_INTERVAL_SECONDS))
    await _asyncio.sleep(10)  # let DB connections settle before the first pass

    while True:
        try:
            from app.db.session import SessionLocal
            _db = SessionLocal()
            try:
                result = drain_once(_db)
                if result.get("processed") or result.get("failed") or result.get("reclaimed"):
                    _log.info(
                        "ai_import_drain processed=%s failed=%s reclaimed=%s",
                        result.get("processed"), result.get("failed"), result.get("reclaimed"),
                    )
            finally:
                _db.close()
        except Exception:
            _log.exception("ai_import worker loop error — will retry in %ds", interval)

        await _asyncio.sleep(interval)


@app.on_event("startup")
async def _start_ai_import_worker() -> None:
    if not (settings.AI_IMPORT_ENABLED and settings.AI_IMPORT_WORKER_ENABLED):
        _log.info(
            "startup ai_import_worker=disabled enabled=%s worker_enabled=%s",
            settings.AI_IMPORT_ENABLED, settings.AI_IMPORT_WORKER_ENABLED,
        )
        return
    _asyncio.create_task(_ai_import_worker_loop())
    _log.info(
        "startup ai_import_worker=started interval=%ss batch=%s auto_post=%s",
        settings.AI_IMPORT_WORKER_INTERVAL_SECONDS,
        settings.AI_IMPORT_WORKER_BATCH_SIZE,
        settings.AI_IMPORT_AUTO_POST_ENABLED,
    )


# Migrations are applied by the release/start command (`alembic upgrade head &&
# uvicorn ...`, see RUNBOOK.md), not by an in-process startup hook. Running
# `alembic upgrade head` here would swallow migration failures into a log line
# and let the app serve traffic against a stale schema, and would race against
# itself if the service ever scales to multiple instances/workers.


# ── Startup logging ────────────────────────────────────────────────────────────
@app.on_event("startup")
def _log_startup_config() -> None:
    """Log non-secret configuration at startup for production diagnostics."""
    from fastapi.routing import APIRoute
    api_routes = [r for r in app.routes if isinstance(r, APIRoute)]
    import os as _os
    _upload_exists = _os.path.isdir(settings.UPLOAD_DIR)
    _upload_abs    = _os.path.abspath(settings.UPLOAD_DIR)
    from app.core.storage import storage_mode, verify_supabase_connection
    _mode  = storage_mode()
    _check = verify_supabase_connection()

    _log.info("HMH_BACKEND_BUILD_MARKER=observability-v1")
    _log.info("startup app_env=%s debug=%s routes=%d", settings.APP_ENV, settings.DEBUG, len(api_routes))
    _log.info("startup cors_origins=%s", _cors_origins)
    _log.info("startup upload_dir=%s abs=%s exists=%s", settings.UPLOAD_DIR, _upload_abs, _upload_exists)
    if not _upload_exists:
        _log.warning("startup UPLOAD_DIR missing — check for path typo")
    _log.info("startup storage_mode=%s", _mode.upper())
    if _mode == "supabase":
        if _check["ok"]:
            _log.info("startup supabase=OK photos stored permanently")
        else:
            _log.error("startup supabase=ERROR %s", _check.get("error", "unknown"))
    else:
        _log.warning("startup supabase=NOT_CONFIGURED photos will be lost on Render restart")
    # The schema verdict is logged by app/api/health.py the first time
    # /health/ready reaches one, not from here. Render probes the health check
    # within a second of boot, so it still lands at the top of the deploy log
    # -- and this way the application does not open a database connection at
    # startup purely to write a log line. That cost is invisible in production
    # and about two seconds per application start anywhere the database is not
    # reachable, which is every test that builds a client.
    _log.info("startup smtp_enabled=%s whatsapp_enabled=%s", settings.SMTP_ENABLED, settings.WHATSAPP_ENABLED)
    if settings.WHATSAPP_ENABLED and not settings.WHATSAPP_ALERT_TEMPLATE_NAME:
        _log.warning(
            "startup WHATSAPP_ALERT_TEMPLATE_NAME is not set — "
            "WhatsApp messages outside the 24-hour window will fail silently. "
            "Set this in Render env vars to enable template-based sends."
        )

    # OCR / Vision
    from app.services.document_ai_service import validate_ocr_setup
    _ocr = validate_ocr_setup()
    if _ocr["ready"]:
        _log.info("startup ocr_provider=%s %s", _ocr["provider"], _ocr["message"])
    else:
        _log.warning("startup ocr_not_ready provider=%s — %s", _ocr["provider"], _ocr["message"])


# ── Temporary startup seeding ────────────────────────────────────────────────
@app.on_event("startup")
def ensure_default_stages() -> None:
    """Auto-seed construction stages if the stage_master table is empty."""
    try:
        from app.db.session import SessionLocal
        from app.services.stage_service import seed_default_stages, list_stage_masters
        db = SessionLocal()
        try:
            if not list_stage_masters(db):
                seed_default_stages(db)
                _log.info("Default stages seeded on startup.")
        finally:
            db.close()
    except Exception as exc:
        _log.warning("Stage auto-seed skipped: %s", exc)


@app.on_event("startup")
def run_demo_seed_once() -> None:
    """
    Runs optional startup seed scripts when RUN_STARTUP_SEED=true.
    Keep this enabled only long enough to seed production once,
    then switch RUN_STARTUP_SEED=false in Render.
    """
    should_seed = os.getenv("RUN_STARTUP_SEED", "false").lower() == "true"
    if not should_seed:
        _log.debug("Startup seed skipped (RUN_STARTUP_SEED not set).")
        return

    # One of these scripts creates or alters the owner account. It used to do
    # that with a password written into the repository, and running it here
    # reset a working administrator login on every boot and wrote the password
    # into the deploy log. The scripts now refuse a production environment
    # themselves; this says so at the call site too, because a flag left on
    # after a one-off bootstrap is exactly the kind of thing nobody revisits.
    if (os.getenv("APP_ENV") or "").strip().lower() in {"production", "prod", "live"}:
        _log.warning(
            "Startup seed skipped: RUN_STARTUP_SEED is set but APP_ENV is "
            "production. Seeding an account is a deliberate operation -- run "
            "the script by hand, with a password supplied in the environment."
        )
        return

    base_dir = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.join(base_dir, "scripts")

    seed_scripts = [
        "seed_stages.py",
        "seed_owner.py",
    ]

    for script_name in seed_scripts:
        script_path = os.path.join(scripts_dir, script_name)

        if not os.path.exists(script_path):
            _log.warning("Seed script not found: %s", script_path)
            continue

        try:
            _log.info("Running startup seed: %s", script_name)
            subprocess.run([sys.executable, script_path], check=True)
            _log.info("Seed completed: %s", script_name)
        except subprocess.CalledProcessError as exc:
            _log.error("Seed script failed: %s -> %s", script_name, exc)
        except Exception as exc:
            _log.error("Unexpected seed error in %s: %s", script_name, exc)
