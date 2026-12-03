# HMH Construction OS — Runbook

## Quick Start (local dev)

```cmd
cd hmh-backend

# 1. Start database
docker compose up -d db

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create/migrate schema
python scripts/create_db.py

# 4. Seed owner account
python scripts/seed_owner.py

# 5. Seed connected demo data
python scripts/seed_hmh_connected_demo.py

# 6. Start backend
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

```cmd
cd hmh-frontend
npm install
npm run dev
```

Open: http://localhost:5173

---

## Login Accounts

| Role | Email |
|------|-------|
| Owner | admin@hmhgroup.com |
| Office | office@hmhgroup.com |
| Site | site@hmhgroup.com |

Passwords are not listed here, and the seed scripts no longer carry them.
Choose them when you seed:

```cmd
set HMH_SEED_OWNER_PASSWORD=...
set HMH_SEED_OFFICE_PASSWORD=...
set HMH_SEED_SITE_PASSWORD=...
python scripts/seed_owner.py
python scripts/seed_hmh_connected_demo.py
```

Leave any of them unset and that account gets a generated password, written
to the file named by `HMH_SEED_CREDENTIAL_FILE` (default `.seed-credentials`
in the working directory) and flagged so the account must change it at first
sign-in. The scripts print the path, never the password. Delete that file
once you have read it.

The browser audit specs read `AUDIT_EMAIL` and `AUDIT_PASSWORD` from the
environment, so set those to whatever you seeded.

### Rotating the owner password

`seed_owner.py` no longer resets an existing account's password. To change
one deliberately:

```cmd
set HMH_SEED_OWNER_PASSWORD=...
python scripts/seed_owner.py --reset-password
```

Against a non-local database the script refuses unless the password is
supplied that way, because resetting a live administrator's credentials is
not something a seed script should do on its own.

### Rotating the production owner password

Read this first: the password these scripts used to carry is **in this
repository's published history** and cannot be taken out of it without
rewriting shared history. Separately, `main.py` runs `seed_owner.py` on
startup whenever `RUN_STARTUP_SEED=true`, and the old script *reset* the
account every time it ran — and its own comment says the flag was meant to be
"enabled only long enough to seed production once". So it is reasonable to
assume the published value is, or has been, the live owner password.

Deciding whether to rotate is the account owner's call, not a deployment
step, which is why nothing here does it. When you decide to:

1. **Check the flag first.** In the Render dashboard, confirm
   `RUN_STARTUP_SEED` is unset or `false` on `hmh-backend`. If it is `true`,
   turn it off before anything else: otherwise the next deploy would have
   reset the password again. (The current code also declines when `APP_ENV` is
   production, but the running deployment may predate that.)
2. **Change it through the application**, signed in as the owner, using the
   normal password-change screen. That writes one `password_hash` and leaves
   the audit trail the application writes for any credential change.
3. **Do not use a seed script against production.** It would work with
   `HMH_SEED_OWNER_PASSWORD` set, and it is still the wrong tool: a seeder
   also normalises role, active flag and lockout fields, so it can quietly
   undo a deliberate account state.
4. **Then check the deploy logs.** The old script printed the password to
   stdout, so any deploy that ran it put the value in Render's log. Those logs
   are the second place the old password lives; rotating without clearing or
   expiring them leaves it readable.
5. **Revoking existing sessions is not supported, and this is the honest
   position.** Access and refresh tokens are stateless JWTs: `create_refresh_token`
   signs a payload and nothing records it, so there is no list to revoke from
   and no per-user token version to bump. A token issued with the old password
   stays valid until it expires.

   The only lever that invalidates tokens is rotating `SECRET_KEY`, and it is
   blunt: it signs out **every user on the system at once**, not just the
   account being rotated. Whether that is worth doing depends on whether you
   believe the password was used. If you do, rotate `SECRET_KEY` in the same
   maintenance window and expect everyone to sign in again. If you do not,
   change the password and let the outstanding tokens expire — and shorten
   `ACCESS_TOKEN_EXPIRE_MINUTES` / `REFRESH_TOKEN_EXPIRE_DAYS` first if the
   current window is longer than you are comfortable with.

   Per-session revocation would need a token identifier recorded server side,
   or a `token_version` on the user that the dependency checks. Neither exists;
   adding one is a feature, not part of this rotation.

6. **Tell anyone who signs in with it.** There is one owner account and the
   browser audit suite authenticates as it — the suite takes its credential
   from `AUDIT_PASSWORD`, so that environment variable needs the new value
   too.

Affected environment: production only. Development and test databases are
disposable and are reseeded with a generated password.

---

## Run Automated Tests

```cmd
cd hmh-backend
pytest -q
```

Run specific flow:
```cmd
pytest tests/test_procurement_flow.py -v
pytest tests/test_stock_issue_to_lot.py -v
pytest tests/test_invoice_proof_pack.py -v
pytest tests/test_jobcard_approval.py -v
pytest tests/test_stage_tracking.py -v
```

Use a separate test DB (recommended):
```cmd
TEST_DATABASE_URL=postgresql://hmh:hmhdev@127.0.0.1:55432/hmh_test pytest -q
```

---

## Run End-to-End Script

```cmd
cd hmh-backend
python scripts/test_end_to_end.py
```

Against a different server:
```cmd
python scripts/test_end_to_end.py --base-url http://your-server:8000/api/v1
```

---

## Demo Flow (manual test)

1. **Owner dashboard** (`/owner`) — spend, alerts, pending approvals
2. **Projects → Cornubia → Lots** — 6 lots, each with BOQ icon
3. **Lot 1** → BOQ: 8/10 bags used (green bar)
4. **Lot 2** → BOQ: 20/10 bags OVER (red bar, alert present)
5. **Procurement → MR-001** → CONVERTED_TO_PO → PO-001 → email mock sent
6. **Procurement → MR-002** → PENDING_APPROVAL, Over BOQ flagged
7. **Deliveries → DEL-001** → 8/8 received, signed
8. **Deliveries → DEL-002** → 150/200 bags PARTIAL
9. **Reconciliation → INV-BZ-001** → Proof Pack → MATCHED ✓
10. **Reconciliation → INV-BZ-002** → Proof Pack → QUANTITY_MISMATCH ✗
11. **Alerts** → 2 open alerts, WhatsApp queue shows MOCK_SENT
12. **Labour → JC-LAB-001** → SITE_APPROVED → office approve → payment approve → paid
13. **Vehicles** → Hilux → tyre R2,800 + fuel R1,200

---

## Environment Variables (.env)

```
DATABASE_URL=postgresql://hmh:hmhdev@127.0.0.1:55432/hmh_system
SECRET_KEY=<64 char random string>
DEBUG=true
SMTP_ENABLED=false          # set true + credentials for real email
WHATSAPP_ENABLED=false      # set true + Meta credentials for real WhatsApp
WHATSAPP_PHONE_NUMBER_ID=
WHATSAPP_ACCESS_TOKEN=
WHATSAPP_VERIFY_TOKEN=hmh_verify_token
```

---

## Production Deployment (Render)

1. Set `DATABASE_URL` to Render PostgreSQL internal URL
2. Set `SECRET_KEY` to 64-char random string
3. Set `CORS_ORIGINS` to your Vercel frontend URL
4. Start Command is fail-closed via `render.yaml`: `alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT`. If overriding it in the Render dashboard, keep this exact sequence — the app no longer runs migrations from an in-process startup hook, so a bare `uvicorn ...` command would serve traffic against an un-migrated schema.
5. Set `RUN_STARTUP_SEED=true` for first deploy only (seeds owner account)
6. Set `SUPABASE_URL` + `SUPABASE_SERVICE_KEY` — **required** outside development/test as of 2026-08-03; startup now fails without them (`Settings.validate_production_storage`). Two buckets are needed in the Supabase project:
   - `hmh-uploads` — public: **true** (legacy: delivery notes/signatures, stock usage evidence, stage photos, generated MR/PO PDFs)
   - `hmh-evidence-private` (or your `SUPABASE_PRIVATE_BUCKET` value) — public: **false** (Fuel evidence and generic `/attachments/upload` records; served only via signed URLs through `GET /attachments/{id}/download`)
   Confirm both are correctly configured after deploy with `GET /admin/storage-status` (OWNER only) before relying on Fuel evidence capture.

---

## Known Limitations

- `stock_balances` materialized view must be refreshed manually after bulk imports
  (`REFRESH MATERIALIZED VIEW stock_balances;` in psql)
- WhatsApp meta templates need pre-approval (use MOCK mode for demo)
- Photo/signature capture stores to local disk — swap `UPLOAD_DIR` for S3/R2 in production
- OCR extraction not yet implemented — users manually correct delivery note data
