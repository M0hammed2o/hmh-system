# Financial integrity audit — commits 53cf450 and c137523

Written for: whoever reviews or maintains the procurement reconciliation code.

An independent review of the invoice line-item, reconciliation, credit-note,
receipt and statement code, looking specifically for defects that produce a
wrong number in a supplier's balance or on a VAT return. Fifteen findings: three
critical, seven important, five minor. **Eight are fixed here**; the rest are
recorded with a judgement about why they were left.

Two of the three criticals were introduced by the work under review. One was
introduced by the receipt safeguards added the same day, which is a useful
reminder that a safeguard written in a hurry is still new code.

Each fix has a regression test in `tests/test_audit_fixes.py` named for the
finding. Where a test could plausibly be vacuous the fix was reverted and the
test confirmed to fail — recorded below as **proven**.

---

## Fixed

### 1. CRITICAL — `_release()` called with two required arguments missing

`ai_import_posting_service._settle_existing_invoice` called
`_release(db, posting.id, str(exc), entity_type=...)`, but `_release` declares
`project_id` and `count_before` keyword-only with no defaults.

The error path therefore raised `TypeError` instead of the intended refusal. A
receipt whose payment failed gave the operator an unhandled 500, and because the
claim row had already been committed and was now never released, **every
subsequent retry of that document was refused as already-posted**. The receipt
became permanently unpostable.

Found by an AST sweep of all fourteen call sites; thirteen passed all three
arguments and one passed one. The test is that sweep, so a future call site
cannot reintroduce it.

### 2. CRITICAL — the receipt "savepoint" could not roll back the invoice

`post_receipt` wrapped its payment in `with db.begin_nested():` and told the
operator, on failure, that "nothing was saved; retry the import". Both halves
were false:

* `invoice_service.create_invoice` ends with `db.commit()`, so the invoice was
  already durable before the savepoint opened;
* `payment_service.create_payment` also commits, straight through the enclosing
  savepoint.

So on a payment failure an unpaid payable existed for money that had already
left the till — **precisely the state the comment said the block prevented** —
and the operator was told the opposite.

Replaced with explicit compensation: the invoice created moments earlier is
deleted again, `_attach_source` deferred until after the payment succeeds so
there is only one row to undo, and if the compensating delete itself fails the
refusal **names the invoice number** so somebody can find it before it is paid
twice.

### 3. CRITICAL — over-allocation unchecked while a link was only proposed

All three over-allocation guards in `set_allocations` are gated on
`link.status == LINK_CONFIRMED`, and `confirm_link` did not re-check. That is
correct while a link is a proposal — a suggestion that over-claims should be
correctable, not refused — but it left the ordinary path open:

```
propose  →  allocate 200 against 50 delivered  →  confirm
```

Both consequences are silent: the delivery reports `OVER_INVOICED` after the
fact, and a legitimate second invoice for the remaining quantity is refused
because 200 is already claimed. Every existing over-allocation test went through
a helper that created an already-confirmed link, so the proposed path was
untested.

`assert_allocations_within_limits` now runs in `confirm_link` before the status
moves, naming both figures. **Proven**: the test fails without it.

### 4. IMPORTANT — every credit note with lines reported a false discrepancy

A credit note's header is negative by convention so that every existing
`sum(total_amount)` nets it without a special case. Its lines are positive and
*cannot* be otherwise — `InvoiceItemWrite` constrains quantity to `gt=0` and
migration 0084 enforces it in the database.

`reconcile_against_header` compared the two directly, so a credit note for
R1 150.00 reported a `DISCREPANCY` of R2 300.00 — exactly twice its value —
permanently, in the one state the function documents as never auto-resolvable.
It silted the review queue with findings that were never real.

`material_position` and `boq_financial_service` already compensated for the same
asymmetry; this was the one consumer that did not. **Proven**: reverting the fix
fails the test.

### 5. IMPORTANT — `vat_rate_used` was accepted everywhere and written nowhere

`InvoiceCreate` has carried `vat_rate_used` all along, three callers populated
it, and the `Invoice(...)` constructor never passed it — so the column fell to
its `server_default` of 15.00 on every invoice ever created.

That default is load-bearing in the other direction: `_build` passes
`default_vat_rate=invoice.vat_rate_used` *specifically* so a 14%-era historical
document is not re-rated at today's rate. The defence never engaged. A 14%
invoice for R1 140.00 had its lines derived at 15%, producing a false
`DISCREPANCY` on an arithmetically perfect document and R10.00 of input VAT that
was never charged. **Proven**: reverting the fix fails the test.

