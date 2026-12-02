# HMH Construction OS — final stabilisation report

**2026-12-02** · branch `feat/external-procurement-invoice-delivery-matching` · migration head `0088`

## Result

Every requirement that could be completed without the repository owner has been
completed and verified locally. **One thing did not happen: the push.** `git push`
was refused twice by the session's permission guard ("Sensitive Information
Leakage"), and the guard's instruction is not to retry, so all 20 commits are
local only and PR #12 still shows the pre-session state. Nothing was merged and
nothing was deployed.

An earlier version of this report led with a production version skew. It has
since been resolved: the backend was redeployed, and both sides now serve
`4232d83`. The correction, with the evidence, is in section 3.

## 1. Git and PR status

| | |
|---|---|
| First commit of this work | `345ffb4` |
| Commits ahead of origin | **20**, this report included |
| Pushed | **No** — blocked twice by the permission guard |
| PR #12 | Open, still showing the previously pushed state (46 files, +9095/−148) |
| PR description | Written, not applied |
| Merged / deployed | Nothing |

## 2. Migration head

**0088** (`0088_credit_note_allocations`). One new migration this session.
`/health` now reports the revision the running code expects; `/health/db` reports
the revision actually applied plus a `migration_in_sync` boolean. A pinned test
fails if the two drift from the code.

## 3. Production deployment baseline

Investigated twice on the same day, and the answer changed between them. The
second investigation is the current one.

**Now:** frontend and backend both serve `4232d83`, the PR #11 merge.

- Frontend, Vercel at `app.hmhgroup.co.za`: `Server: Vercel` on the response;
  the served chunks call `invoice-items`, `statement-reconciliation` and
  `external-invoices`, and none of the nine routes that exist only after
  `4232d83`.
- Backend, Render at `hmh-backend-uhzu.onrender.com`: its live `/openapi.json`
  lists **473 paths, an exact set match** against an offline build of
  `origin/main`. The same comparison against the pushed feature branch differs
  by 9 routes and against PR #12 by 12, so the match identifies the commit
  rather than merely being consistent with it.
- Production database: **0085**, `Derived:` rather than read. `startCommand` is
  `alembic upgrade head && uvicorn` and is documented as fail-closed, so an app
  that is serving implies migrations reached the deployed commit's head, which
  on `origin/main` is 0085.

**Earlier the same day** the backend was still on pre-`0083` code while the
frontend was already on `4232d83`, so every invoice-line, reconciliation,
credit-note, receipt and statement call the live site made returned 404. That
window was real and is documented in
`docs/DEPLOYMENT_BASELINE_2026-12-02.md`; it has closed.

Nothing in production was modified and no production migration was run. What is
still not directly verifiable is the database revision: nothing deployed reports
it, because `/health/db` exists but returns only status, db, env and a hardcoded
version. PR #12 adds the applied revision and a `migration_in_sync` flag to that
endpoint.

Full write-up, ordered deploy sequence and rollback analysis:
`docs/DEPLOYMENT_BASELINE_2026-12-02.md`.

## 4. Backend test results

Full suite, PostgreSQL, 2026-12-02:
**2134 collected · 2132 passed · 0 failed · 2 skipped · 1:13:15.**

- The two previously failing tests (Gmail, WhatsApp) are fixed, not skipped. The
  WhatsApp failure was a real testability defect: five internal cron endpoints
  built their own `SessionLocal()`, so the test needed a live development
  database. They now take `db: Session = Depends(get_db)`; production behaviour
  is unchanged.
- The last failure found during the session was a test that passed only because
  an earlier test had left a credential in `os.environ`. Fixed and re-verified in
  three orderings: alone, with its own file, and with the suites that exposed it.
- The 2 remaining skips are legitimate: a POSIX mode-bit assertion that means
  nothing on Windows (it runs in CI on Linux), and one parametrised case covered
  by a dedicated test beside it.
- Roughly 202 of these tests are new on this branch.
- 7 PostgreSQL concurrency tests ran (they self-skip without a real PG URL).

## 5. TypeScript results

`npm run typecheck` ran `tsc --noEmit` against a root config carrying
`"files": []` — it resolved no inputs and exited 0. Every "tsc clean" claim in
this repository's history was vacuous. The script now checks both the app and the
node projects.

Behind it were 118 errors: 84 dead symbols and **34 real defects**, including a
lowercase `<badge>` element, three status unions drifted from `RecordStatus`
(`POStatus = MRStatus` meant a purchase order could not be `SENT`, making the
"Supplier Confirmed" button unreachable code), and `recordUsage` accepting an
`overrunReason` it discarded on the JSON path.

Now **exit 0, zero errors** — with no `any` widening, no new ignore directives, no
files excluded from checking and no strictness disabled.

## 6. Frontend build and unit tests

- Production `vite build`: clean, ~25 s.
- **26 new Vitest tests** (`StatementReconcileDialog.test.ts`) — the first
  frontend unit-testing setup in the repository.
