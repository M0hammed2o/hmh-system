# Release handover — 4 December 2026

**For HMH's owner, and for whoever holds Render and Supabase access.**

The exact dashboard steps are in [`RENDER_CHANGE_SHEET.md`](RENDER_CHANGE_SHEET.md).
This document says what is released, what was actually verified, and what is
still waiting on a person.

---

## 1. What is released

| | |
|---|---|
| Pull request | **#15**, merged 2026-12-03 22:55 UTC |
| Merge commit | **`1d0a776`** on `main` |
| Final code commit | **`c4bdd00`** |
| Database revision | **0088** — unchanged by this release |
| CI on the merged state | **passing** (`1d0a776`) |
| Frontend (Vercel) | **live** — already serving `c4bdd00` |
| Backend (Render) | **not deployed** — still serving `b518d6fc1e08` |

A documentation-only follow-up is open as **#16** (plus two later commits on the
same branch). It contains no application code and can be merged whenever
convenient.

### What it changes

- **The material request stuck on step 3 is unblocked.** Step 3 now completes
  when the supplier has actually been contacted — the system sent the enquiry,
  somebody marked it sent by hand, or it was **skipped** — and a new **Skip
  Email** button does the last of those without pretending an email was sent.
- **A release can no longer serve a schema it does not match.** `/health/ready`
  returns 503 while the database revision is not the one the build expects, so
  an un-migrated build never takes traffic. This is the permanent guard against
  the 3 December authentication outage.
- **Production will refuse to sign tokens with the published development
  secret**, failing the boot rather than warning.
- **A rate-limited or failed sign-in no longer claims the password was wrong.**
- Two concurrency and correctness fixes: simultaneous skips write one record,
  and skipping advances the pipeline to step 4 rather than leaving it waiting.

---

## 2. Verification — what ran, and where

| Suite | Result | Environment |
|---|---|---|
| Backend tests | **2,234 passed, 2 skipped, 0 failed** | PostgreSQL 16, schema built by Alembic to 0088 |
| Browser suite | **62 passed of 68** | Chromium, local stack, one group at a time |
| Frontend unit tests | **37 passed** | vitest |
| Typecheck | clean, both projects | `tsc --noEmit` |
| CI | passing on `c4bdd00` and on `main` at `1d0a776` | GitHub Actions |

Browser suite by group: procurement **36/36**, skip-email **4/4**, fuel
**11/11**, vehicle **7/7**, full-system-audit **4/10**.

**The six failures are all one known thing** — cases 3, 4, 5, 6, 7 and 10 of the
ten specified in [`BROWSER_SUITE_STATUS.md`](BROWSER_SUITE_STATUS.md) as needing
a fixture no committed seeder creates: 35 synthetic repairs, 11 fuel entries, a
second vehicle, a mixed-cost repair, and a BOQ with two rows for one item. Every
failure in the suite is accounted for and **none is a product defect**. The
behaviour they cover is exercised by the backend tests; what is missing is the
browser fixture, which is roughly a 150-line seeder and is not written.

### Things that were *not* verified, stated plainly

- **No part of this release has run in production.** Every figure above is from
  a local stack or CI.
- **The live AI extraction provider has still never been called.** There is no
  API key configured, so that code path is unexercised outside its own tests.
- **Two production settings could not be read** without a signed-in account,
  which I do not have: whether document storage reports Supabase, and whether
  automatic financial posting is off. Both are in the change sheet as checks for
  you. The strong indication on storage is that it is correct — the build
  refuses to start outside development unless Supabase is configured, that guard
  is in the running build, and the service is up.
- **The three regression failures seen during the long run were connection
  contention, not defects.** Re-run alone, that file passes 10/10 in 12 seconds.
  The 2,234 figure is the corrected one.

---

## 3. The one action that matters today

**Deploy the backend.** Until then the frontend is a release ahead: the Skip
Email button is visible, its endpoint returns 404, and the button shows
*"Skipping the supplier email is not available on the server yet"* — safe, but
**the request that prompted this work is still stuck on step 3.**

Nothing in production is broken by the current state. Nothing improves either.

This release has **no schema change** (`main`'s head is 0088; production has
0088 applied), so the migration step does nothing and rollback is a code
rollback with no database restore.

---

## 4. Security position

### Verified

- Production cannot seed an administrator account on startup. The call site
  refuses when `APP_ENV` is production, and the seed scripts refuse it
  themselves. Production reports `env=production`.
- The company access panel is **read-only** — two GETs, no mutation. The backend
  can replace a user's company grants, and that route is deliberately not wired
  to the review screen.
