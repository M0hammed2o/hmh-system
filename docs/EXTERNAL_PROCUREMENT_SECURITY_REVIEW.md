# Security review: external procurement, invoice line items, credit notes, receipts, statements

Written for: whoever signs off migrations 0084 and 0085 before they reach the
live HMH database.

Scope: everything added by migrations 0083, 0084 and 0085 — the
invoice↔delivery links, invoice line items, line-level allocation, credit
notes, the receipt and supplier-statement document types, and the thirteen
new API routes. Nothing below is a prediction; each item says how it was
checked.

---

## 1. Findings that need your decision

### 1.1 Office-level roles have no company boundary — **RESOLVED 2026-12-02**

> **This finding has been fixed.** Migration **0086** adds
> `users.company_scope` and the `user_company_access` table, and
> `check_project_access` now applies a company boundary to *every* role,
> including OWNER, before the project check. `accessible_company_ids` and
> `accessible_project_ids` provide the query-level filter so a list endpoint
> cannot leak a count. 25 tests in `tests/test_company_access.py` cover it,
> driving the HTTP API with real tokens and guessed-but-valid UUIDs.
>
> **What is still a policy decision, not a defect.** The migration defaults
> every existing account to `ALL_COMPANIES`, which reproduces today's
> behaviour exactly. That is deliberate: defaulting to the restrictive value
> with an empty grant table would have locked every existing account out of
> every project the moment it ran. The back-fill then narrows each account
> whose companies follow from its existing project assignments — verified on a
> populated rehearsal: a single-company user was narrowed and granted that
> company, a user working across two companies was narrowed and granted
> **both**, a user holding a project with no company recorded was deliberately
> **not** narrowed, and an office account with no project rows was likewise
> left alone.
>
> Everyone still at `ALL_COMPANIES` is listed by
> `GET /api/v1/company-access/review`, with the reason each one could not be
> resolved. **Someone has to work through that list** — it cannot be inferred
> from the data, and guessing is what the instruction "do not arbitrarily
> assign users to companies" forbids. Until it is done, office-level accounts
> still reach every company, exactly as they did before.
>
> Setting a project's `company_id` resolves everyone assigned to it at once,
> so that is the cheapest place to start.

The original finding, kept for the record:

### 1.1a Office-level roles have no company boundary (pre-existing, system-wide)

`check_project_access` in `app/dependencies.py` lets `OWNER`,
`OFFICE_ADMIN`, `OFFICE_USER`, `PROCUREMENT_LEAD` and `READ_ONLY` through
without any check, and requires a site-level role to hold an explicit
`UserProjectAccess` row. Its docstring calls that "company-wide access".

**It is not company-wide. `users` has no `company_id` column at all.** There
is no company dimension on a user, so an office-level account reaches every
project of every company in the database. Verified by reading the model —
`grep company app/models/user.py` returns nothing — and by the three tests
that originally asserted a refusal for an `OFFICE_ADMIN` with no project
access and got a success instead.

This predates all of this work and affects every endpoint in the system,
because every one of them uses this same helper. The new routes inherit
exactly the same model, which is the right call for consistency — a
different rule on thirteen routes would be a worse outcome than one rule
everybody understands.

**What this means in practice**: as long as HMH Group and Minerat staff are
the same people, nothing is exposed that those people are not already
entitled to see. The moment a company is onboarded whose staff must not see
another's, this is the gap that matters, and it is a change to
`check_project_access` plus a `users.company_id` column plus a migration
that assigns every existing user — not something to bolt onto one feature.

**It is therefore not claimed anywhere that this work provides tenant
isolation.** It provides project isolation to the standard the rest of the
system holds, which is tested below.

### 1.2 A receipt creates a payment record, and that sets the invoice to PAID

`post_receipt` writes an invoice and a `Payment` together, and
`payment_service._recalculate_invoice_status` then moves the invoice to
`PAID`. That is deliberate and it is the justification for the whole
document type: a till slip is the record of money that moved at the
counter, and booking it as an unpaid liability means somebody pays it a
second time.

It is also the one place in this work where a document causes a payment
status to change, so it is worth your eyes:

- The payment is created from the **receipt**, not from a PAID stamp on a
  supplier invoice. That stamp is still evidence only and still changes
  nothing — unchanged from before.
- `payment_method` is recorded as `CASH` and `payment_reference` carries the
  receipt number with a `-RCPT` suffix, so the two kinds of evidence cannot
  be confused in the payments list.
- The policy layer attaches `RECEIPT_CREATES_PAID_PURCHASE` at `REVIEW`
  severity to every receipt, so one never posts without a person looking at
  the amount and the supplier first.

If you would rather a receipt recorded only the purchase and left the
payment to be captured by hand, that is a one-line change — remove the
`payment_service.create_payment` call — and the cost is an unpaid payable
for money already spent, which is what the type exists to prevent.