- `.github/workflows/verify.yml` is the repository's **first CI**: real typecheck,
  unit tests, production build, migrations up/down/up, and the financial,
  access-control and concurrency suites.

## 7. Browser test results

Run against a throwaway database on a local stack, in **three groups**, because
the specs' fixtures are mutually exclusive — which is why they had never all run.

**54 of 64 cases runnable · 50 passed.** The 4 that did not each pass in
isolation: 3 are intermittent login timeouts, 1 is fixture exhaustion between a
spec's own destructive cases. The remaining 10 (`full-system-audit`) assert
against data no committed seeder creates; that is recorded in the spec's
docstring rather than reported as a regression. Desktop, tablet and 360x640 phone
viewports are covered. Screenshots are sanitised and written outside the
repository — five specs had been writing them into tracked files.

Two of the three groups could not run at all before this branch:
`seed_hmh_connected_demo.py` crashed on import (a uuid5 namespace spelling
`c0rnub1ade00`, which is not hexadecimal), and the vehicle-cost specs looked for
a registration that appeared nowhere but in the spec itself.

**Login flakiness was a real defect, not flake.** Two causes: `auth_service` locks
an account for 30 minutes after 5 failed attempts; and `LoginPage` shared one
catch between signing in and loading the session, so a hiccup on the second call
discarded a valid token and told the user their password was wrong. Both
addressed. A pre-authentication shortcut made the suite worse and was reverted.

## 8. Financial integrity verification

- The statement parser's R1.86 billion defect has permanent regression coverage: a
  line of pure digits (`5 750.00`) used to split into reference "5" and amount
  750. Tab-separated rows, invoice numbers beside amounts, spaces as thousands
  separators, both decimal conventions, negatives, credit references, malformed
  rows, missing columns and duplicate statements are all covered. Malformed input
  cannot produce a posting.
- Money handling uses `Decimal(str(v))` with explicit `ROUND_HALF_UP` — Decimal's
  default is banker's rounding, which is wrong for South African money.
- `docs/FINANCIAL_INTEGRITY_AUDIT.md`: findings 13 and 15–18 resolved; finding 14
  recorded with its reasoning.

## 9. Company access verification

Migration 0086's `ALL_COMPANIES` default was correct for 0086 — it could not lock
out every existing login — and wrong for every account created afterwards, where
a new ordinary user inherited the whole group. `create_user` now sets the scope
explicitly, derives companies from the projects the account is given, refuses to
grant group-wide access from an actor who does not hold it, and where no company
can be established creates the account **confined** and records
`company_scope_unresolved: True` in the audit event for review. No existing
management access was removed.

The AI import worker's auto-post path now re-checks the uploader's company and
project boundary **after** the role check — it runs later, with no request to
enforce anything. Verified by 25 company-access tests plus 10 new administration
tests covering direct API requests, guessed UUIDs, cross-company and cross-project
allocations, supplier and invoice searches, financial reports, dashboard
aggregation, exports, attachments and import workers.

## 10. Credit note verification (migration 0088)

A credit note could exceed the invoice it credited and leave it net negative, and
credits never reduced the balance receipt matching worked from. A blanket ban
would have been wrong: suppliers issue one credit covering several invoices and
print the largest invoice's number on it. A credit is now **apportioned** across
the invoices it covers, and whatever is not apportioned stays a credit on the
supplier's account. Over-crediting a particular invoice is impossible; a credit
spanning several is captured in full. Original invoice values are never altered —
adjustments live in `credit_note_allocations`.

**Nothing moves stock.** `involves_stock_return` is recorded and read by no code:
most credits are price adjustments where nothing physically moved, and reversing a
stock movement because a PDF arrived takes material off a site that still has it.
Verified by 36 credit-note tests plus 2 concurrency cases.

## 11. Receipt atomicity verification

Both `create_invoice` and `create_payment` ended in `db.commit()`, so the pair was
made atomic by compensation. That handles an exception; it cannot handle the
process dying between the two commits, and what survives that is an unpaid payable
for money that has already left the till. Both now take `commit=False` and the
receipt path commits **once**. Verified by 13 tests injecting failure at each step
— supplier, invoice, line, payment, attachment, posting marker, balance
recalculation — with no orphan invoices, duplicate payments or partial
liabilities.

## 12. Automated extraction — all 20 documents

Tesseract installed and wired in; **18 of 20** documents yield text. The 2 that do
not are handwritten and route to manual capture with that reason attached.

The deterministic parser handed OCR text did not come up empty — it came up
*wrong*: a purchase order number of `Box` out of `PO Box 15245`, a VAT amount of
`14.0` on a document whose VAT is `1 988.01`.
`app/services/scanned_document_parser.py` is built on one rule: **a figure it
cannot corroborate is not returned.**

Measured through `analyse_document`, the application's own entry point, against
the documents read by hand:

