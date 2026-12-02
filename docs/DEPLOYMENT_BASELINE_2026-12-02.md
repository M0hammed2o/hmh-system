# Production deployment baseline, 2026-12-02

> ## RESOLVED later the same day — read this first
>
> **The skew described below no longer exists.** The backend was redeployed
> between the two investigations, and production is now serving one release on
> both sides.
>
> | | Platform | Running | How that was established |
> |---|---|---|---|
> | Frontend | Vercel (`app.hmhgroup.co.za`) | `4232d83` | `Server: Vercel` on the response; the served chunks call `invoice-items`, `statement-reconciliation` and `external-invoices`, and none of the nine routes that exist only after `4232d83` |
> | Backend | Render (`hmh-backend-uhzu.onrender.com`) | `4232d83` | its live `/openapi.json` lists **473 paths, an exact set match** against an offline build of `origin/main`; the same comparison against the pushed feature branch differs by 9 routes and against PR #12 by 12 |
> | Production DB | Render Postgres | **0085** (`Derived:`, not directly read) | `startCommand` is `alembic upgrade head && uvicorn`, documented as fail-closed, so a serving app implies migrations reached the head of the deployed commit, and `origin/main`'s head is 0085 |
>
> So the 404s described below have stopped, and the invoice line item,
> reconciliation, credit note, receipt and statement features of PR #11 work on
> the live site.
>
> **What is still worth knowing.** The database revision is derived, not read.
> Nothing deployed reports it: `/health/db` exists but returns only
> `{"status","db","env","version"}`, and `version` is still the hardcoded
> `"1.0.0"`. PR #12 adds the applied revision and a `migration_in_sync` flag to
> that endpoint, which is what would turn this paragraph into a one-line check.
> Until then, confirming 0085 directly needs either the Render dashboard or a
> read-only database URL, neither of which this investigation had.
>
> The account that can see the Render dashboard should still answer one
> question: **was that deploy automatic or manual?** If auto-deploy is on and
> tracking `main`, the gap below was a deploy that ran late rather than one
> that never ran, and the delay is worth understanding before PR #12 goes out.
>
> Everything from here down is the original finding, kept because it documents
> the method and because the window it describes was real.

## The original finding (superseded)

**The production frontend and the production backend are running different
releases, and the gap is the whole of PR #11.**

| | Platform | Running | Evidence |
|---|---|---|---|
| Frontend | Vercel | `4232d83` — the PR #11 merge commit | GitHub deployment record, `Production – hmh-newfrontend`, created 2026-12-01T20:45:08Z by `vercel[bot]` |
| Backend | Render | pre-`0083` code, i.e. before PR #11 | the live `/openapi.json` contains none of PR #11's routes |
| Production DB | Render Postgres | migration head **0082** | inferred from the above; see "How the backend version was established" |

The consequence is not subtle. The deployed frontend is built from a commit
whose screens call

* `GET /api/v1/invoices/{id}/items`
* `GET /api/v1/invoices/{id}/line-reconciliation`
* `GET /api/v1/invoices/{id}/delivery-links`
* `POST /api/v1/suppliers/{id}/statement-reconciliation`

and the deployed backend has none of them. Every one returns 404. The invoice
line item, line reconciliation, credit note, receipt and supplier statement
features of PR #11 are therefore **visibly broken on the live site right now**:
the screens load and every call fails.

## How the backend version was established

`/health` returned a hardcoded `"version": "1.0.0"`, so it could not answer the
question. `/docs` is disabled. What is available is `/openapi.json`, which
returns 200 unauthenticated, and route presence is a reliable version
fingerprint: a registered route rejects an unauthenticated call, an absent one
404s.

The deployed schema has 452 paths. Probing it for markers:

| Feature | Migration | Present in production? |
|---|---|---|
| AI document import | 0076 | yes |
| Fuel storage manage / retire | 0082 | yes — including `/retire` |
| Proof packs | pre-0083 | yes |
| Invoice-to-delivery links | 0083 | **no** |
| Invoice line items | 0084 | **no** |
| Receipts and supplier statements | 0085 | **no** |
| Company-scoped access | 0086 | no (expected — unmerged) |
| Consolidated invoice-to-PO | 0087 | no (expected — unmerged) |
| Credit note allocations | 0088 | no (expected — unmerged) |

The boundary falls exactly between 0082 and 0083. Since `render.yaml`'s
`startCommand` is `alembic upgrade head && uvicorn …`, the schema only advances
when the backend deploys — so a backend at pre-0083 code means **migrations
0083, 0084 and 0085 have not been applied to the production database.**

## Did PR #11 trigger a deployment?

For the frontend, yes: Vercel deployed `4232d83` automatically on merge, and
GitHub records it.