#### Safeguards added 2026-12-02

You approved this behaviour and asked for safeguards around it. Four were
added, in `app/services/receipt_evidence_service.py` and `post_receipt`:

1. **The document must actually evidence payment.** Being classified a receipt
   is a guess about the layout, not an observation that money moved. A
   document now has to carry the marks of a completed counter transaction — a
   tender, a change amount, a payment method, a till or terminal reference —
   before any payment is written. A pro-forma that merely *asks* for payment
   is refused, and so is a bare PAID stamp. Both appear in the client's own
   batch: three PAID stamps and not one receipt, and one of those stamps is on
   HMH's own purchase order, which is self-certification.
2. **Duplicate payments are refused.** The supplier, amount, reference and date
   are checked against existing payments before one is written.
3. **An existing invoice is settled, not duplicated.** A counter sale is often
   also invoiced at month end. Where the receipt matches an invoice already on
   file, the payment is recorded against it and **no second liability is
   created**. Partial settlement is recorded as a partial payment; a receipt
   larger than the outstanding balance is refused with both figures rather
   than quietly driving the supplier's balance negative.
4. **The purchase and its payment are now atomic.** This previously allowed the
   payment to fail and left the invoice standing, reasoning that an unpaid
   invoice is at least visible. That reasoning was wrong for a receipt
   specifically: the money has already gone, so the half-written state is an
   unpaid payable for a settled purchase — and the next person to see it pays
   it again. Both writes are now inside a savepoint.

Covered by 15 tests in `tests/test_boq_financial_and_receipts.py`.

---

## 2. What was verified, and how

### 2.1 Project access on every new route

Thirteen routes added. Every one resolves the record first and then calls
`check_project_access` on the project that owns it:

| Route | Scoped through |
|---|---|
| `GET/PUT/POST /invoices/{id}/items` | the invoice's `project_id` |
| `GET /invoices/{id}/line-reconciliation` | the invoice's `project_id` |
| `PATCH/DELETE /invoice-items/{id}` | the line's invoice's `project_id` |
| `POST /projects/{id}/procurement/external-invoices` | the path project |
| `POST /projects/{id}/procurement/credit-notes` | the path project |
| `GET .../invoice-delivery/material-position` | the path project |
| `POST .../invoice-delivery/rematch` | the path project |
| `GET .../links/{id}/suggested-lines` | the link's `project_id` |
| `POST /suppliers/{id}/statement-reconciliation` | the project in the body |
| `POST /ai-import/documents/{id}/statement-reconciliation` | the document's `project_id` |

The line-scoped routes matter most: a line is reachable by its own uuid, so
checking the project only on the invoice-scoped routes would have left
`PATCH /invoice-items/{id}` as a way around project isolation. Tested with a
site-level account holding no project access, against both the read and the
write path.

The statement route takes `project_id` as a **required** body field rather
than an optional one. An unscoped reconciliation would have shown the caller
invoices from every project, including ones they cannot see — the scoping is
what makes the access check on that route mean anything.

### 2.2 Role enforcement

Reads are `ALL_ROLES`; every write is `OFFICE_AND_ABOVE`. Verified by a test
that a `SITE_STAFF` account with project access is still refused `PUT
/invoices/{id}/items` with 403 — project access is not a licence to change
financial records.

### 2.3 Direct API requests cannot bypass the reconciliation rules

The rules live in the services, not the routes, so there is no "API-only"
path around them. Verified at the service layer rather than only through
HTTP: over-allocation, cross-invoice line allocation, non-material line
allocation, incomparable units and cross-company line splits are all tested
by calling the service directly.

Two refusals are enforced by the **database** as well, so a future code path
that bypasses the service still cannot write them:

- `ck_invoice_item_zero_rated_has_no_vat` — a zero-rated line carrying 15%
  would reach a VAT return.
- `ck_invoice_kind_sign` — a positive credit note would increase what is
  owed instead of reducing it.

Both are asserted by tests that insert through the ORM and expect
`IntegrityError`, and both are mirrored into `tests/conftest.py` so the test
database refuses what production refuses.

### 2.4 Duplicate prevention

| Duplicate of | Prevented by | Checked |
|---|---|---|
| A supplier invoice | `(supplier_id, invoice_number)` uniqueness in `invoice_service.create_invoice` | existing; exercised by the credit-note and receipt paths |
| A credit note | the same rule, via `create_credit_note` | test |
| A re-scanned receipt | reference derived from the document checksum, so the second upload collides | by construction |
| Invoice lines captured twice | `capture_from_extraction` refuses an invoice that already has lines | test |
| A link proposed twice | `uq_invoice_delivery_link_pair`, plus `_upsert_proposal` and `_decided_pairs` | test: a second `rematch_project` adds no rows |
| Two allocations of one delivered line | `uq_invoice_delivery_allocation_pair` with `NULLS NOT DISTINCT` | verified directly in SQL on a populated database |
| A statement creating a second liability | the type is in `_UNSUPPORTED`; reconciliation writes nothing | test asserts the invoice count is unchanged |

