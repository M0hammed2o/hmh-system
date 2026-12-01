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

### 1.1 Office-level roles have no company boundary (pre-existing, system-wide)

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
