# Releasing PR #12: migration 0085 → 0088

**2026-12-02.** Written against the production state verified on the day, not
against the state assumed that morning.

## Where production is

| | Running | How that was established |
|---|---|---|
| Frontend (Vercel, `app.hmhgroup.co.za`) | `4232d83` | `Server: Vercel` on the response; the served chunks call three routes `origin/main` has and none of the nine that exist only after it |
| Backend (Render) | `4232d83` | the live `/openapi.json` lists 473 paths, an **exact set match** against an offline build of `origin/main`; the pushed feature branch differs by 9 routes and PR #12 by 12 |
| Database | **0085** | `Derived:` — `startCommand` is `alembic upgrade head && uvicorn`, documented fail-closed, so a serving app implies the deployed commit's head, and `origin/main`'s head is 0085 |

Both sides are on one release, so there is no skew to repair first. This release
is a straightforward forward step.

**The one thing that is still a derivation:** the database revision. Nothing
deployed reports it — `/health/db` exists but returns only status, db, env and a
hardcoded `"version": "1.0.0"`. This release is what fixes that: it adds the
applied revision and a `migration_in_sync` flag to `/health/db`, so the first
thing to do after deploying is read it and confirm 0088.

## What the upgrade does

Three migrations run: 0086 (company-scoped access), 0087 (invoice ↔ purchase
order links), 0088 (credit note allocations).

Rehearsed on a disposable PostgreSQL database at 0085, seeded with
representative rows — two tax invoices, one credit note pointing at one of them,
an invoice line, a payment, a purchase order with legacy links, a user, a
supplier, a project under a company:

| Invariant | Before | After |
|---|---|---|
| Invoice rows | 3 | 3 |
| Invoice total sum | 3000.00 | 3000.00 |
| Invoice numbers | all three | all three |
| Invoice line rows / sum | 1 / 1150.00 | 1 / 1150.00 |
| Payment rows / sum | 1 / 500.00 | 1 / 500.00 |
| Purchase order rows | 1 | 1 |
| Legacy `purchase_order_id` links | 3 | 3 |
| Users / roles | 1 / OWNER | 1 / OWNER |
| Suppliers | 1 | 1 |

And the new objects arrived: `credit_note_allocations` created,
`invoices.credit_reason` and `invoices.involves_stock_return` added, and
**0088's back-fill produced one allocation row** from the existing
`credits_invoice_id` link — so the back-fill is exercised, not merely present.

0086 left the existing account at `ALL_COMPANIES`: **nobody is locked out** by
the upgrade. That is deliberate and is the reason the review endpoint this
release adds exists — narrowing those accounts is a business decision, and the
migration refuses to guess.

A second `upgrade head` changed nothing, and a `downgrade 0085` followed by
`upgrade head` left every invariant where it started.

## Order of operations

The ordering constraint is the ordinary one and it points the same way as last
time, for a different reason: PR #12's frontend calls twelve routes that only
PR #12's backend serves.

1. **Back up the database first.** Render Postgres point-in-time recovery, or an
   explicit `pg_dump`. Everything below assumes a restorable copy exists. No
   step in this release is destructive, but a migration you cannot undo without
   a backup is a migration you should not start without one.
2. **Deploy the backend.** `startCommand` runs `alembic upgrade head` and aborts
   the deploy if it fails, so the schema cannot end up behind the code. The
   three migrations are additive — new table, new nullable columns, new
   constraints guarded by `IF NOT EXISTS` and `pg_constraint` checks.
3. **Read `/health/db`.** Confirm `applied_migration` is `0088` and
   `migration_in_sync` is true. This is the check that replaces the derivation
   at the top of this document.
4. **Deploy the frontend.** Until it goes out, the old frontend runs against the
   new backend: every route it calls still exists, because the backend only
   gained routes.
5. **Read `/health`** and confirm the serving commit is the one you expect.

If Render auto-deploy is on and tracking `main`, merging PR #12 starts step 2 by
itself. Confirm which, because the skew earlier the same day means the answer is
not obvious.

## Rollback

**The database downgrade is not the rollback.** `downgrade 0085` is tested and
works on a disposable copy, and dropping `credit_note_allocations` destroys
every credit allocation recorded since the upgrade. Treat it as a development
tool.

The rollback that is safe:

1. **Roll back the application**, both services, by redeploying `4232d83`. The
   0086–0088 schema is additive, so the previous code runs against it unchanged:
   it does not know about the new table or columns and does not read them.
2. **Leave the schema at 0088.** A forward-only schema with rolled-back code is
   a normal, supported state here, and it is the state that loses nothing.
3. **Recover the database only if the data is wrong**, not because the code is.
   That means point-in-time recovery to just before the upgrade, which also
   discards everything written since — so it is the last resort, and it is why
   step 1 of the deployment is a backup.

The practical consequence: an application problem costs a redeploy, and only a
data problem costs a restore.

## What could go wrong, and what it would look like

- **A migration fails mid-deploy.** The deploy aborts and the old container keeps
  serving. The schema may be partly advanced; the migrations are written with
  `IF NOT EXISTS` guards so re-running is safe. Read `/health/db` to see where it
  stopped.
- **`ck_invoice_credit_reason` rejects existing data.** It did not in the
  rehearsal, and the constraint permits NULL, which is what every existing row
  has. Worth watching anyway, because it is the only constraint in this release
  that touches a populated table.
- **The back-fill finds more than expected.** It reads `credits_invoice_id` and
  writes one allocation per credit note, using `ABS(total_amount)`. On a
  database with many historical credit notes that is a larger write than the
  rehearsal exercised, but it is one INSERT per existing link and it is
  idempotent on re-run.
- **OCR is still unavailable in production.** Expected, and not a regression: see
  `docs/PRODUCTION_OCR.md`. This release does not change the runtime, so
  extraction stays degraded-but-honest until either the Docker image or a vision
  provider is configured.

## Not part of this release

- `AI_IMPORT_AUTO_POST_ENABLED` stays `false`.
- No historical financial record is posted. The import batch is prepared for
  review; see `docs/HISTORICAL_IMPORT_READINESS.md`.
- No credential is changed. The seed scripts no longer carry one, but nothing
  rotates an existing password.
- No runtime switch on the Render service.