For the backend, no — or it failed. GitHub holds deployment records only for
Vercel; Render creates none, so there is nothing here to inspect, and the
Render dashboard is the only place that can say whether auto-deploy is off, is
pointed at another branch, or ran and failed. **That is a question for whoever
holds the Render account**, and it is the single most useful thing to check
after reading this.

## Why this was hard to see, and what now makes it easy

Nothing in the running application would say which build it was. That is fixed:

* `GET /health` now reports `commit` (from `RENDER_GIT_COMMIT` or
  `VERCEL_GIT_COMMIT_SHA`, both injected by the host) and
  `expects_migration` — the Alembic revision the code was written against.
* `GET /health/db` additionally reports `applied_migration`, read from
  `alembic_version`, and `migration_in_sync`. A monitor can alert on that
  single boolean.
* `tests/test_migration_head_pin.py` fails if `expects_migration` drifts from
  `alembic/versions/`, so the number cannot go stale.

Comparing `/health` on the two hosts would have shown this skew in one request
each.

## Deployment and rollback

### Current configuration

`render.yaml` describes two services. The backend is a native Python runtime —
`pip install -r requirements.txt`, then `alembic upgrade head && uvicorn`. The
release is deliberately fail-closed: a failed migration aborts the deploy
rather than serving against a stale schema.

`render.yaml` also describes a **static frontend service**, which is not where
the production frontend is actually served from — that is Vercel, per the
deployment records and the `VERCEL_GIT_COMMIT_SHA` reference in
`vite.config.ts`. Worth reconciling: a file describing a service nobody deploys
is a trap for the next person to read it.

`render.yaml`'s frontend build command now runs `npm run typecheck && npm run
test:unit && npm run build`, so a type error or a failing unit test aborts that
build the way a failed migration aborts the backend's — which matters more than
usual now that the typecheck actually checks something.

### Deploying this branch

Order matters, because the frontend calls routes the backend must already
have:

1. **Back up the production database.** Not optional: 0086 and 0088 both have
   destructive downgrades (below).
2. Deploy the **backend** first and let `alembic upgrade head` run. It will
   apply 0083 → 0088 in one release. Rehearsed on a throwaway database seeded
   at 0082 with representative rows: upgrade clean, invoice totals unchanged,
   `invoices.purchase_order_id` still populated, 0087 back-filling a CONFIRMED
   link for the existing invoice-to-PO relationship, and existing users left at
   `ALL_COMPANIES` so nobody is locked out.
3. Run `scripts/company_access_review.py` and decide the company scope for
   every account 0086 could not establish. Until then those accounts keep
   group-wide reach — which is the safe direction for availability and the
   unsafe one for isolation, so it is not a state to leave sitting.
4. Deploy the **frontend**.
5. Check `/health` and `/health/db` on both and confirm `migration_in_sync` is
   true.

### Rolling back

**Application rollback is the supported path.** Redeploy the previous backend
image or commit. Every migration from 0083 to 0088 is additive to existing
tables — new tables, new nullable columns, new defaults — so older application
code runs unchanged against the newer schema. It will not *see* line items or
credit allocations, but nothing it reads has moved or changed meaning.

**Schema rollback loses data, and is not a safe production rollback on its
own:**

* `0086` down drops `user_company_access` and `users.company_scope` — every
  manual company grant goes with it.
* `0088` down drops `credit_note_allocations` and the recorded credit reasons.
  The credit notes themselves survive untouched, since they are rows in
  `invoices` and the migration does not alter them, so what is lost is the
  apportionment rather than the money. Still data loss.
* `0084` down drops `invoice_items`.

If a schema downgrade is genuinely required: restore the pre-deploy backup
rather than running `alembic downgrade`. A restore is a known state; a
downgrade is a known state minus whatever was entered since the upgrade.

### Verified on a throwaway database

* empty → `0088`, `0088` → `0085`, `0085` → `0088`, and a second `upgrade head`
  as a no-op. All exit 0.
* `0082` → `0088` with representative data in place — the actual production
  path — with both back-fills confirmed by querying the result.
* Every added object confirmed present: `credit_note_allocations`,
  `invoice_po_allocations`, `invoice_purchase_order_links`,
  `user_company_access`, `invoices.credit_reason`,
  `invoices.involves_stock_return`, `users.company_scope`, the two
  `NULLS NOT DISTINCT` unique indexes, and five CHECK constraints.

## Open questions for the account holder

1. Is Render auto-deploy enabled for `hmh-backend`, and which branch does it
   track? If it is on and tracking `main`, the PR #11 merge should have
   deployed and did not — so there is a failed build to read.
2. Is the Vercel frontend meant to be the production frontend, with
   `render.yaml`'s static service vestigial? If so that stanza should go.
3. `/openapi.json` is publicly readable, which exposes the full 452-path API
   surface to anyone. No data, but it is reconnaissance. `/docs` is already
   disabled, which suggests the intent was not to expose this; worth gating it
   behind the same condition.