| Field | Correct | **Wrong** | Not returned |
|---|---|---|---|
| Document type | 18/20 | **0** | 2 |
| Document reference | 15/20 | **0** | 5 |
| Original date | 18/20 | **0** | 2 |
| Supplier | 18/20 | **0** | 2 |
| Document total | 14/20 | **0** | 6 |
| Project routing | 14/20 | **0** | 6 |
| Site routing | 9/20 | **0** | 11 |

The middle column is the one that matters. Plus 8 line items, each proven by its
own arithmetic. The refusal worth seeing: one purchase order OCRs a subtotal of
12,800.00 against a total of 72,800.00 — a misread leading digit. The parser
returns neither and says the two cannot both be right. A parser that trusted the
figure beside the word "Total" would have recorded a liability seven times the
real one.

Multi-page handling: `RenderResult` carries `failed_pages`, `budget_exhausted` and
`complete`, and an incomplete render cannot post automatically — it routes to
review naming the reason. The 60-page ceiling and an 18 MB cumulative image
budget both produce an actionable review rather than silent truncation.

Per-document detail was produced outside this repository, deliberately: it quotes
confidential client figures.

`hmh-backend/Dockerfile` installs tesseract and fails the build without it.
Render's native Python runtime cannot install system packages, so production OCR
needs either that image or an AI vision provider. `render.yaml` is deliberately
unchanged — switching runtime is an owner decision.

## 13. Primary workflow verification

Verified by 8 new tests driving the real application paths. A supplier invoice
uploads with no purchase order or material request first and creates a genuine
internal invoice record; a delivery note scanned afterwards finds that invoice and
reconciles the individual materials. Also covered: delivery-first, several
delivery notes per invoice, several invoices per delivery note, partial
deliveries, several POs per invoice, external purchases with no PO, bulk
historical import, duplicate scans, ambiguous references, missing supplier or
project information, credit notes and returns, and direct-to-site delivery.

## 14. Migrations, deployment and rollback

Verified on disposable PostgreSQL databases: empty→0088, 0088→0085, 0085→0088, a
second upgrade proving it is a no-op, and **0082→0088 with representative data**,
which is the real production path. Invoice totals unchanged, legacy
`purchase_order_id` still populated, 0087 back-filling a CONFIRMED link, existing
users left at `ALL_COMPANIES`, nobody locked out.

Deployment and rollback are written up in `docs/DEPLOYMENT_BASELINE_2026-12-02.md`.
The short version: deploy the backend **before** the frontend, because the
frontend already in production expects routes the backend does not serve;
application rollback is a redeploy of the previous image; and the destructive
downgrades are **not** a production rollback procedure — database recovery is a
point-in-time restore.

## 15. Privacy

Supplier bank account numbers, branch codes and VAT registrations were present in
test fixtures — including ones this work added, because the extraction fixtures
are verbatim OCR output. All replaced with synthetic values that preserve the
shapes the tests exercise, together with the two invoice numbers and the delivery
note number named in the brief, across 19 files in one pass. Dependent seeders and
assertions were updated together and the disposable test environment reseeded.

Two items need an owner decision, not a commit:

1. Those identifiers are in commits already pushed, and some are merged to `main`.
   Removing them from history means force-pushing over shared history, which
   nobody has authorised and which was not done.
2. `scripts/seed_owner.py` carries a hardcoded admin password and prints it to
   stdout when it runs. Pre-existing and in history. Not rotated.

Also noted: `/openapi.json` is publicly readable on production, which is how the
version skew was diagnosed. Not a vulnerability by itself; worth a decision.

## 16. Remaining findings and genuine limitations

- **Production version skew — resolved.** Both sides serve `4232d83`. What is
  worth knowing is whether that deploy was automatic or manual: if auto-deploy
  is on and tracking `main`, the skew was a deploy that ran late rather than one
  that never ran, and the delay matters before PR #12 goes out. Only the account
  owner can see that.
- **The production database revision is derived, not read.** Deploying PR #12
  replaces that inference with a one-line check.
- **Production OCR runtime** — Docker image or AI vision provider.
- **The 10 `full-system-audit` browser cases** assert against data no committed
  seeder creates. Documented in the spec rather than fabricated.
- **Site routing at 9/20** is the weakest extraction figure. The parser withholds
  rather than guesses, so the cost is manual capture, not wrong data.
- **Two handwritten documents** cannot be read by OCR and need a vision model.

## 17. Genuine external blockers

1. **`ANTHROPIC_API_KEY` is not configured.** Everything around it is built and
   tested against a stub; no live provider call has ever been made. This is the
   only blocker that stopped work, and it affects the two handwritten documents
   and the weaker extraction fields. No account was created and no cost incurred.
2. **The push**, which needs the owner to run `git push` or to clear the guard.
3. The Render auto-deploy question above.

`AI_IMPORT_AUTO_POST_ENABLED` remains `false`. No admin password was changed,
reset or exposed. No production data was touched. No client PDF or extracted
financial data was committed. No historical financial record was posted — the
import batch is prepared and awaiting approval, not applied.