### 6. IMPORTANT — a zero-rated line was left not adding up

A zero-rated line printed with a VAT rate had the VAT correctly zeroed and kept
its printed VAT-inclusive total, leaving the stored row at excl 1 000.00,
VAT 0.00, incl 1 150.00. `line_totals` then reported R150.00 of VAT inside the
inclusive total with R0.00 recorded against it, so a VAT return built off the
per-treatment breakdown was wrong by that much per line.

The printed-figure rule still holds for every figure there is reason to trust.
There is no reason to trust this one: it was computed from a VAT amount the same
document says cannot exist. On a line carrying no VAT the inclusive total is the
exclusive total, and the substitution is reported.

### 7. IMPORTANT — the reverse matching pass re-admitted credit notes

`rematch_project` excludes credit notes on the forward pass, with the reason
spelled out: matching one against a delivery note as though it were an invoice
shows the material as paid for twice. `propose_for_delivery` filtered on supplier
and project only.

So a credit note whose notes quoted the delivery number — a very ordinary way to
write one — scored as an explicit reference, and because `rematch_project`
confirms explicit matches automatically, it was **linked with no human in the
loop**. The delivery then showed two confirmed links and dropped out of the
unmatched list.

### 8. IMPORTANT — a failed line capture left an orphaned committed header

`create_external_invoice` calls `create_invoice`, which commits, and then
`replace_items`, which commits separately. A line failing validation left a
committed liability with no lines, while the caller — who saw a 400 — believed
nothing had been saved. The corrected retry then collided with the invoice
number, so the document could never be captured properly without a manual
delete.

The header is now removed again, and if that removal fails the error names the
invoice number rather than leaving it to be discovered.

### 9. IMPORTANT — `boq_item_id` and `site_id` taken from the request unchecked

`_build` goes to real trouble over a line's `project_id` — refusing one from
another company, and refusing the unknown-company case explicitly — and then
wrote `boq_item_id` straight from the request. That is the field that actually
routes money.

A line on project A pointing at project B's BOQ item is counted in A's
`allocated_to_boq_excl_vat`, because the report scopes its query by the
*invoice's* project, but dropped from A's per-item listing, which walks only A's
own BOQ items. The project total and the sum of the rows beneath it then
disagree — by R48 000 in the reviewer's worked example — with nothing anywhere
saying why. `site_id` had the same gap.

### 10. CRITICAL — the enum was compared as a string, so no payment counted as settled

Found in review of this very work, not in the commits under audit.
`str(PaymentStatus.APPROVED)` is `"PaymentStatus.APPROVED"`, not `"APPROVED"`,
so `.upper()` on it matched nothing. Two places compared it that way:
`boq_financial_service._payments` and
`receipt_evidence_service.outstanding_on_invoice`.

Two consequences, and the second is the dangerous one. The BOQ report showed
**R0 paid on every project**, with the whole invoiced total still outstanding.
And `outstanding_on_invoice` reported a fully settled invoice as fully
outstanding — so a second receipt for an invoice already paid would be accepted
as a *partial payment* against a balance that does not exist. That is exactly
the duplicate payment the receipt safeguards were written to prevent.

Both now filter on the enum members in SQL, the way
`supplier_statement_service` already did. The existing test only exercised
`PENDING`, which passes either way; the four new ones cover `APPROVED` and
`PAID`, and were **proven** by reverting the fix.

---

### 11. IMPORTANT — a statement line's document number was read into its amount

Found in the browser, not by reading code — which is the argument for running
the browser suite at all.

`parseStatementLines` matched `^(.*?)[\s,;	]+(-?[\d][\d\s.,]*)$`. The
reference is lazy and the amount class allows internal whitespace, which it
must, because a statement prints `5 750.00`. So

    Tax Invoice 40156 <tab> 5 750.00

split as reference `Tax Invoice` and amount `40156 5 750.00`, stripped to
**401 565 750.00**. A R5 750 line was read as R401 million; the on-screen
statement total came to R1.86 billion against a R13 168 balance, and the
reference — now missing its document number — matched no invoice, so a line
this system *does* hold was reported as not recorded.

Nothing is posted from a statement, so no liability was created. What it
destroys is the finding the screen exists to produce: an uncaptured invoice
hiding in a supplier's statement.

The amount is now built from the last whitespace-separated token and extended
leftward only while the join is a real thousands group — the token to the left
is one to three digits and the group already collected begins with exactly
three. `40156` is five digits, so it stays in the reference. Twelve
representative lines were checked, including comma-decimal, point-decimal,
thin-space thousands, and a parenthesised credit.

