#!/usr/bin/env bash
#
# Run one group of browser audit specs against a throwaway database.
#
# Why groups
# ----------
# The eight audit specs cannot share one database. Their fixtures are mutually
# exclusive: pending-charges wants the mixed batch seeded against an empty
# database, while full-system-audit wants the connected demo, whose extra
# projects and documents are exactly what breaks pending-charges. So each group
# gets its own freshly rebuilt database, and running two groups at once against
# the same one produces failures that look like spec defects and are not.
#
# What this encodes, all of it learned the hard way
# ------------------------------------------------
#   * One password seeds the account and is passed as AUDIT_PASSWORD, so the
#     suite does not depend on a literal in a seed script.
#   * The credential is proved over HTTP before any spec runs. auth_service
#     locks an account for 30 minutes after 5 failed attempts and every spec
#     logs in per case, so one transient failure burns the budget and every
#     later case fails at waitForURL with no hint why. One request up front
#     turns that from a mystery into a line of output. The lockout is not
#     weakened.
#   * Playwright is run as hmh-frontend/node_modules/.bin/playwright from
#     hmh-frontend. Two copies are installed and the specs import `test`
#     through tests/support/local-only.mjs, which Node resolves against the
#     spec's own directory -- so launching the runner from anywhere else, or
#     through npx, makes the two copies disagree ("Playwright Test did not
#     expect test.beforeEach() to be called here", then "No tests found") and
#     nothing runs while the command still looks busy.
#   * AUTH_RATE_LIMIT_PER_MINUTE is raised for the throwaway stack. At the
#     product default of 10 per IP per minute, a group's own sign-ins
#     exhaust it and cases fail on the login screen, looking for all the
#     world like defects in the feature under test.
#   * DEBUG is forced off. The repo's own hmh-backend/.env sets it true, and
#     SQLAlchemy echo then stalls the event loop badly enough to drop
#     connections -- which surfaces as a login that never returns.
#   * The frontend is rebuilt with VITE_API_BASE_URL pointing at the local
#     backend. A build without it points dist at the production API, and
#     `vite preview` serves dist -- so a later verification build silently
#     repoints the suite at production.
#   * main.py hardcodes only ports 5173 and 3000 as local CORS origins, so the
#     preview origin has to be named in CORS_ORIGINS or every login fails
#     silently with no CORS message in the Playwright output.
#
# Usage:
#   scripts/run-audit-group.sh procurement|mr-email|step6|fuel|vehicle|full
#
# Environment (all optional):
#   PGPORT_AUDIT  throwaway PostgreSQL port      (default 55436)
#   PGUSER_AUDIT  role                           (default hmh)
#   PGPASS_AUDIT  password                       (no default: export it)
#   API_PORT      local backend port             (default 8190)
#   WEB_PORT      preview port                   (default 4190)
#   AUDIT_SHOTS   screenshot directory           (default a temp directory)
set -u

GROUP="${1:-}"
case "$GROUP" in
  procurement|mr-email|step6|fuel|vehicle|full) ;;
  *) echo "usage: $0 procurement|mr-email|step6|fuel|vehicle|full" >&2; exit 2;;
esac

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/hmh-backend"
FRONTEND="$ROOT/hmh-frontend"

PGPORT_AUDIT="${PGPORT_AUDIT:-55436}"
PGUSER_AUDIT="${PGUSER_AUDIT:-hmh}"
API_PORT="${API_PORT:-8190}"
WEB_PORT="${WEB_PORT:-4190}"
DB=hmh_audit
CONTAINER="${PG_CONTAINER:-hmh-phase2-test}"

if [ -z "${PGPASS_AUDIT:-}" ]; then
  echo "Set PGPASS_AUDIT to the throwaway database's password." >&2
  echo "It is the container's own POSTGRES_PASSWORD; read it from the" >&2
  echo "container rather than hardcoding it:" >&2
  echo "  export PGPASS_AUDIT=\$(docker exec $CONTAINER printenv POSTGRES_PASSWORD)" >&2
  exit 2
fi