### 2.5 Concurrent allocation

Three layers, strongest last:

1. Per-row: what other confirmed invoices already claim, and what the
   invoice line has already been credited with.
2. Per-request: the request's own total per delivered line, because two rows
   of 30 against a line of 50 each pass the per-row check — that check
   compares against what is already *committed*. Tested.
3. Across requests: `SELECT ... FOR UPDATE` on the link row and then the
   delivered lines in id order. A fixed order is what stops two requests
   holding half of each other's locks.

**Layer 3 is not proven by a concurrency test.** Writing one that reliably
interleaves two transactions is a different piece of work from the rest of
this suite, and it is not done. Layers 1 and 2 are tested; layer 3 is
reasoned. The dialect is checked before the lock is attempted, so on a
non-PostgreSQL backend it is skipped rather than raising — a lock that is
only an optimisation must not be able to fail an allocation.

### 2.6 Audit logging

Every write records who, when, before and after: `replace_items` (including
how many allocations the replacement discarded), `add_item`, `update_item`,
`delete_item`, `create_credit_note`, `set_allocations`, `post_receipt`,
`post_credit_note`, and the two posting paths' link counts.

`Decimal` and `UUID` are coerced to `float` and `str` in `_snapshot` before
they reach the JSON audit columns. That is not theoretical: the 2026-10-16
changelog records this exact bug class reaching production.

### 2.7 Financial posting idempotency

Unchanged and still enforced by the existing two-phase claim
(`_idempotency_key`, `_claim`, `_complete`, `_release`). The two new posting
paths use it identically, including the `_written_row_count` sample taken
before the domain call so a release can be refused if the service wrote a
record despite raising.

Line capture and matching are deliberately **outside** the claim: both are
wrapped so that a failure in either cannot undo the liability or the stock
movement that the posting exists to record. A missing line set is visible as
an invoice with no lines; a missing match is visible as an unmatched
invoice. Both are better than a rolled-back liability.

### 2.8 Reversals and unlinking

- A rejected link is kept, not deleted, so the matcher cannot raise the same
  wrong pair forever.
- Deleting an invoice line cascades its allocations, and the response
  **names how many reconciliation decisions went with it** rather than
  discarding them silently.
- A credit note nets rather than editing the invoice it credits, so the
  original invoice still reads as the supplier issued it.

### 2.9 Original documents

`_attach_source` links the uploaded document to every record posted from it,
for receipts and credit notes as it already did for invoices and deliveries.
No posting path deletes or rewrites a source document.

### 2.10 Supplier notifications

Nothing added here sends anything to a supplier. `create_external_invoice`
inherits `create_invoice`'s existing internal WhatsApp alert, which goes to
HMH staff; `create_credit_note` sends nothing at all. Verified by reading
both paths for `email_service` and `notification_service` calls.

### 2.11 Statuses stay independent

Delivery, invoice and payment are still three separate questions.
`delivery_reconciliation` reports how far a delivery has been invoiced,
`invoice_reconciliation` reports what delivery evidence stands behind an
invoice, and neither touches payment — which remains derived from `Payment`
rows by `payment_service`. Tested: a confirmed link does not change an
invoice's payment status, and a pending payment does not count as settled in
a statement reconciliation.

---

## 3. Data handling

- **No client documents are in this repository.** The 20 scanned HMH PDFs
  live outside it and were never copied in. `git status` was checked before
  committing.
- **No real figures in fixtures.** Every supplier name, document number and
  amount in the tests and in
  `scripts/seed_external_procurement_audit.py` is fictional.
- **The seed script refuses a non-local database** by inspecting the
  `DATABASE_URL` host, so fictional procurement records cannot reach a real
  system by a forgotten environment variable.
- **Playwright screenshots are written outside the repository** (under the
  system temp directory), because a path inside `docs/` is one careless
  `git add -A` from committing a screenshot of real procurement data.
- **No credentials anywhere.** The audit scripts and specs read
  `AUDIT_EMAIL` and `AUDIT_PASSWORD` from the environment and contain
  neither.

---

## 4. Deployment and rollback

### 4.1 Migrations in this release

Head moves **0085 → 0087**. Two migrations, both additive to existing tables.