---

### 12. IMPORTANT — the external procurement screen rendered nothing at all

`projectsApi.list()` returns a page object, `{items, total, …}`.
`ExternalProcurementPage` passed it straight to `setProjects` and then called
`projects.map(...)`, which throws on first render. The result was a blank
screen — not a broken control, the whole page. Every other page in the
application reads `.items`; this was the one that did not.

It is a type error, and the type checker had it: `Argument of type
'PaginatedProjects' is not assignable to parameter of type
'SetStateAction<Project[]>'`. It went unseen because `npm run typecheck` runs
`tsc --noEmit` against the root `tsconfig.json`, which carries `"files": []`
and only project references — so it checks **nothing at all** and exits 0. See
the limits section.

---

---

### 19. IMPORTANT — the dashboard's outstanding total ignored credit notes

Two places in this codebase answer "what do we still owe", and they gave
different answers.

`receipt_evidence_service.outstanding_on_invoice` subtracts the credit
allocated against an invoice — that is what migration 0088 was for.
`dashboard_service.get_ops_summary` summed `Invoice.total_amount` over the
unpaid statuses and never mentioned credits. A credit note is captured as
`DRAFT`, which is not one of those statuses, so it did not net itself either.

A R10 000 invoice with a R4 000 credit allocated against it therefore read as
**R6 000 owing on the invoice screen and R10 000 owing on the dashboard**.

Overstating a liability is the safer direction to be wrong in. A figure that
contradicts the screen beside it is worse than either: whoever reconciles the
two cannot tell which to believe, and nothing written down says which is
authoritative.

Fixed by netting allocated credit out of `outstanding_total` and
`overdue_total`, with the same filters applied to the allocation sum as to the
invoice sum — so a credit against a paid invoice does not reduce what is owed
on the unpaid ones, and a credit against an invoice that is not yet due does
not reduce the overdue figure.

**Only allocated credit is netted.** A credit sitting unapportioned on the
supplier's account is not set against any particular invoice, and reducing a
particular invoice's balance by it would be guessing which invoice it covers.

### 20. IMPORTANT — a credit note in a payable status subtracted itself twice

Found by the third test written for finding 19, which was written to check a
guard was in place and discovered it was not.

A credit note is stored as an invoice of kind `CREDIT_NOTE` with a negative
total. The payable figures filtered on status alone, so for as long as nothing
advanced a credit note past `DRAFT` it stayed out of them **by accident**. Set
one to an approved status and it was counted twice: once as its own negative
total, and once as the credit netted by finding 19's fix. An R8 000 invoice
with a R2 000 credit read as R4 000 owing instead of R6 000 — wrong in the
direction that understates what is owed, which is the dangerous one.

Fixed by excluding `document_kind = 'CREDIT_NOTE'` from the outstanding and
overdue counts and sums. The column is NOT NULL with a `TAX_INVOICE` default,
so the filter excludes credit notes and nothing else.

Five tests, of which three passed before the change — a credit note not in a
payable status, an unallocated credit, and a credit against a paid invoice all
behaved correctly already, which is worth recording because it bounds the
defect rather than overstating it.


### 21. IMPORTANT — the same two mistakes, in a second place

Findings 19 and 20 were in `dashboard_service`. Checking **every** place that
sums invoice totals for a balance, rather than assuming the first one found was
the only one, turned up `procurement_analytics_service.get_dashboard_stats`
doing exactly the same two things: filtering on status alone, so an allocated
credit did not reduce the figure and a credit note in a payable status would
have subtracted itself twice.

That matters more than the first instance, because two screens were reporting
the same quantity and disagreeing with each other. Fixed the same way, and one
of the two new tests asserts the property that actually matters — the analytics
figure and the dashboard figure are equal — rather than asserting each against
a number written into the test.

### The surfaces, checked against each other

Every place that answers "what is still owed", and what each one does about
credits:

| Surface | How credits are handled | Verdict |
|---|---|---|
| Invoice detail (`outstanding_on_invoice`) | subtracts credit allocated to that invoice | correct, and the authority the others are measured against |
| Supplier account (`/suppliers/{id}` totals) | sums all invoice totals, and a credit note is stored negative, so it nets | correct |
| Operations dashboard | excludes credit notes, subtracts allocated credit | **fixed** (findings 19, 20) |
| Procurement analytics | the same | **fixed** (finding 21) |
| BOQ reporting (`boq_financial_service`) | credit notes identified by `document_kind`, tracked separately and netted | correct, and it was already explicit about it |
| Receipt matching | subtracts credited amount before deciding what a receipt settles | correct (finding 13) |
| Credit note allocations | the record the others read | — |