export DATABASE_URL="postgresql+psycopg2://${PGUSER_AUDIT}:${PGPASS_AUDIT}@localhost:${PGPORT_AUDIT}/${DB}"
export APP_ENV=development
# hmh-backend/.env carries DEBUG=true for local work, and pydantic loads it
# because this script runs uvicorn from that directory. DEBUG turns on
# SQLAlchemy echo, which writes every statement to stdout synchronously from
# inside the event loop -- 13.7MB in a five-minute run, measured. Under four
# Playwright workers that stalls uvicorn enough to drop connections, and a
# dropped login looks exactly like a failing spec: `waitForURL` times out
# after thirty seconds with no clue why. Environment beats .env, so override
# it here and let the suite measure the application instead of the logger.
export DEBUG=false
# The login rate limiter is 10 /auth/login + /auth/refresh calls per IP per
# minute, and every spec signs in per case while the sign-in flow calls both
# endpoints -- so a 36-case group spends about 72 of them in five minutes and
# runs out repeatedly. The refused cases then sit on the login screen until
# `waitForURL` gives up after thirty seconds, which reads as a failure of
# whatever that case was testing. Three consecutive runs failed three
# different sets of cases this way before the cause was found.
#
# This raises the limit for the throwaway stack only. It does not weaken the
# product default, which stays at 10 in app/core/config.py, and the limiter
# is still running here -- a spec that somehow sent thousands would still be
# refused.
export AUTH_RATE_LIMIT_PER_MINUTE=1000
export AI_IMPORT_ENABLED=true
export AI_IMPORT_AUTO_POST_ENABLED=false
export SECRET_KEY="${SECRET_KEY:-audit-only-not-a-real-secret-000000000000}"
export CORS_ORIGINS="http://127.0.0.1:${WEB_PORT},http://localhost:${WEB_PORT}"
export PYTHONIOENCODING=utf-8

# One value, both sides of the run. Generated per run unless supplied, so a
# failed run cannot leave a known password behind on a database somebody keeps.
export HMH_SEED_OWNER_PASSWORD="${HMH_SEED_OWNER_PASSWORD:-Audit-$(date +%s)-$RANDOM!aA}"
export AUDIT_EMAIL="${AUDIT_EMAIL:-admin@hmhgroup.com}"
export AUDIT_PASSWORD="$HMH_SEED_OWNER_PASSWORD"
export AUDIT_BASE_URL="http://127.0.0.1:${WEB_PORT}"
export AUDIT_BACKEND_ORIGIN="http://127.0.0.1:${API_PORT}"
export AUDIT_SHOTS="${AUDIT_SHOTS:-${TMPDIR:-/tmp}/hmh-audit-$GROUP}"
export SYSTEM_AUDIT_SHOTS="$AUDIT_SHOTS"
mkdir -p "$AUDIT_SHOTS"

say() { echo "=== $* ==="; }
psql_q() { docker exec -i "$CONTAINER" psql -U "$PGUSER_AUDIT" -d postgres -c "$1" >/dev/null; }

say "freeing ports $API_PORT and $WEB_PORT"
for port in "$API_PORT" "$WEB_PORT"; do
  pid=$(netstat -ano 2>/dev/null | grep LISTENING | grep ":${port} " | awk '{print $NF}' | head -1)
  if [ -n "${pid:-}" ]; then
    taskkill //PID "$pid" //F >/dev/null 2>&1 || kill "$pid" 2>/dev/null || true
  fi
done

say "rebuilding $DB"
psql_q "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='$DB' AND pid <> pg_backend_pid();"
psql_q "DROP DATABASE IF EXISTS \"$DB\";"
psql_q "CREATE DATABASE \"$DB\";" || exit 1

say "migrating to head"
(cd "$BACKEND" && python -m alembic upgrade head >/dev/null) || { echo "migration failed" >&2; exit 1; }

