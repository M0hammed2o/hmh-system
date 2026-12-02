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

## Rollback — corrected, and tested

An earlier version of this document said the previous code "runs against the
0088 schema unchanged, because the schema is additive". **That is wrong, and
testing it is what showed why.**

`startCommand` is `alembic upgrade head && uvicorn`. Run the *old* code against
a database at 0088 and Alembic cannot resolve the revision the database is
stamped with, because `0088` does not exist in the old code's `versions/`
directory:

```
ERROR [alembic.util.messaging] Can't locate revision identified by '0088'
FAILED: Can't locate revision identified by '0088'
```

The `&&` means `uvicorn` never starts. **Redeploying the previous release
against a 0088 database does not degrade — it fails to boot.** Additive schema
changes say nothing about this, because the obstacle is the version table, not
the columns.

### The tested rollback

Three steps, in this order. Verified end to end on a disposable copy at 0088:

1. **Stamp the version back, using the *new* code or image.** Only the new code
   can resolve 0088, so only it can rewrite the marker:

   ```
   alembic stamp 0085
   ```

   This touches no tables. It writes one row in `alembic_version`.

2. **Deploy the previous release.** Its `alembic upgrade head` now sees 0085,
   which *is* its head, so the release step is a no-op and exits 0 — confirmed,
   exit code 0 — and `uvicorn` starts.

3. **Leave the 0086–0088 objects in place.** `credit_note_allocations`,
   `invoices.credit_reason`, `invoices.involves_stock_return` and
   `users.company_scope` all stay. The old code does not reference them, and
   every one is safe for inserts that omit it:

   | Column | Nullable | Default |
   |---|---|---|
   | `invoices.credit_reason` | yes | none |
   | `invoices.involves_stock_return` | no | `false` |
   | `users.company_scope` | no | `'ALL_COMPANIES'` |

Rolling forward again is `alembic upgrade head` with the new code, which
re-applies nothing: 0086–0088 are guarded by `IF NOT EXISTS` and
`pg_constraint` checks, so they find their work already done.

### Two consequences of rolling back that the schema does not prevent

Both were asked about directly and both are real:

- **The old code re-opens the company-access default.** `users.company_scope`
  defaults to `'ALL_COMPANIES'` at the column level, and the narrowing lives in
  the new `create_user` — not in the schema. So an account created while rolled
  back gets group-wide access, exactly as before this release. **Any account
  created during a rollback window needs reviewing afterwards**, and the review
  endpoint this release adds is what finds them.
- **The old code reads a credited invoice as fully outstanding.** It has no
  knowledge of `credit_note_allocations`, so an invoice part-credited after the
  upgrade reads at its full value on the invoice screen and the dashboard. That
  **overstates** what is owed rather than understating it, which is the safer
  direction, but a figure that moves when the application rolls back needs
  saying out loud. Credit notes captured before this release still net the old
  way, through `credits_invoice_id`, which the old code does read.

### Not the rollback

- **`alembic downgrade 0085` is not it.** It works on a disposable copy and it
  **drops `credit_note_allocations`**, destroying every credit allocation
  recorded since the upgrade. It also cannot be run by the old code at all,
  for the same reason step 1 exists. Development tool only.
- **Point-in-time recovery is the last resort**, not the first. It discards
  everything written since the restore point, so it is for a *data* problem,
  not a code problem. Which is why step 1 of the deployment is a backup.

### PostgreSQL version

`0087` and `0088` both use `UNIQUE … NULLS NOT DISTINCT`, which needs
PostgreSQL 15 or later. That is **already proven for this database** rather
than assumed: migration **0084 uses the same syntax and is applied in
production** — the production database is at 0085 — so had the server been
older, 0084 would have failed when it ran. `0069` uses it too. No new version
requirement is introduced by this release.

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
