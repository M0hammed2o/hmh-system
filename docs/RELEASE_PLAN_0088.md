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

## Rollback — a revert build, not a stamp

An earlier version of this document said the previous release runs against the
0088 schema unchanged because the schema is additive. **That is wrong**, and
testing it is what showed why. `startCommand` is
`alembic upgrade head && uvicorn`, so running the old code against a 0088
database gives:

```
ERROR [alembic.util.messaging] Can't locate revision identified by '0088'
FAILED: Can't locate revision identified by '0088'
```

and `uvicorn` never starts. Additive columns are irrelevant; the obstacle is the
version table.

The obvious workaround — `alembic stamp 0085`, then deploy the old image — does
work mechanically, and it was tested end to end. **It is not the recommended
rollback**, for three reasons that matter more than the mechanics:

1. **It makes the recorded revision lie.** The database would say 0085 while
   physically carrying 0088's table and columns. Every later decision made from
   that row — a migration run, a health check, an engineer reading it at two in
   the morning — starts from a false premise. `/health/db`'s new
   `migration_in_sync` flag would read "in sync" and be wrong.
2. **It silently drops the company-access enforcement.**
   `users.company_scope` defaults to `ALL_COMPANIES` at the column level, and
   the narrowing lives in the new `create_user`. The old build does not have
   it, so every account created while rolled back gets group-wide access.
3. **It silently drops credit-note accounting.** The old build has no knowledge
   of `credit_note_allocations`, so an invoice part-credited after the upgrade
   reads at its full value on every screen. That overstates what is owed, which
   is the safer direction, but it is still a financial figure that moves because
   of a deployment.

So the stamp is retained below only as a last resort, and the normal path is a
build that rolls the behaviour back while keeping everything else.

### The recommended rollback: a revert build

A build that reverts the *application change* and keeps the *migration
awareness*. It deploys forward, like any other release, which is why nothing
about it is special or risky.

1. **Branch from the released commit**, not from an older one:

   ```
   git switch -c revert/<what> <released-commit>
   ```

2. **Revert only the commits that caused the problem.**

   ```
   git revert --no-commit <bad-commit> [...]
   git commit
   ```

3. **Leave `hmh-backend/alembic/versions/` alone.** This is the whole point. The
   build still contains 0086, 0087 and 0088, so `alembic upgrade head` resolves
   the revision the database is stamped with and exits as a no-op. The app
   boots. If a revert touches a migration file, stop and reconsider: a schema
   change that has run in production is not something a revert can undo.

4. **Keep the parts that protect the business.** Unless the fault *is* in one of
   them, a revert must not remove:
   - `create_user`'s explicit company scoping, or the worker's boundary
     re-check — otherwise the rollback re-opens an access hole;
   - the credit-note allocation reads in `outstanding_on_invoice`, the
     dashboard, the analytics summary and BOQ reporting — otherwise a liability
     figure changes because of a deploy.
   Reverting a whole release wholesale is what takes those out; reverting the
   specific commit does not.

5. **Deploy it the normal way**, backend first, then read `/health/db` and
   confirm `applied_migration` is still `0088` and `migration_in_sync` is true.
   Then the frontend.

What this buys: the version row stays true, migrations stay resolvable in both
directions, access control and credit accounting keep working, and the rollback
is reviewable as a diff rather than as an operational procedure performed under
pressure.

What it costs: one build and one deploy, and someone has to decide *which*
commits to revert. That decision is the work, and it is better made in a pull
request than at a terminal.

**Tag the release** so there is an unambiguous thing to branch from:

```
git tag -a release/0088-<date> -m "..." <released-commit>
git push origin release/0088-<date>
```

### Last resort: the stamp, and what you accept by using it

Only when a genuinely older image must run — no build is possible, or the fault
is in code that cannot be reverted selectively — and only with the three
consequences above accepted in writing:

1. `alembic stamp 0085` using the **new** code or image. Only it can resolve
   0088. It touches no tables.
2. Deploy the previous release. Its release step sees its own head, no-ops and
   exits 0. Verified, exit code 0.
3. Afterwards: **review every account created during the window** through
   `GET /api/v1/company-access/review`, and re-stamp forward
   (`alembic stamp 0088`) the moment the newer build returns, so the recorded
   revision stops lying.

### Never

- **`alembic downgrade 0085` in production.** It works on a disposable copy and
  it **drops `credit_note_allocations`**, destroying every credit allocation
  recorded since the upgrade. Development tool only.
- **Changing the recorded revision as routine recovery.** See above: it is a
  last resort with named consequences, not a step in a runbook.
- **Point-in-time recovery for a code problem.** It discards everything written
  since the restore point. It is for a data problem, which is why step 1 of the
  deployment is a backup.

### PostgreSQL version

`0087` and `0088` use `UNIQUE … NULLS NOT DISTINCT`, which needs PostgreSQL 15
or later. That is **already proven for this database** rather than assumed:
migration `0084` uses the same syntax and is applied in production, so an older
server would have failed when 0084 ran. `0069` uses it too. No new version
requirement is introduced.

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
