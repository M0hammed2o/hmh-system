# Release handover — 2026-12-02

Written for the account owner. Everything here was measured in this session;
where something could not be measured, it says so and says what would settle it.

## 1. Git and pull request status

| | |
|---|---|
| Working branch | `release/external-procurement-sanitised`, pushed to `feat/external-procurement-invoice-delivery-matching` |
| **PR #12** | **MERGED** as `c21151d` at 18:55Z on 2026-12-02, **by the account owner** — not by Claude, which was never authorised to merge |
| **PR #13** | **MERGED** as `5767d82` at 20:42Z, again by the account owner |
| **PR #14** | Open, mergeable, CI green — the matching safeguards, pushed after PR #13 merged |
| Migration head | **0088** |
| Working tree | Clean, apart from two untracked files that belong to the owner (`HMH_Payroll_System_Proposal.md`, `invoices/`), now also in `.git/info/exclude` so no `git add -A` can stage them |

**Recovery references, all verified present:**

- Tag `recovery/pre-release-2026-12-02` → `4b00a0b`, the tip of the original
  unsanitised branch.
- Local branch `feat/external-procurement-invoice-delivery-matching` still at
  its 23-commit tip.
- A verified bundle, 12.7 MB, at `C:\Users\junsm\Documents\HMH-Recovery\`.
  **Not uploaded anywhere**, because it carries the unaudited history verbatim.

## 2. The outgoing history security audit

The publishable history was **rebuilt from the branch's own remote tip**, because
one intermediate commit had introduced real supplier registration and account
numbers, real document references and real invoice totals into test fixtures,
and a later commit replaced them. Sanitising a tip does not unsay what an
earlier revision said, and a push uploads every revision.

Every added line and every commit message in the outgoing range was scanned
against the real values read off the client's documents, plus regex families for
registration numbers, account numbers, connection strings, provider keys,
private keys and tokens:

| | Original history | Published history |
|---|---|---|
| Client document references | 15 | **0** |
| Client financial figures | 78 | **0** |
| Client supplier names | 7 | **0** |
| Leaks in commit messages | 2 | **0** |

What remains is deliberate and non-secret: sequential `4000000001`–`04`
placeholders, one `99…33` placeholder, a test's own fixture string, and two
loopback database URLs. Every push since has been re-audited and come back
clean.

The rebuild was a **fast-forward**. Nothing was rewritten and nothing was
force-pushed.

**Still in published history and not fixable from here:** two client invoice
numbers and one delivery note number, in commits pushed before this work and
now merged to `main`. Removing them means force-pushing shared history.

## 3. Backend test results

**One run, isolated, against the exact committed candidate.**
A detached worktree at **`f868844`**, a database created fresh for the run and
migrated to **0088**, real PostgreSQL:

**2194 collected · 2192 passed · 0 failed · 2 skipped**, in about 35 minutes.

This supersedes every earlier figure, and not only because it is one run.

The earlier "2185 passed, 0 failed" was real but it came from a database built
by `create_all()` from the ORM models. **Production is built by the
migrations**, and against that schema the same commit had **15 failures** —
all one `NotNullViolation`. The number was not wrong; what it was evidence
*about* was narrower than it appeared. See section 9a.

Every passing test above comes from one run, of one commit, against a database
built the way production's is.

The 2 skips are legitimate: a POSIX mode-bit assertion that means nothing on
Windows and does run in CI on Linux, and one parametrised case covered by a
dedicated test beside it. No test is retried, and none is skipped to obtain a
pass.

Suites of particular interest, all within that run: credit notes and their
concurrency cases, receipt atomicity, PostgreSQL concurrency, company-access
enforcement and administration, the seed-credential guards, the storage round
trip, the extraction parser, the invoice-to-delivery link suite including the
new matching safeguards, and the outstanding-balance figures.

## 4. TypeScript, unit tests and the production build

| | |
|---|---|
| `npm run typecheck` | **clean, exit 0** — both the app and node projects named explicitly |
| Frontend unit tests | **26 passed** (`StatementReconcileDialog`) |
| Production build | **clean, 16.7 s** |

The typecheck was previously vacuous: it ran `tsc --noEmit` against a root
config carrying `"files": []`, resolved no inputs and exited 0. Behind it were
118 errors, 34 of them real defects.

## 5. Browser verification

**54 of 54 runnable cases pass. No failures, no retries.**

| Group | Cases | Result |
|---|---|---|
| vehicle | 7 | 7 passed |
| procurement | 36 | 36 passed |
| fuel | 11 | 11 passed |
| `full-system-audit` | 10 | **not runnable** — fixture missing |

The earlier 50-of-54 had two causes and **neither was the product**: the
account-lockout cascade, now prevented by proving the credential over HTTP
before any spec starts, and two groups being run against one database at once.

`scripts/run-audit-group.sh` makes this reproducible. The ten unrunnable cases
are specified in `docs/BROWSER_SUITE_STATUS.md`, and **every requirement is
synthetic** — five company rows, 35 repairs on a vehicle an existing seeder
already creates, eleven fuel entries, a second vehicle, one mixed-cost repair
and a BOQ with a duplicated row. No client data is needed; the seeder is simply
not written.

## 6. Document extraction accuracy

Measured through `upload_document` → `process_document`, the functions the
route and the worker call, against a populated isolated staging database.

**Headers**, over 21 uploads (20 documents plus one deliberate duplicate):

| Field | Extracted |
|---|---|
| Document reference | 15 |
| Document date | 18 |
| Supplier name | 18 |
| Subtotal | 16 |
| VAT amount | 6 |
| Document total | 14 |
| Zero-rated amount | 2 |
| Project name | 14 |
| Site name | 7 |

18 of 20 classified; the 2 that are not are handwritten and route to manual
capture with that reason attached. Supplier matched to a seeded record on 13.
Project matched on all 20 — but that is **configuration, not extraction**: the
batch was created against one project and every document inherits it.

**Line items, validated field by field** against the manual transcription,
because arithmetic corroboration proves the figures agree with each other and
nothing else:

| Field | Correct | Incorrect | Withheld |
|---|---|---|---|
| Description | 31 | 2 | 0 |
| Product code | 26 | 3 | 4 |
| Quantity | 32 | 1 | 0 |
| Unit | 23 | 0 | 9 |
| Unit price | 32 | 1 | 0 |
| Line total | 33 | 0 | 0 |
| VAT treatment | 0 | 0 | 33 |
| Document reference | 32 | 0 | 1 |

The wrong values are OCR reading a letter as a digit, not logic errors.

**The denominator**: **55 item rows across 12 distinct table layouts**, counted
from the manual transcription by table shape. So **34 of 55**. An earlier report
said "8 line items" with no denominator and later estimated 24; both are
superseded. The 33-versus-34 discrepancy in an earlier report was an arithmetic
slip adding up console output — 34 is right, and none of the 34 come from the
duplicate upload.

## 7. The scan-to-invoice-to-delivery journey

**20 steps out of 20, in both arrival orders.** Driven through the real
ingestion service against a disposable staging database.

1. A supplier invoice generated outside the system uploads and is classified.
2. Its number and total are extracted and corroborated; its material line is
   extracted; its supplier is matched to an existing record.
3. **A genuine internal supplier invoice record is created**, with its line
   items, and **no purchase order is required**.
4. The original document stays attached to that invoice.
5. A delivery note uploads and is classified. One with no receiving site is
   **refused rather than guessed**, and selecting a site is recorded as the
   manual step it is.
6. The delivery note is **automatically linked to the invoice, `CONFIRMED` at
   0.90, on the reference printed on the document**.
7. Quantities reconcile per material, and a short delivery shows as an
   outstanding quantity.
8. With the documents in the reverse order, the same link is made.

The two wrong cross-pairings are left as 0.30 proposals rather than confirmed.

Getting there meant closing a four-layer gap. **One correction to how this was
first described:** the matcher proposes any pair reaching 0.15, so a same-day
pair clears that on timing alone and is proposed without a reference — 0.75 is
a description-similarity threshold inside one signal, not the proposal
threshold. What a reference changes is that it sets `explicit`, the only thing
that lets a link be **auto-confirmed** instead of left as a weak suggestion
among others. The client's pair sat at 0.2 as a proposal; it now reaches 0.90
and confirms. The other three layers stand: the importer wrote only provenance
text into the two fields it reads; the
cleaned description is cut before the reference, which on the client's own
invoice sits inside the line text; and the extraction mapping hardcoded
`"stock_code": None` and dropped unknown keys, so the parser's work never
reached the pipeline at all.

**One honest limitation**: the client's own twenty documents cannot demonstrate
this end to end, because there is **no invoice/delivery-note pair among them** —
the one invoice that cites a delivery note cites one that is not in the batch.
The journey therefore uses generated documents that mirror the real pattern.

## 8. Historical import readiness

21 uploads, 20 unique documents, **nothing posted**.

| Category | Count |
|---|---|
| Requires project or site selection | 9 |
| Requires supplier confirmation | 5 |
| Requires financial verification | 3 |
| Requires manual capture | 2 |
| Duplicate | 1 |
| Requires material correction | 1 |
| Ready for authorised posting | 0 |

**Only 2 of the 20 can create a supplier liability at all**, and both are tax
invoices. The rest are purchase orders, quotations, pro formas and one delivery
note, none of which creates a payable — which is what keeps a quotation from
becoming a second liability beside the invoice that follows it.

Both liability documents currently sit in "requires project or site selection".
`AI_IMPORT_AUTO_POST_ENABLED` is `false` and no record was posted anywhere.

The per-document list is at
`C:\Users\junsm\Documents\HMH-Confidential\IMPORT_READINESS_2026-12-02.md`.

## 9. Financial integrity

Findings 19, 20 and 21 fixed this session, all in `docs/FINANCIAL_INTEGRITY_AUDIT.md`:

- **19** — the dashboard's outstanding total ignored credit notes entirely. A
  R10 000 invoice with a R4 000 credit read as R6 000 on the invoice screen and
  R10 000 on the dashboard.
- **20** — a credit note in a payable status subtracted itself twice, reading
  R4 000 owing where R6 000 was. Found by the third test written for finding 19.
- **21** — the same two mistakes in `procurement_analytics_service`, so two
  screens reported one quantity and disagreed.

**Every balance surface audited against every other**: invoice detail, supplier
account, dashboard, analytics, BOQ reporting, receipt matching, allocations. One
difference is deliberate and documented so nobody "fixes" it — the supplier
account nets every credit note because it answers what is owed in total, while
the invoice-level figures net only *allocated* credit, because an unapportioned
credit is not set against any particular invoice.

Partial payments and allocated credits cannot be double-counted: they read
different tables, and tests pin it.

**Cash refunds are not supported.** A supplier credit reduces what is owed; it
is not a record of money coming back, and whoever reconciles a bank statement
will not find the receipt side of a refund here. Building one is a feature.

## 9a. The test suite was validating a schema that exists nowhere else

The finding that justified the isolated run, and the most consequential one of
this work.

The test database is built by `create_all()` from the ORM models. Production is
built by Alembic. **Any disagreement between the two is invisible to every
test.**

**Live, and now fixed.** `Payment.payment_date` was `nullable=True` in the model
and `NOT NULL` in migration 0001. The request schema accepts it as optional, the
service passed it through, and the payments screen sends `null` when the date
box is left blank. So **every payment submitted without a date was a 500 in
production**, while 2174 tests passed. Fixed in three places: the model now
matches the database, the service refuses with a sentence rather than letting
the database raise, and the form marks the field required and says why.

Deliberately **not** defaulted to today. Reconciliation, supplier statements and
ageing all place a payment by that date, and putting an invented date on money
is worse than refusing the request.

**Latent, and deliberately not fixed in this release.**
`item_aliases.alias` and `usage_remaining_proofs.image_url` are `NOT NULL` with
no default and the models do not declare them at all — so the ORM cannot supply
a value and the first insert would fail in production having passed every test.
**No service writes either table**, which is why nothing has hit them. A
migration dropping `NOT NULL` from both is the one-line fix; it is not in this
release because the release is anchored on head 0088 and about to deploy, and a
schema change nothing currently needs does not belong in it. Both are named in
the guard so the next feature to touch those tables is told.

**The guard.** `tests/test_model_migration_parity.py`, three tests: nullability
compared against the ORM's metadata, failing only on the dangerous direction
(model optional, database required — the reverse is safe and there are 21
pre-existing cases); `NOT NULL` columns the models never declare; and the
payment refusal itself. Checked for vacuousness: reverting the model makes it
fail naming `payments.payment_date`. It skips, with a reason, on a
`create_all()` database, because there it would pass without checking anything.

**Two test defects the same run exposed.** `test_upload_rejected_oversize`
asserted a 5 MB cap while the shipped default is **20 MB** — it passed only
because of the developer's `.env`, so on a clean checkout a 6 MB upload was
accepted. And the item-alias fixture inserted through the ORM, which cannot
satisfy that table's real schema.

## 9b. A pattern worth more than any single finding

Four times in this work a result came from a measurement that bypassed the path
being described:

1. **The extraction engine instead of the ingestion path** — hid a storage
   defect that failed all 20 documents.
2. **A CI gate whose steps were run by hand but which had never executed** —
   failed on its own `SECRET_KEY` the first time it ran.
3. **A change left unstaged** while the journey was re-run against the working
   tree and reported 20 of 20.
4. **A test schema built from the models** instead of the migrations — hid a
   500 on the payments endpoint.

Each was found by checking, not by the tests. The counter is cheap and is now
written into the work: drive the real entry point, trigger the real workflow,
read `git status` before believing a run, and build the test schema the way
production's is built.

## 10. Security findings and the credential rotation

**Treat the published administrator password as compromised.** It was a string
literal in three seed scripts, it is in published repository history, and
`main.py` ran one of those scripts on startup whenever `RUN_STARTUP_SEED=true` —
resetting the account on every run and printing the value to stdout, which puts
it in the deploy log. The script's own comment says the flag was meant to be
"enabled only long enough to seed production once".

Fixed in the code: passwords come from the environment or are generated and
written to a file opened `0600` whose path is printed instead of its contents; a
seeder refuses a target that looks live on two independent signals; the refusal
runs before the app package is imported; an existing account keeps its password
unless `--reset-password` is passed; and `main.py` declines the startup seed when
`APP_ENV` is production. 25 tests, two of which read the scripts as text so the
literal cannot come back unnoticed.

**The remediation needs your authorisation and is not done.** In order:

1. Confirm `RUN_STARTUP_SEED` is unset or `false` on `hmh-backend`. If it is
   true, turn it off **first** — otherwise the next deploy undoes the rotation.
2. Change the password through the application, signed in as the owner. Not
   through a seed script: a seeder also normalises role, active flag and lockout,
   so it can quietly undo a deliberate account state.
3. Revoke existing sessions where the platform supports it.
4. Read the deploy logs for any run that executed the old script — that is the
   second place the old value lives — and decide whether those logs need
   restricting or removing.
5. Review authentication logs for access you do not recognise.
6. Update `AUDIT_PASSWORD` for the browser suite, which signs in as the same
   account.

Keep this separate from an ordinary application deployment. Full procedure in
`hmh-backend/RUNBOOK.md`.

Also outstanding: `/openapi.json` is publicly readable on production. Not a
vulnerability by itself — it is how the deployed commit was identified — but
worth a decision.

## 11. Company access

Settled and needing no decision: new accounts are confined by default,
group-wide access can only be granted by an account that already holds it, an
account for which no company can be established is created confined and flagged
for review, and enforcement covers the background worker — a revoked user's
queued import cannot post.

**Needing your decision**: the list of accounts still at `ALL_COMPANIES`.
It could not be produced here — the review endpoint is part of this work and was
not deployed when the check ran, and the local development database was
unreachable all session. Once deployed: `GET /api/v1/company-access/review`,
signed in as an office administrator or above. Save the response privately; it
names real people and does not belong in a pull request.
`C:\Users\junsm\Documents\HMH-Confidential\COMPANY_ACCESS_REVIEW_2026-12-02.md`
explains what the review decides and why nothing guessed.

## 12. Production deployment baseline

> ### The live site is broken right now, and merging PR #12 caused it
>
> Merging PR #12 **auto-deployed the frontend** from `main` — the served bundle
> changed from `index-Ca5OKqwA.js` to `index-Bwl28sdx.js` — and the **backend
> was not deployed**. It is still on `4232d83`, 473 paths, verified after the
> merge.
>
> So the live frontend calls four routes the live backend does not serve:
> `invoice-po-links`, `invoiced-position`, `purchase-orders/match` and
> `boq-financial-position`. Each returns 404. This is the same class of failure
> as the morning's skew, reintroduced by the merge.
>
> **Deploying the backend fixes it**, and that deploy also runs 0086–0088, so
> take the backup first and follow the sequence below.
>
> Two of this section's open questions are answered by that, with evidence
> rather than a dashboard:
>
> - **Vercel production auto-deploys from `main`: yes.** The bundle changed
>   after the merge.
> - **Render auto-deploy: no, or not tracking `main`.** The backend was
>   unchanged roughly four hours later.


| | Running | Established by |
|---|---|---|
| Frontend (Vercel, `app.hmhgroup.co.za`) | `4232d83` at the time of checking | response headers; served chunks call three routes `main` has and none of the nine that exist only after it |
| Backend (Render) | `4232d83` at the time of checking | live `/openapi.json` listing **473 paths, an exact set match** against an offline build of `origin/main`, where the two other candidates differ by 9 and 12 routes |
| Database | **0085**, `Derived:` not read | `startCommand` is `alembic upgrade head && uvicorn`, documented fail-closed, so a serving app implies the deployed commit's head |

Earlier the same day the backend was still on pre-`0083` code while the frontend
was on `4232d83`, so every invoice-line, reconciliation, credit-note, receipt and
statement call returned 404. A redeploy closed that window.

**Note that `main` has since advanced** — PR #12 merged — so production is now
behind `main` rather than level with it, and the next backend deploy will run the
0086–0088 migrations.

The database revision remains a derivation because nothing deployed reports it.
This release adds the applied revision and a `migration_in_sync` flag to
`/health/db`, which makes it a one-line check.

## 13. Migration and the tested rollback

**0085 → 0088**, rehearsed on a disposable database seeded with representative
rows. Invoice totals, line totals, payment totals, legacy `purchase_order_id`
links and user roles all unchanged; `credit_note_allocations` created and the two
new invoice columns added; **0088's back-fill produced an allocation row from an
existing link**; nobody locked out by 0086; a repeat upgrade a no-op; a downgrade
to 0085 and back up leaving every invariant where it started.

**PostgreSQL 15 is proven for this database**, not assumed: 0087 and 0088 use
`UNIQUE … NULLS NOT DISTINCT`, and 0084 uses the same syntax and is already
applied, so an older server would have failed when 0084 ran.

**The rollback.** An earlier version of the release plan said the previous
release runs against the 0088 schema unchanged because the schema is additive.
**That is wrong.** Run the old code against a 0088 database and Alembic cannot
resolve the revision the database is stamped with — `Can't locate revision
identified by '0088'` — and because `startCommand` is
`alembic upgrade head && uvicorn`, **uvicorn never starts.**

**The recommended rollback is a revert build, not a stamp.** The stamp
procedure works mechanically and was tested, but it is now documented as a last
resort, because it costs three things:

- It makes the recorded revision **lie** — the database would say 0085 while
  physically carrying 0088's table and columns, and `/health/db` would report
  "in sync" and be wrong.
- It drops the **company-access enforcement**: `users.company_scope` defaults to
  `ALL_COMPANIES` at the column level and the narrowing lives in the new
  `create_user`, so every account created while rolled back gets group-wide
  access.
- It drops the **credit-note accounting**: the old build cannot read
  `credit_note_allocations`, so a part-credited invoice reads at full value on
  every screen.

The revert build instead: branch from the released commit, revert only the
offending commits, **leave `alembic/versions/` alone** so the build still knows
0088 and `upgrade head` is a no-op, keep the company-scoping and credit-reading
code unless the fault is in them, and deploy it forward like any other release.
The version row stays true, migrations stay resolvable, and the rollback is
reviewable as a diff instead of performed under pressure. Tag the release so
there is an unambiguous commit to branch from.

Never: `alembic downgrade 0085` in production (it **drops**
`credit_note_allocations`), changing the recorded revision as routine recovery,
or point-in-time recovery for a code problem. Full procedure in
`docs/RELEASE_PLAN_0088.md`.

## 13a. Matching safeguards

Because the importer now copies the printed row text into the field the matcher
reads, an explicit reference fires far more often than it used to — so the
guards around automatic confirmation were tested directly rather than assumed.
Two gaps were found and closed:

- **A delivery note already confirmed against one invoice could be
  auto-confirmed against a second.** One delivery can legitimately be billed by
  two invoices, so the second link is not refused — but confirming it with
  nobody looking lets the same delivered materials settle twice. It now stays a
  proposal.
- **Two invoices citing the same delivery note could both confirm.** The
  ambiguity rule exempted any explicit reference, on the reasoning that a
  document naming another is not in competition with one that merely resembles
  it. True, and not the whole story: it is very much in competition with a
  second document naming the same thing. An explicit reference is now exempt
  only while it is the **only** one.

Already safe, and now pinned by tests: cross-supplier and cross-project pairs
cannot arise at all, because the candidate query requires both to be equal; and
two documents naming **different** purchase orders carry a 0.30 penalty as
evidence against the pair.

A correction to how this was first described: the proposal threshold is 0.15,
not 0.75 — so a same-day pair is proposed on timing alone, without any
reference. What a reference changes is that it sets `explicit`, the only thing
that permits automatic confirmation. Reference-free pairs therefore remain
discoverable as proposals for manual reconciliation, which is the behaviour
wanted.

The legitimate case still confirms: the journey is 20 of 20 with these guards
in place.

## 14. CI verification

**The gate ran, failed, was fixed, and now passes.**

Merging PR #12 put `verify.yml` on the default branch, which registered the
workflow, which ran it — **four runs, all red.** The `SECRET_KEY` in the backend
job was 25 characters and `config.py` refuses anything under 32, so the job died
on its first step. The frontend job was green in every run.

Every step in that gate had been run by hand; the workflow itself never had,
because the API reported zero registered workflows and that was taken as an
explanation rather than a warning. The one thing not verified was the thing whose
job is verifying.

Now green, and green on every commit since: `cab5684`, `2c02662`, `f9fa7da`,
`3d1c1f9` and `f868844` all pass both jobs, and the `push` run on `main` after
PR #13 merged passed as well. A Vercel preview is a deployment, not CI, and is
not counted as verification here.

## 15. Production OCR

**The production service has no local OCR, and the Docker image passing its own
tests does not change that.** Render runs the native Python runtime, which has no
step that can install a system package.

Two ways forward, both prepared and neither applied, with the exact
configuration in `docs/PRODUCTION_OCR.md`: point the service at
`hmh-backend/Dockerfile` (which installs tesseract and **fails the build without
it** — verified: the image builds and reports `local_ocr: True` with the binary
at `/usr/bin/tesseract`, both at build time and when run), or set
`ANTHROPIC_API_KEY` in the dashboard. The second is the only option that reads
the two handwritten documents.

A defect found on the way: `pytesseract` was never declared in
`requirements.txt`. It was installed on one machine, so extraction worked there
and would have reported local OCR unavailable anywhere built from the
repository.

## 16. What needs you

0. **Deploy the backend — this is costing something right now.** The live site
   is 404-ing four routes because the merge deployed the frontend and not the
   backend. Back up first; the deploy runs 0086–0088.
1. **Rotate the administrator password**, following §10 in order — the flag
   first. Needs your authorisation; not done.
2. **Decide the production OCR route** — Docker image or vision provider.
3. **`ANTHROPIC_API_KEY`** is still the only genuine external blocker. Nothing
   has ever called a live provider.
4. **Produce the company-access review list** once this is deployed, and decide
   each account.
5. **Deploy**, when you choose: backend first, then read `/health/db` and
   confirm `0088`, then the frontend.
6. **Merge PR #13**, or not. Claude will not merge it.
7. **Two items in published history**: the client identifiers that remain in
   merged commits, and whether to restrict or remove deploy logs that may carry
   the old password.