**One difference that is not a defect, and is worth writing down so nobody
"fixes" it.** The supplier account nets *every* credit note, allocated or not,
because it answers "what do we owe this supplier in total" — and an
unapportioned credit genuinely reduces that. The dashboard and the analytics
screen net only *allocated* credit, because they answer "what is outstanding on
these invoices", and an unapportioned credit is not set against any particular
invoice. So an unallocated credit moves the supplier account and not the
invoice-level figures. Two different questions, two consistent answers.

### Partial payments and credits are not counted twice

Verified by test: an invoice's outstanding balance subtracts payments
(`payment_service._recalculate_invoice_status` owns the payment side) and
allocated credits (`credit_note_service.credited_on_invoice` owns the credit
side), and the two read different tables — `payments` and
`credit_note_allocations`. There is no path by which one amount reaches both.
A fully credited invoice needs no payment, and a part-paid invoice with a
credit against it reports the remainder once.

### Cash refunds are not supported, and this is not a claim that they are

There is **no refund workflow in this system.** `grep` for refund across
`app/` returns one mention, in a comment. A supplier refund — money coming
back — cannot be recorded as a financial transaction today.

What exists instead is the supplier-account credit: an unapportioned credit
note sits on the supplier's account and reduces what is owed to them. That is
the correct accounting treatment for the common case, where a credit is set
against future purchases. It is **not** a record of cash received back, and
anyone reconciling a bank statement against this system will not find the
receipt side of a refund in it.

Building one is a feature, not a fix, and it is deliberately not in this
release.

## Recorded, not fixed

### 13. RESOLVED (2026-12-02, migration 0088) — a credit note could exceed
the invoice it credited

**Was.** `create_credit_note` validated project and supplier and applied no
amount test, and `outstanding_on_invoice` never looked at `credits_invoice_id`.
A R15 000 credit against a R11 500 invoice was accepted, leaving it net
−R3 500 — while `_settle_existing_invoice` refused the arithmetically identical
case for a *payment* forty lines away. A credit also did not reduce the balance
receipt matching worked from, so an invoice part-credited and then paid in full
read as part-unpaid indefinitely.

**Why a blanket ban was wrong, and still is.** Over-crediting a named invoice
is often legitimate: a supplier issues one credit covering several invoices and
prints the largest invoice's number on it, and another credits the *account*
rather than any named document — which is why `credits_invoice_id` has always
been nullable. Refusing every credit larger than the invoice it names would
have rejected ordinary paperwork.

**How it is resolved.** Migration 0088 adds `credit_note_allocations`: how much
of a credit note applies to which invoice, and optionally to which of its
lines. A credit is apportioned across the invoices it covers and whatever is
not apportioned stays a credit on the supplier's account. So over-crediting a
*particular* invoice is now impossible, while a credit spanning several is
captured in full and has somewhere truthful to go.

The checks are per-invoice and in aggregate: several credits against one
invoice cannot exceed it between them, two allocations in a single request
cannot exceed it together (the allocation loop flushes so each sees the last),
and nothing can be apportioned beyond the credit note's own face value.
Crediting across suppliers or projects is refused outright — either would move
cost somewhere no report would catch it. Line-level allocations are bounded by
the line's own value.

`outstanding_on_invoice` now subtracts credits, which closes the second half.

Two things deliberately left alone. The credited invoice keeps the values the
supplier issued — the adjustment is a separate row, so both the pre-credit and
post-credit positions stay reportable. And nothing moves stock:
`invoices.involves_stock_return` records whether material went back and is read
by no code at all, because most credits are issued for a price adjustment or an
overcharge where nothing moved, and reversing a stock movement because a PDF
arrived would take material off a site that still has it.

**Verified.** 36 tests in `tests/test_credit_notes.py`, plus two PostgreSQL
concurrency tests in `tests/test_concurrency_allocation.py` — one proving two
sessions cannot both fully credit the same invoice when released
simultaneously, one proving the lock does not serialise credits to unrelated
invoices. Migration verified up, down and up again on a throwaway database.

### 14. RECORDED — `LineArithmetic.derived` is computed and discarded

`compute_line` records which figures came from the supplier and which it
derived, and nothing stores it, so a later edit cannot tell them apart.

