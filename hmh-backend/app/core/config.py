"""
Application configuration — reads from .env via pydantic-settings.
All environment variables are typed and validated at startup.

SMTP field aliases (all equivalent):
  SMTP_USERNAME  ← preferred
  SMTP_USER      ← legacy alias (auto-mapped)
  GMAIL_USER     ← alternate alias
  GMAIL_APP_PASSWORD / SMTP_PASSWORD ← password aliases
"""

import os
from functools import lru_cache
from typing import List
from urllib.parse import urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_LIKE_ENVS = {"development", "dev", "test", "testing", "local"}

# The development signing secret, named once so the field default and the
# production check below cannot drift apart. It is 59 characters, which is why
# a length check alone never caught a deploy that left it in place.
_DEV_SECRET_KEY_DEFAULT = "dev_secret_change_before_production_minimum_64_chars_long!!"


def _is_development_like(app_env: str) -> bool:
    return app_env.strip().lower() in _DEV_LIKE_ENVS


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    APP_ENV: str = "development"
    DEBUG: bool = False
    SECRET_KEY: str = _DEV_SECRET_KEY_DEFAULT

    # Database
    DATABASE_URL: str = "postgresql://postgres:password@localhost:5432/hmh_system"

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def fix_postgres_scheme(cls, v: str) -> str:
        if isinstance(v, str) and v.startswith("postgres://"):
            return v.replace("postgres://", "postgresql://", 1)
        return v

    # JWT
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # File storage — local path (set to a Render Persistent Disk mount for permanence)
    UPLOAD_DIR: str = "./uploads"
    MAX_UPLOAD_SIZE_MB: int = 20

    # Supabase Storage (required outside development/test — see validate_production_storage below)
    # If set, uploaded files are stored in Supabase Storage instead of the local disk.
    SUPABASE_URL:         str = ""   # e.g. https://xyz.supabase.co
    SUPABASE_SERVICE_KEY: str = ""   # sb_secret_... or legacy service_role key (never anon/publishable)
    # Legacy public bucket "hmh-uploads" (create with public: true) is used for uploads
    # that predate the 2026-08-03 evidence-privacy hardening (delivery notes/signatures,
    # stock usage evidence, milestone stage photos, generated MR/PO PDFs).
    # Fuel evidence and generic Attachment-table uploads (/attachments/upload) go to this
    # PRIVATE bucket instead — create it with public: FALSE. Access is only ever granted
    # via short-lived signed URLs through the permission-checked /attachments/{id}/download
    # endpoint; the bucket name/key is never returned to the frontend directly.
    SUPABASE_PRIVATE_BUCKET: str = "hmh-evidence-private"
    # How long a signed evidence-access URL stays valid before it must be re-requested.
    EVIDENCE_SIGNED_URL_EXPIRY_SECONDS: int = 300

    # AI / LLM
    ANTHROPIC_API_KEY: str = ""   # Anthropic Claude API key for AI OCR field extraction (Phase 6A)
    # Only needed when the API key belongs to the organisation rather than to
    # one workspace. Such a key is refused with HTTP 400 "not scoped to a
    # workspace" unless every request names the workspace to bill and apply
    # limits against. A key created inside a workspace needs nothing here.
    # Set in the Render dashboard; never committed.
    ANTHROPIC_WORKSPACE_ID: str = ""

    # OCR provider: "local" (pytesseract), "google_vision", or "disabled"
    # "local" (tesseract on this host), "google_vision" (outbound), or
    # "none" to turn OCR off. "disabled" is accepted as a synonym for
    # suppressing the *outbound* provider while local OCR keeps working --
    # that is what render.test.yaml means by it.
    OCR_PROVIDER: str = "local"

    # The buyer's own trading names, comma separated. Used to tell the buyer
    # from the supplier when reading a scanned document: the issuer's name is
    # in the masthead, except on paperwork the buyer itself issued, where the
    # masthead is the buyer. Left empty, the registered companies are used.
    # It lives here rather than in the parser so no client name is written
    # into application code.
    OWN_COMPANY_NAMES: str = ""
    # Google Cloud Vision credentials.
    # Option A (recommended for Render/cloud): paste the full service-account JSON here.
    # Option B: path to credentials JSON file (relative to hmh-backend/ or absolute).
    # GOOGLE_CREDENTIALS_JSON takes precedence over GOOGLE_APPLICATION_CREDENTIALS.
    GOOGLE_CREDENTIALS_JSON: str = ""
    GOOGLE_APPLICATION_CREDENTIALS: str = ""

    # ── AI Document Import & Reconciliation Engine ────────────────────────────
    # The engine degrades gracefully: with no ANTHROPIC_API_KEY it still ingests,
    # stores and tracks documents, falling back to the deterministic parser, and
    # every document lands in human review rather than auto-posting.
    AI_IMPORT_ENABLED: bool = True
    AI_IMPORT_MODEL: str = "claude-opus-5-5"
    AI_IMPORT_TIMEOUT_SECONDS: float = 120.0
    # Output budget per extraction. Thinking shares this budget on the current
    # Opus/Sonnet models, so it must leave room for both.
    AI_IMPORT_MAX_OUTPUT_TOKENS: int = 16000
    # 20 MB, not 25: base64 inflates a file by 4/3, and the provider caps a
    # request at 32 MB. A 25 MB upload encodes to ~33 MB and would be accepted
    # here only to fail at the provider every time.
    AI_IMPORT_MAX_UPLOAD_MB: int = 20
    AI_IMPORT_MAX_FILES_PER_BATCH: int = 50
    # Malware scanning. HMH has no scanner today, so this is the integration
    # point: point AI_IMPORT_SCAN_URL at a service that takes the bytes and
    # answers whether they are infected. Content-type verification against the
    # file's own magic bytes always runs and needs no configuration.
    AI_IMPORT_SCAN_ENABLED: bool = False
    AI_IMPORT_SCAN_URL: str = ""
    AI_IMPORT_SCAN_TIMEOUT_SECONDS: float = 30.0
    # An unreachable scanner is not evidence a file is clean, so the default
    # is to refuse the upload. Set true only if uploads must continue anyway.
    AI_IMPORT_SCAN_FAIL_OPEN: bool = False
    # Worker: how often the in-process loop drains, how many documents per pass,
    # and how long a RUNNING job may hold its lock before another worker
    # reclaims it (crash/restart recovery).
    AI_IMPORT_WORKER_ENABLED: bool = True
    AI_IMPORT_WORKER_INTERVAL_SECONDS: int = 20
    AI_IMPORT_WORKER_BATCH_SIZE: int = 3
    AI_IMPORT_JOB_STALE_MINUTES: int = 15
    AI_IMPORT_JOB_MAX_ATTEMPTS: int = 3
    AI_IMPORT_RETRY_BACKOFF_SECONDS: int = 60
    # Auto-posting is opt-in. While false, an AUTO_ELIGIBLE document still stops
    # at READY_TO_POST and waits for a human to press post.
    AI_IMPORT_AUTO_POST_ENABLED: bool = False
    # Confidence floor for AUTO_ELIGIBLE. Necessary but never sufficient —
    # the deterministic preconditions in ai_import_policy_service also apply.
    AI_IMPORT_MIN_AUTO_CONFIDENCE: float = 0.85
    # Documents older than this are purged by the retention job when it is run.
    AI_IMPORT_RETENTION_DAYS: int = 2555  # ~7 years, SA tax record retention

    # Alert thresholds — read by alert_scan and reactive alert logic
    LOW_STOCK_THRESHOLD:              float = 5.0    # items below this trigger LOW_STOCK alert
    BOQ_VARIANCE_ALERT_PCT:           float = 10.0   # BOQ usage variance % that triggers BOQ_VARIANCE alert
    PENDING_MR_DAYS:                  int   = 5      # MR pending longer than this triggers REQUEST_PENDING_TOO_LONG
    PAYMENT_DUE_DAYS:                 int   = 3      # days before due date to fire PAYMENT_DUE alert
    RECONCILIATION_VARIANCE_THRESHOLD: float = 1.0   # rand amount diff above this flags VARIANCE_DETECTED

    # CORS — comma-separated allowed origins
    # Render env var should set the production domain(s)
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173,https://app.hmhgroup.co.za"
    # Public browser URL used for absolute links in notification emails.
    FRONTEND_BASE_URL: str = ""

    # Rate limiting
    #
    # RATE_LIMIT_PER_MINUTE is NOT IMPLEMENTED. There is no general per-request
    # limiter; only /auth/login, /auth/refresh and the OCR endpoints are
    # limited. It is left declared so that a deployment already setting it does
    # not fail to start, but setting it has no effect. Do not add it to a new
    # environment expecting it to do something.
    RATE_LIMIT_PER_MINUTE: int = 100
    # Applies to /auth/login and /auth/refresh together, per IP, per minute.
    # The sign-in flow uses both, so one person signing in costs two. Behind a
    # single NATed office address this is a whole-company budget, not a
    # per-person one: at 10 it runs out after about five people in the same
    # minute, and each of them is refused with a 429.
    AUTH_RATE_LIMIT_PER_MINUTE: int = 10

    # WhatsApp Cloud API
    WHATSAPP_ENABLED: bool = False
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_APP_SECRET: str = ""     # Meta App Secret — used for X-Hub-Signature-256 HMAC verification
    WHATSAPP_VERIFY_TOKEN: str = "hmh_verify_token"
    WHATSAPP_API_VERSION: str = "v25.0"
    WHATSAPP_TEST_TO: str = ""

    # WhatsApp alert templates (used when 24-hour conversation window is closed)
    # Legacy: WHATSAPP_ALERT_TEMPLATE_NAME may be "daily_tpl, alert_tpl" (comma-separated).
    # The model_validator auto-splits it — first part → DAILY_SUMMARY, second → ALERT.
    WHATSAPP_ALERT_TEMPLATE_NAME: str = ""           # e.g. "hmh_alert_notification"
    WHATSAPP_DAILY_SUMMARY_TEMPLATE_NAME: str = ""   # e.g. "hmh_daily_summary"
    WHATSAPP_ALERT_TEMPLATE_LANGUAGE: str = "en_US"

    # WhatsApp cost optimization
    WHATSAPP_COST_OPTIMIZATION_ENABLED: bool = True
    WHATSAPP_SUMMARY_INTERVAL_MINUTES: int = 0       # delay MEDIUM/LOW alerts by this many minutes (0 = immediate)
    WHATSAPP_QUIET_HOURS_ENABLED: bool = False
    WHATSAPP_QUIET_HOURS_START: str = "20:00"        # UTC; wrap-midnight supported (e.g. 20:00–07:00)
    WHATSAPP_QUIET_HOURS_END: str = "07:00"
    WHATSAPP_MAX_ALERTS_PER_HOUR_PER_RECIPIENT: int = 10
    WHATSAPP_TEST_PHONE_NUMBER: str = ""             # used by scripts/test_whatsapp_template.py

    # Number of {{body}} variables in the alert template.
    # Set this to match your approved Meta template exactly.
    # 0 = template has no body variables (send without components).
    # 2 = template has {{1}} and {{2}} (title + message) — most common.
    WHATSAPP_ALERT_TEMPLATE_BODY_VAR_COUNT: int = 2

    # Internal cron secret — used by the /api/v1/internal/process-notifications endpoint.
    # Set this to a strong random string in Render env vars; used by the Render cron job.
    # If empty, the internal cron endpoint is disabled.
    CRON_SECRET: str = ""

    # Alert escalation
    CRITICAL_ALERT_MAX_ATTEMPTS: int = 5
    CRITICAL_ALERT_FIRST_REMINDER_MINUTES: int = 5
    HIGH_ALERT_MAX_ATTEMPTS: int = 2
    HIGH_ALERT_FIRST_REMINDER_MINUTES: int = 15

    # ── SMTP / Email ──────────────────────────────────────────────────────────
    # CANONICAL fields (use these in .env):
    SMTP_ENABLED: bool = False
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USE_SSL: bool = False     # True → SMTP_SSL on port 465; False → STARTTLS on port 587
    SMTP_USERNAME: str = ""        # Gmail address — PREFERRED field name
    SMTP_PASSWORD: str = ""        # App password (spaces stripped automatically)
    SMTP_FROM_EMAIL: str = ""      # Defaults to SMTP_USERNAME if blank
    SMTP_FROM_NAME: str = "HMH Procurement"
    PROCUREMENT_EMAIL_CC: str = ""
    PROCUREMENT_EMAIL_BCC: str = ""

    # ALIAS fields — pydantic-settings reads these from .env just like any other field.
    # The model_validator below maps them to the canonical fields above.
    SMTP_USER: str = ""            # alias for SMTP_USERNAME (many tutorials use this)
    GMAIL_USER: str = ""           # alias for SMTP_USERNAME
    GMAIL_APP_PASSWORD: str = ""   # alias for SMTP_PASSWORD
    EMAIL_FROM: str = ""           # alias for SMTP_FROM_EMAIL

    # Explicit mock-mode flag — set EMAIL_MOCK_MODE=true to block real sends in staging
    EMAIL_MOCK_MODE: bool = False

    # IMAP / Gmail inbox reader
    IMAP_ENABLED: bool = False
    IMAP_HOST: str = "imap.gmail.com"
    IMAP_PORT: int = 993
    IMAP_USERNAME: str = ""
    IMAP_PASSWORD: str = ""

    @model_validator(mode="after")
    def resolve_smtp_aliases_and_clean(self) -> "Settings":
        """
        Map alias fields → canonical fields, strip password spaces, apply defaults.
        pydantic-settings reads alias fields from .env automatically since they're
        declared as model fields — no need for os.getenv().
        """
        # ── Username: SMTP_USER / GMAIL_USER → SMTP_USERNAME ─────────────
        if not self.SMTP_USERNAME:
            self.SMTP_USERNAME = self.SMTP_USER or self.GMAIL_USER or ""

        # ── Password: GMAIL_APP_PASSWORD → SMTP_PASSWORD ──────────────────
        if not self.SMTP_PASSWORD:
            self.SMTP_PASSWORD = self.GMAIL_APP_PASSWORD or ""

        # ── Strip spaces (Gmail app passwords are shown with spaces) ───────
        if self.SMTP_PASSWORD:
            self.SMTP_PASSWORD = self.SMTP_PASSWORD.replace(" ", "")
        if self.IMAP_PASSWORD:
            self.IMAP_PASSWORD = self.IMAP_PASSWORD.replace(" ", "")

        # ── Defaults from username ─────────────────────────────────────────
        if not self.SMTP_FROM_EMAIL:
            self.SMTP_FROM_EMAIL = self.EMAIL_FROM or self.SMTP_USERNAME
        if not self.IMAP_USERNAME:
            self.IMAP_USERNAME = self.SMTP_USERNAME
        if not self.IMAP_PASSWORD:
            self.IMAP_PASSWORD = self.SMTP_PASSWORD

        # ── WhatsApp template name split (backward compat) ─────────────────
        # Old .env: WHATSAPP_ALERT_TEMPLATE_NAME=hmh_daily_summary, hmh_alert_notification
        # If a comma is present, treat the first part as the daily summary template
        # and the second part as the alert template name.
        raw_tpl = self.WHATSAPP_ALERT_TEMPLATE_NAME
        if "," in raw_tpl:
            parts = [p.strip() for p in raw_tpl.split(",", 1)]
            if not self.WHATSAPP_DAILY_SUMMARY_TEMPLATE_NAME:
                self.WHATSAPP_DAILY_SUMMARY_TEMPLATE_NAME = parts[0]
            self.WHATSAPP_ALERT_TEMPLATE_NAME = parts[1]

        return self

    @model_validator(mode="after")
    def validate_production_storage(self) -> "Settings":
        """Outside development/test, Fuel evidence and attachment uploads must use
        private, persistent storage (Supabase) — never the local disk fallback,
        which is ephemeral on most hosts and served unauthenticated via /uploads."""
        if not _is_development_like(self.APP_ENV) and not (self.SUPABASE_URL and self.SUPABASE_SERVICE_KEY):
            raise ValueError(
                "SUPABASE_URL and SUPABASE_SERVICE_KEY must both be configured outside development/test "
                "environments — production must not silently fall back to local disk storage for Fuel "
                "evidence and other attachments."
            )
        return self

    @model_validator(mode="after")
    def validate_frontend_base_url(self) -> "Settings":
        """Normalize an origin-only frontend URL and reject unsafe deployment values."""
        development_like = _is_development_like(self.APP_ENV)
        raw = self.FRONTEND_BASE_URL.strip()
        if not raw:
            if not development_like:
                raise ValueError("FRONTEND_BASE_URL must be configured outside development/test environments")
            raw = "http://localhost:5173"
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("FRONTEND_BASE_URL must be an absolute http(s) origin")
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("FRONTEND_BASE_URL must contain only the public origin, without credentials, path, query or fragment")
        hostname = (parsed.hostname or "").lower()
        if not development_like:
            if hostname in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("FRONTEND_BASE_URL cannot point to localhost outside development/test environments")
            if parsed.scheme != "https":
                raise ValueError("FRONTEND_BASE_URL must use https outside development/test environments")
        self.FRONTEND_BASE_URL = f"{parsed.scheme.lower()}://{parsed.netloc.rstrip('/')}"
        return self

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def procurement_cc_list(self) -> List[str]:
        return [e.strip() for e in self.PROCUREMENT_EMAIL_CC.split(",") if e.strip()]

    @property
    def procurement_bcc_list(self) -> List[str]:
        return [e.strip() for e in self.PROCUREMENT_EMAIL_BCC.split(",") if e.strip()]

    @property
    def smtp_sender_address(self) -> str:
        return self.SMTP_FROM_EMAIL or self.SMTP_USERNAME

    @property
    def email_mock_active(self) -> bool:
        """True when email should be mocked (not really sent)."""
        return self.EMAIL_MOCK_MODE or not self.SMTP_ENABLED

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.lower() == "production"

    @field_validator("SECRET_KEY")
    @classmethod
    def secret_key_must_be_long(cls, v: str) -> str:
        if len(v) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        return v

    @model_validator(mode="after")
    def validate_production_secret_key(self) -> "Settings":
        """
        Production must not sign tokens with a secret anybody can read.

        The length check above is not enough on its own, and that is the whole
        point of this one: the development default is 59 characters, so it
        passes a 32-character minimum comfortably. A deploy that simply never
        set SECRET_KEY would therefore boot in production and sign every access
        and refresh token with a value printed in this repository -- which means
        anyone could mint a token for any user, including an owner.

        Nothing caught that. It is checked here rather than at the call site
        because configuration is the only place that sees the value, and it
        fails the boot rather than warning: a service that cannot be trusted to
        authenticate should not start.

        Development, test and staging are exempt so the defaults stay
        convenient, and CI sets APP_ENV=test deliberately.
        """
        if _is_development_like(self.APP_ENV):
            return self

        secret = self.SECRET_KEY.strip()
        lowered = secret.lower()

        # The committed default, and the shapes a placeholder takes. Matching on
        # substrings as well as the exact value because the realistic mistake is
        # editing the default rather than replacing it.
        giveaways = (
            "dev_secret",
            "change_before_production",
            "changeme",
            "change-me",
            "not-a-real-secret",
            "not_a_real_secret",
            "placeholder",
            "your-secret",
            "secret-key-here",
        )
        if secret == _DEV_SECRET_KEY_DEFAULT or any(g in lowered for g in giveaways):
            raise ValueError(
                "SECRET_KEY is still a development placeholder. Outside "
                "development it signs every access and refresh token, so a "
                "value published in the repository would let anyone mint a "
                "token for any user. Set SECRET_KEY to a long random string "
                "(for example `python -c \"import secrets; "
                "print(secrets.token_urlsafe(64))\"`). Rotating it signs out "
                "every current session, which is expected."
            )

        # A single repeated character passes a length check and is not a secret.
        if len(set(secret)) < 8:
            raise ValueError(
                "SECRET_KEY has too little variety to be a real secret. Use a "
                "long random string."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance. Use this everywhere instead of Settings()."""
    return Settings()


# Module-level singleton
settings = get_settings()