say "seeding the owner and the group fixtures"
(cd "$BACKEND" && python scripts/seed_owner.py >/dev/null 2>&1)
case "$GROUP" in
  procurement)
    (cd "$BACKEND" && python scripts/seed_external_procurement_audit.py >/dev/null 2>&1)
    (cd "$BACKEND" && python scripts/seed_mixed_batch_demo.py >/dev/null 2>&1)
    SPECS="tests/audit/external-procurement.spec.mjs tests/audit/money-position.spec.mjs tests/audit/batch-review.spec.mjs tests/audit/pending-charges.spec.mjs"
    ;;
  mr-email)
    # Its own group, not folded into `procurement`, for the reason at the top
    # of this file: the procurement group seeds the mixed batch and the
    # external-procurement fixture, and this spec needs an approved material
    # request with no email log -- MR-DEMO-001 -- which is the state that parks
    # a request on step 3. Sharing a database would have one fixture undo the
    # other.
    (cd "$BACKEND" && python scripts/seed_procurement_demo.py >/dev/null 2>&1)
    SPECS="tests/audit/skip-supplier-email.spec.mjs"
    ;;
  step6)
    # Its own group, for the same reason mr-email is: this fixture needs a
    # request with purchase orders and *no* invoices, and seed_procurement_demo
    # takes its only such request all the way to INV-DEMO-001. Sharing a
    # database would have one fixture undo the other.
    (cd "$BACKEND" && python scripts/seed_step6_invoice_audit.py >/dev/null 2>&1)
    SPECS="tests/audit/step6-invoice.spec.mjs"
    ;;
  fuel)
    (cd "$BACKEND" && python scripts/seed_fuel_storage_audit.py >/dev/null 2>&1)
    SPECS="tests/audit/fuel-storage-manage.spec.mjs"
    ;;
  vehicle)
    (cd "$BACKEND" && python scripts/seed_vehicle_cost_audit.py >/dev/null 2>&1)
    SPECS="tests/audit/vehicle-cost-delete.spec.mjs tests/audit/cost-editing.spec.mjs"
    ;;
  full)
    (cd "$BACKEND" && python scripts/seed_hmh_connected_demo.py >/dev/null 2>&1)
    echo "NOTE: ten of full-system-audit's cases need a fixture no committed"
    echo "      seeder provides. See docs/BROWSER_SUITE_STATUS.md for exactly"
    echo "      what, and that none of it is client data."
    SPECS="tests/audit/full-system-audit.spec.mjs"
    ;;
esac

say "starting the backend on $API_PORT"
(cd "$BACKEND" && python -m uvicorn main:app --host 127.0.0.1 --port "$API_PORT" \
   >"$AUDIT_SHOTS/backend.log" 2>&1 &)
ready=""
for _ in $(seq 1 40); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${API_PORT}/health" 2>/dev/null)" = "200" ]; then
    ready=yes; break
  fi
  sleep 1
done
[ -n "$ready" ] || { echo "backend did not come up; see $AUDIT_SHOTS/backend.log" >&2; exit 1; }

say "proving the credential before any spec runs"
if curl -s -m 20 -X POST "http://127.0.0.1:${API_PORT}/api/v1/auth/login" \
     -H "Content-Type: application/json" \
     --data "{\"email\":\"$AUDIT_EMAIL\",\"password\":\"$AUDIT_PASSWORD\"}" \
   | grep -q access_token; then
  echo "login OK -- a failure from here is not a credential problem"
else
  echo "LOGIN FAILED. Stopping before the suite burns the five attempts the" >&2
  echo "lockout allows and makes every later case look like a regression." >&2
  exit 1
fi

say "building the frontend against the local API"
(cd "$FRONTEND" && VITE_API_BASE_URL="http://127.0.0.1:${API_PORT}/api/v1" \
   npm run build >"$AUDIT_SHOTS/build.log" 2>&1) \
  || { echo "build failed; see $AUDIT_SHOTS/build.log" >&2; exit 1; }

say "serving dist on $WEB_PORT"
(cd "$FRONTEND" && npx vite preview --host 127.0.0.1 --port "$WEB_PORT" --strictPort \
   >"$AUDIT_SHOTS/preview.log" 2>&1 &)
for _ in $(seq 1 20); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' "$AUDIT_BASE_URL/" 2>/dev/null)" = "200" ] && break
  sleep 1
done

say "running $GROUP"
cd "$FRONTEND" && ./node_modules/.bin/playwright test \
  --config playwright.audit.config.mjs $SPECS --reporter=line
status=$?
say "done: $GROUP (exit $status); screenshots in $AUDIT_SHOTS"
exit $status
