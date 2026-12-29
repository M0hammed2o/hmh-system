# HMH TEST Environment Runbook

**This is the permanent customer-demonstration environment. Reuse it: refresh
its data before a demonstration instead of deleting and recreating it.**

It runs the production source tree on separate services and data stores:

```
test.hmhgroup.co.za
  -> Vercel frontend (deploys automatically from main)
  -> hmh-test-backend.onrender.com (Render, srv-dcpnocfb9u1s7385n66g, manual deploy)
  -> Supabase project hmh-test, ref agihftzrdoamlvmwxjsb (TEST only)
```

The production backend and database are not part of this chain. The frontend
shows a persistent `TEST ENVIRONMENT` badge.

## Configuration

The backend was created by hand in Render on 2026-12-29, not from
`render.test.yaml`; that file records the intended variable values.

1. Secrets are set only in the Render dashboard:
   - `DATABASE_URL`: the TEST project's **session-mode** pooler URL on port
     5432. Render is IPv4-only; do not use the direct IPv6 hostname.
   - `SECRET_KEY`: a random 64+ character TEST-only value.
   - `SUPABASE_SERVICE_KEY`: a TEST project secret key (`sb_secret_...`). A
     legacy `service_role` key also works, but Supabase is retiring those.
     After changing it, run `python scripts/verify_supabase_storage.py`: with a
     refused key a TEST backend saves uploads to temporary disk without
     reporting an error to the user.
2. Storage needs `hmh-uploads` (public) and `hmh-evidence-private` (private).
3. `/health`, `/health/db` and `/health/ready` should all return 200, with
   `env=test` and `migration_in_sync=true`.
4. Email, IMAP and WhatsApp stay disabled: `SMTP_ENABLED=false`,
   `EMAIL_MOCK_MODE=true`, `IMAP_ENABLED=false`, `WHATSAPP_ENABLED=false`.
5. Never add **production** email, WhatsApp, Google, Anthropic or webhook
   secrets to either TEST service.

   One deliberate exception, added for the AI Document Import pilot: TEST may
   hold an Anthropic API key, because measuring extraction accuracy is the
   whole point of the pilot and cannot be done without one. It must be a
   **separate key issued for TEST**, with its own spend limit, revocable
   independently — never the production key. Everything else on this list
   stands. See `docs/AI_DOCUMENT_IMPORT_PILOT.md`.

## Refresh the TEST data

Dates are relative to the day the seeder runs, so refresh shortly before a
demonstration. **This erases everything entered in the TEST environment.**

Run from `hmh-backend`. Load the secret values from a private file outside the
repository; never type them into a shared terminal or a chat:

```powershell
$env:APP_ENV = "test"
$env:NODE_ENV = "test"
$env:HMH_TEST_SUPABASE_REF = "agihftzrdoamlvmwxjsb"
$env:HMH_TEST_SEED_CONFIRM = "government_housing_test_v1"
# Also required: DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_KEY, SECRET_KEY,
# HMH_TEST_DEMO_PASSWORD (12+ characters), HMH_TEST_DEMO_PIN (6 digits)
python scripts/seed_government_housing_test.py
```

The TEST project ref is pinned in the script. No environment variable can point
it at another project (`tests/test_demo_seed_target.py`).

The seeder terminates unless every guard passes. Once guarded, it truncates
only application tables in that dedicated TEST database, recreates the full
synthetic portfolio, validates financial and fuel integrity, enables RLS on
all public tables, revokes Data API table privileges from `anon` and
`authenticated`, and ensures the required storage buckets exist.

The seeder also stores sample PDFs in the TEST project's private bucket. Set
`HMH_TEST_SEED_DOCUMENTS=false` to skip them.

## TEST accounts

All seeded accounts share one password, supplied at seeding time and kept by the
owner outside this repository, which is public. Primary presentation users:

| Role | Email |
|---|---|
| Executive / Director | `executive.test@ubuntu-housing.invalid` |
| Contract / Office Admin | `admin.test@ubuntu-housing.invalid` |
| Finance Manager | `finance.test@ubuntu-housing.invalid` |
| Procurement Lead | `procurement.test@ubuntu-housing.invalid` |
| Site Manager (KZN) | `site.kzn.test@ubuntu-housing.invalid` |
| Site Clerk (KZN) | `clerk.kzn.test@ubuntu-housing.invalid` |

Site users also have a PIN, supplied and kept the same way.

## Customer demonstration checklist

The day before:

- [ ] Refresh the TEST data (above), so dates run up to today.
- [ ] `/health/ready` returns 200 with migration in sync.
- [ ] Log in once with each account you will use, and open one PDF.
- [ ] Rehearse the live workflow below, then refresh the data again.

Fifteen minutes before:

- [ ] Open the site to wake the backend if it is on a free Render instance.
- [ ] Log in to each account in its own browser profile. Sign-ins are limited
      per office connection (`AUTH_RATE_LIMIT_PER_MINUTE`, default 10, and each
      sign-in uses two), so about five people can sign in per minute.

Screen order: Dashboard, Projects, Procurement, Deliveries, Main Warehouse,
Payments, Documents, Workshop, Procurement Analytics.

Live workflow: the site manager raises a material request, three office users
approve it, the procurement lead gives final approval and raises the order, the
site clerk receives the delivery, and finance captures the invoice and payment.

Known limits, avoid or explain:

- BOQ Material and Service cards show one unit's cost, not the project's.
- The lower table in Money Position repeats per unit with zero commitments.
- Bypass Orders and Gmail Inbox show notices, because AI reading and email are
  switched off here.
- The Audit page is for the Executive login; Admin is refused by design.
- Emails are recorded as sent but never leave the system.

## Between demonstrations

Keep the services. Suspend `hmh-test-backend` in Render if cost matters, and
resume it before the next demonstration. A Supabase project on the Free plan
pauses after about a week of low activity and must be restored from its
dashboard. Never remove or edit the live `hmh-backend-uhzu` service or the
`app.hmhgroup.co.za` mapping.