| Migration | What it does | Rollback safety |
|---|---|---|
| **0086** company-scoped access | Adds `users.company_scope` (default `ALL_COMPANIES`) and the `user_company_access` table. Back-fills grants from existing project assignments and narrows only the accounts whose companies follow from them. | **Destructive on the way down.** The downgrade drops the table and the column, losing every grant and every narrowed scope. A re-upgrade re-runs the back-fill from project assignments, so any grant an administrator added by hand is gone. **Dump first** (see 4.3). |
| **0087** invoice ↔ purchase order | Adds `invoice_purchase_order_links` and `invoice_po_allocations`. Back-fills a CONFIRMED link for every invoice that already has a `purchase_order_id`. | `invoices.purchase_order_id` is never touched, so single-PO invoices survive a rollback intact. **Second and later PO links, and all allocations, are lost** — there was nowhere to hold them before. Dump both tables first. |

No column is dropped, no column changes type, and no existing row's data is
rewritten by either of them.

### 4.2 Pre-deployment checklist

1. `pg_dump` the database. Non-negotiable: 0086's downgrade loses data.
2. Confirm `PyMuPDF` and `Pillow` install in the target image. Both ship as
   self-contained wheels and need no system libraries, so Render builds them
   like any other dependency — but confirm rather than assume, because the
   rasterisation path depends on it and its previous absence went unnoticed
   for months precisely because the import failed silently.
3. Keep `AI_IMPORT_AUTO_POST_ENABLED=false`. Nothing in this release changes
   that, and every new document type posts only behind a review verdict.
4. Decide whether to set `ANTHROPIC_API_KEY`. Without it, scanned documents
   still cannot be read; with it, they can. Nothing else in this release
   depends on it.

### 4.3 Rollback

**Application only** (no schema change): redeploy the previous image. Both new
tables and the new column are ignored by the old code — `company_scope` has a
server default and the link tables are simply never read. **This is the
rollback to prefer**, and it loses nothing.

**Schema rollback** (`alembic downgrade 0085`): loses data, as above. Restore
from the dump taken in 4.2 rather than relying on the downgrade to be
reversible. Specifically:

```
pg_dump -t user_company_access -t invoice_purchase_order_links \
        -t invoice_po_allocations --data-only > pre_rollback_links.sql
pg_dump -t users --data-only > pre_rollback_users.sql
```

A `downgrade` followed by a re-`upgrade` has been exercised on a populated
rehearsal database and leaves every pre-existing table byte-identical by
checksum — but it does **not** restore the grants, and describing it as a safe
production round trip would be wrong.

### 4.4 After deployment

1. Call `GET /api/v1/company-access/review`. It lists every account that still
   reaches all companies and why. Work through it; nothing enforces a company
   boundary for those accounts until someone does.
2. Set `company_id` on any project reporting as unresolved. One project fixes
   every account assigned to it.
3. Spot-check one consolidated invoice against `GET /api/v1/invoices/{id}/purchase-orders`
   and one purchase order against `GET /api/v1/purchase-orders/{id}/invoiced-position`.


### Forward

```
alembic upgrade head     # 0083 → 0084 → 0085
```

0084 is additive: a new table, two new nullable columns on `invoices` with
defaults, and one new nullable column on `invoice_delivery_allocations`. No
data is rewritten and no back-fill runs. 0085 adds two enum values.

Verified on PostgreSQL 18:

- empty database → head, then a second `upgrade head` as a no-op
- head → `downgrade 0083` → `upgrade head`
- a database seeded at 0083 with representative historical rows (a
  header-only invoice, a delivery note with lines, a confirmed link and a
  0083-era allocation): all three tables byte-identical by checksum after
  the upgrade, the historical invoice reading `TAX_INVOICE`, and the
  historical allocation's `invoice_item_id` reading `NULL`

### Rollback

```
alembic downgrade 0083
```

`downgrade` on 0084 drops `invoice_items`, the two `invoices` columns and
the allocation column, and **restores 0083's unique index** so the table is
not left with no uniqueness at all. Any invoice line items and credit notes
captured after the upgrade are lost — they have nowhere else to live — so
take a dump first if the window has been used.

0085's `downgrade` is deliberately a no-op, following 0080: PostgreSQL has
no `DROP VALUE`, removing one means recreating the type and rewriting every
column that uses it, and any document already classified as a receipt would
have to be reassigned to something untrue. An unused label costs nothing.

### Before going live

1. `AI_IMPORT_AUTO_POST_ENABLED` stays `false`. Nothing in this work changes
   that, and with it off every imported document stops for review.
2. Take a dump of the live database before `upgrade head`.
3. The new screen is at `/reconciliation/external`; the shortcuts to it are
   on Invoice Reconciliation and Deliveries.
4. Nothing here requires an AI provider. The matcher, line items, credit
   notes, receipts and statement reconciliation all work on records already
   in the system — see `EXTERNAL_PROCUREMENT_EXTRACTION_BLOCKER.md` for what
   the extraction side still needs.