- No staff permissions were changed by this release.
- Automatic financial posting is `False` by default in code and declared `false`
  for the service. Nothing reaches stock, supplier balances or the ledger
  without a person approving it.
- Uploading a document posts nothing, in any circumstance.

### How sessions actually behave — worth knowing before you need it

Tokens are stateless JWTs. There is **no token blacklist, no token version and
no session list**, so you cannot revoke one specific session while leaving the
account usable. What you *can* do:

| To do this | Do this | Effect |
|---|---|---|
| Cut off one person immediately | Set their account inactive | **Immediate.** Every request re-reads the live user row and returns 401 for an inactive account. |
| Sign out everybody | Rotate `SECRET_KEY` and redeploy | Immediate and total — including you. |
| Sign out somebody by changing their password | **This does not work** | Nothing binds a token to the password. Existing tokens keep working until they expire. |

Access tokens last **8 hours**, refresh tokens **7 days**. So if an account must
be stopped, deactivate it — do not rely on a password change.

### Needs your decision

1. **`SECRET_KEY`** — must be confirmed before deploying; the new build refuses
   to start on a placeholder. Criteria are in the change sheet. If it has to be
   replaced, **every user is signed out at once**. Do not send me the value.
2. **Administrator password rotation** — yours to perform; I have neither read
   nor set any production credential.
3. **The login rate limit, which I recommend raising.** It is **10 per minute per
   IP**, covering `/auth/login` and `/auth/refresh` together, and one sign-in
   uses both — so behind a single office connection it is a whole-company
   budget that runs out after about five people in the same minute. They are now
   told to wait a minute rather than that their password is wrong, but they are
   still held up. The real brute-force control is the per-account lockout (five
   failed attempts, thirty minutes), which is unaffected. **Suggested:
   `AUTH_RATE_LIMIT_PER_MINUTE=60`.** It is now genuinely settable; until this
   release the variable was read by nothing and the limit was hardcoded.
4. **Nine accounts reach every company.** Migration 0086 narrowed no accounts in
   production and left those nine. The panel under Users shows exactly who. No
   change should be made without your explicit instruction, and I have made
   none.

---

## 5. The twenty historical documents

Prepared, measured, and **none posted to anything**.

| | |
|---|---|
| Classified automatically | **18 of 20** |
| Document reference read | 15 of 20 |
| Document total read | 14 of 20 |
| **Figures returned that disagree with the document** | **0** |
| Material lines read | 34 of 55 |
| Posted to any ledger | **none** |

Only **2 of the 20 are supplier tax invoices**; one is a delivery note. The
other seventeen are quotations, pro-formas and HMH's own purchase orders, which
need authorising but cannot create a supplier liability.

The engine declines rather than guesses — a blank means "read it off the
document", never zero. Site allocation is manual for the whole batch: seven
documents name a site and none matched a site record, so nothing was allocated
to a wrong site.

The per-document list of what each one is waiting for is in a private report
held **outside this repository**, because it names real suppliers, account
numbers and figures.

**What remains is yours:** uploading them for review and approving them one at a
time against the paper. These are real historical balances; a mistake becomes a
wrong supplier statement. Nothing here should be posted in bulk.

---

## 6. AI extraction

Configured and working in its degraded mode on purpose: documents are stored,
fingerprinted, de-duplicated and queued for human review, and read with local
OCR (tesseract). That is what produced the figures above.

To enable the AI path, one external credential is needed —
**`ANTHROPIC_API_KEY`** in the Render dashboard, plus `ANTHROPIC_WORKSPACE_ID`
only if the key is organisation-scoped. This is a genuine external dependency
and a spending decision; everything on our side is ready.

Leave `AI_IMPORT_AUTO_POST_ENABLED=false`. Turning it on is a business decision
to be taken on measured accuracy, not a deployment setting.

---

## 7. Known gaps, so nothing is a surprise later

1. Six browser cases need a synthetic seeder (~150 lines). Specified, not
   written.
2. The live AI provider has never been called.
3. `RATE_LIMIT_PER_MINUTE` is not implemented — there is no general per-request
   limiter, only auth and OCR. The setting now says so instead of implying
   otherwise.
4. Render auto-deploy stays **off** deliberately: the frontend auto-deploys from
   the same branch and the backend must go first. Until that order is automated,
   every release needs the manual backend deploy in the change sheet.
5. `render.yaml` is **not applied** to the running service, which is
   dashboard-managed. The file is the intended configuration and says so at the
   top; the dashboard is the truth.