**Still not fixed, and deliberately.** It wants a column, and the original note
was right that it is not one to add without deciding what reads it. An unread
column is worse than an absent one: it looks like a feature, drifts out of date,
and the first consumer written against it inherits whatever was in there. The
decision to make is whether the invoice line editor should visibly distinguish
a printed figure from a computed one — a product question, not a defect.

### 15–18. RESOLVED (2026-12-02)

* **`.quantize()` without `ROUND_HALF_UP` — fixed.** Four sites: `convert_quantity`
  and three in `supplier_statement_service`. Decimal's default is
  ROUND_HALF_EVEN, which on money is banker's rounding: 0.125 becomes 0.12 where
  South African commercial practice, and every other money path in this
  codebase, gives 0.13. A cent per affected line, systematically in one
  direction.
* **`material_position` did its money arithmetic in `float` — fixed.**
  `invoiced_value` now accumulates as `Decimal` and quantizes with
  ROUND_HALF_UP, and the pro-rata `financial_variance` that divides it is
  Decimal throughout rather than mixing in a float quantity. Reporting only,
  but this is the screen a quantity surveyor reconciles against a supplier's
  statement, and a figure that disagrees by a cent costs more time than it
  saves.
* **`convert_quantity` truncating to zero — fixed.** A conversion that is real
  but does not survive three decimal places (1 g in tonnes is 0.000001)
  returned 0.000, which on a delivery line reads as "nothing arrived". It now
  returns `None` with a basis saying the figure cannot be expressed at that
  scale — a different claim, and the true one. No material in this system is
  affected; a figure that means the wrong thing still should not be returned.
* **A STANDARD line with inclusive + VAT but no exclusive — fixed.** The
  exclusive total is now derived as `incl − vat`. Without it
  `subtotal_excl_vat` understated the invoice by the whole of that line while
  `total_incl_vat` was right, so the two headline figures disagreed by an
  amount no VAT rate explains. It is subtraction, not an estimate: both inputs
  came off the document.

**Verified.** 117 tests across `test_invoice_items.py` and
`test_invoice_delivery_links.py` pass against the changes. Finding 16's fix
surfaced a latent coupling on the way — the pro-rata variance divided the
value by a float quantity, which raises once the value is a Decimal — and that
is now Decimal on both sides.

---

## Categories the review found clean

Reported here because a clean category is a result:

* **`Decimal(float)` construction and bare `sum().quantize()`** — none. Every
  `_dec` helper routes through `Decimal(str(value))`, every accumulator is
  seeded with `Decimal("0")`, and quantize exponents match the column scales
  throughout (money `0.01` → `NUMERIC(14,2)`, quantity `0.001` →
  `NUMERIC(14,3)`, rate `0.0001` → `NUMERIC(14,4)`).
* **Invoice header authority** — clean. The only writers of
  `invoices.total_amount` are `create_invoice`, `create_credit_note` and a
  direct human edit through `InvoiceUpdate`. Nothing recomputes the header from
  the lines.
* **`Decimal`/`UUID` reaching JSON audit columns** — clean in these files, though
  `audit_service.write_event` does no sanitising of its own, so the guarantee
  rests on every caller coercing first. They all do.

## Method and limits

Static review of seven service and model files plus their callers, with three
claims executed rather than reasoned: an AST sweep of all `_release` call sites,
a SQLAlchemy 2.0.36 probe of `commit()` inside `begin_nested()`, and two direct
`compute_line` invocations.

**Findings 1 to 10 were not reproduced end-to-end through the HTTP API against
a live database.** They are covered by service-level tests, which is not the
same as a browser-verified workflow and is not described as one. Findings 11
and 12 were found the other way round — in a real browser against a live
backend, and they are the two the static review could never have produced,
because neither is visible in the service layer.

### The type check verifies nothing

`npm run typecheck` runs `tsc --noEmit` against the root `tsconfig.json`, which
contains `"files": []` and two project references. Without `--build`, that
checks no files and exits 0. Every "tsc clean" claim in this repository's
history, including the ones made during this work, was therefore vacuous.

Run against the real project — `npx tsc -p tsconfig.app.json --noEmit` — the
application reports **118 pre-existing type errors** across 30-odd files, two
of which were finding 12. They are left alone here: fixing 118 errors in files
unrelated to procurement is not this change's job, and turning the script green
again would need that done first.

The recommendation is to change the script to `tsc -b --noEmit` or to point it
at `tsconfig.app.json`, accept the red, and work the list down. Until then the
check should not be cited as evidence.
