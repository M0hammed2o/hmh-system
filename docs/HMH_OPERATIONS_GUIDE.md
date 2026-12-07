# HMH Construction OS — supplier invoices and delivery notes

How to get a supplier's paperwork into the system and reconciled, using the
screens as they are today.

For office staff. Every screen name, tab name and status in here is the one you
will actually see.

---

## The two screens you will live in

| Screen | Where | What it is for |
|---|---|---|
| **Bypass Orders** | Procurement → Bypass Orders | Uploading documents and reviewing what was read off them |
| **External Procurement** | Procurement → External Procurement | Matching invoices to delivery notes and seeing what is outstanding |

"Bypass Orders" is the upload-and-review side. "External Procurement" is the
reconciliation side. Documents go in on the first and get reconciled on the
second.

---

## 0. The normal procurement run, for comparison

Most buying still goes through the ordinary route, and it helps to know where
the external-document work sits relative to it. **Procurement → Procurement**,
open a request, and it shows seven steps:

| Step | What completes it |
|---|---|
| 1. Material Request | Someone raises and submits it |
| 2. Office Approval | An office role approves it |
| 3. Email to Supplier | The enquiry is sent — **or skipped**, see below |
| 4. Supplier Quotation | A quote is recorded **and approved** |
| 5. Purchase Order | A PO is raised from the approved quote |
| 6. Invoice Received | The supplier's invoice is captured — uploaded, keyed in, **or skipped**, see below |
| 7. Delivery Confirmed | The delivery is received |

The request shows the first step that is not finished, so if it says 3, step 3
is what to deal with.

**Everything from section 1 onwards is the other route** — paperwork that never
went through steps 1 to 5 at all.

---

## 0a. Step 3: Skip Email

Step 3 completes when the supplier has actually been contacted. Three things
count: the system sent the email, you marked it as sent yourself, or you
**skipped** it.

**Skip Email** is on step 3 beside Resend Email. Use it when:

- you phoned or WhatsApped the supplier instead;
- you sent the enquiry from your own mail client;
- the supplier has no email address on file (the button appears there too —
  previously the only ways on were to invent an address or change supplier);
- the supplier does not need asking, because you already have their price.

It asks for an optional reason. **Give one** — in six months it is the only
thing that explains why no email exists. Cancel on that box aborts and changes
nothing.

What it does and does not do:

- It records the step as **skipped**, never as sent. The history stays honest.
- **It sends no email.** That is the point of it.
- The request moves on to step 4, so you can record the quote.
- You can still send the email afterwards if you change your mind, and that
  takes precedence over the skip.
- Pressing it twice leaves one record, not two.
- It is an office action. Site roles cannot skip, and a request outside your
  company is refused.

If it is already recorded as sent, the button is not offered — there is nothing
to skip.

---

## 0b. Step 6: the supplier's invoice

Step 6 is where the supplier's invoice gets recorded against the purchase
order. Until recently this step showed the invoice once one existed and showed
**nothing at all** before that — so a request that got this far had no way
forward from the screen telling it to go forward. It now offers three buttons
per purchase order:

| Button | Use it when | What it does |
|---|---|---|
| **Upload invoice** | You have the invoice as a photo or a PDF | Attaches the document and records the figures you key in |
| **Enter manually** | You have the invoice in front of you but no file to attach | Records the figures only |
| **Skip** | This purchase will not produce an invoice to capture here | Records that the order is not waiting. **Posts nothing** |

Three buttons, not one, because the three are genuinely different situations
and the system should not have to guess which you are in.

### Upload invoice, and Enter manually

Both ask for the same four things: invoice number, invoice date, invoice total
(VAT inclusive), and an optional note. **Upload invoice** also requires the
file — a photo or a PDF, up to 5 MB.

The total is pre-filled from the purchase order. That is a starting figure to
check, **not a figure read off your document**. Nothing is extracted from the
file you upload; you key in what the paper says. If the invoice disagrees with
the order, that difference is worth querying with the supplier rather than
editing away quietly.

Capturing an invoice here does **not** post it, mark it paid, or put money on a
supplier's account. It records the invoice against the order. Payment stays a
separate, deliberate action under Finance → Payments, exactly as in section 9.

Once captured, the document strip under the invoice shows what is attached. If
an upload fails after the invoice itself is saved, the screen says so plainly
and you attach the file from that strip — the invoice is not lost and must not
be captured a second time.

### Skip

For purchases that never produce an invoice the office will capture here:

- an account purchase reconciled off the supplier's monthly statement;
- a cash collection, where the till slip is the only paper;
- a delivery invoiced on the delivery note itself.

It asks for an optional reason. **Give one** — in six months it is the only
thing that explains why this order has no invoice.

What it does and does not do:

- It records that this order is **not waiting**, and the request moves on to
  step 7 so the delivery can be confirmed. Before this existed, such a request
  sat on step 6 for ever.
- It **posts nothing**, marks nothing paid, and creates no supplier liability.
- You can still capture an invoice afterwards, and it **takes precedence** —
  the step then shows the invoice, not the skip.
- Pressing it twice keeps the first decision, with its original reason.
- If an invoice is already captured, Skip is not offered. There is nothing to
  skip.

### One order at a time

All three buttons act on **one purchase order**. A request sent to two
suppliers has two purchase orders, each with its own row and its own three
buttons, because each supplier invoices separately. Skipping the merchant who
bills monthly does not settle the one whose invoice is still in the post — and
step 6 stays open until every order on the request has either an invoice or a
skip.

---

## 1. Uploading a supplier invoice

**Procurement → Bypass Orders → Import Documents.**

Drop the file in. You can upload material requests, purchase orders, delivery
notes and supplier invoices together — the system works out which is which.

What happens to it:

- It is stored and **fingerprinted**, so uploading the same document twice is
  recognised. The second copy is marked **Duplicates** rather than creating a
  second invoice.
- The figures are read off it.
- It lands in a queue as **Needs review**.

**Nothing is posted by uploading.** A document on this screen has not touched
stock, a supplier balance or the ledger. That only happens when a person
approves it. This is deliberate and it is not going to change quietly.

### A limit worth knowing now

Extraction is **not yet reliable enough to leave alone**. On the twenty
historical documents we measured, it read **34 of 55 material lines**. It is a
head start, not a substitute for reading the document. Check every figure
against the paper before approving anything.

---

## 2. An invoice with no purchase order

This is the case the system was built for: a supplier invoices you for something
that never went through a purchase order.

Upload it exactly as above. You do **not** need to create a purchase order
first, and you should not invent one. The system creates a genuine internal
invoice record against the project, and the original document stays attached to
it, so the paperwork and the record never come apart.

When the delivery note for that same material is scanned later — even weeks
later — the system looks for the invoice it belongs to and proposes the match.
You do not have to remember the connection.

---

## 3. Scanning a delivery note

Same place: **Bypass Orders → Import Documents**.

It works in **either order**. Invoice first then delivery note, or delivery note
first then invoice — both are handled, and we have tested both ways on the full
set of twenty documents.

A photograph of a delivery note is fine. A clear, flat, well-lit photo reads
much better than a crooked or shadowed one, and the difference is large enough
to be worth the extra few seconds.

---

## 4. Matching happens on its own

**Procurement → External Procurement → Suggested matches.**

Each suggestion is a proposed pair: one invoice, one delivery note, with the
reasoning shown. Two buttons:

- **Confirm** — yes, these are the same materials.
- **Reject** — no. The pair will not be suggested again.

Some pairs are confirmed automatically, but only when the document itself names
the other document and nothing contradicts it. Everything else waits for you.

### What will never auto-confirm

Built in deliberately, so you can trust the ones that do:

- A delivery note **already confirmed against another invoice**. One delivery
  can legitimately be billed by two invoices, so the second match is not
  refused — but it stays a proposal, because confirming it unseen would let the
  same delivered material be settled twice.
- **Two invoices naming the same delivery note.** A part-invoice and a re-issue
  cannot both be acted on, so both wait.
- Anything where the supplier, the company or the project disagree. Those pairs
  are never even considered.

---

## 5. Partial and complete deliveries

**External Procurement → Material position.**

This is the quantity view: what was **Delivered**, what was **Invoiced**, what is
**Unbilled**, what is **Reconciled**, what was **Returned**, and what is **Owed
to us**.

A partial delivery is normal and does not need forcing. Invoice 100 bags and
receive 60, and the position shows 60 reconciled and 40 still expected. When the
rest arrives and is scanned, it closes itself out.

**Owed to us** is the column to watch. It is what you have paid for or been
billed for and not received.

For money rather than quantities, use **Money position** on the same screen.

---

## 6. Ambiguous matches

When two candidates are equally plausible, the system **does not choose**. Both
stay in **Suggested matches** for a person to settle.

That is the intended behaviour and not a fault. A wrong automatic match is far
more expensive to unpick than a decision that waited an hour.

If you believe a match exists and nothing is being suggested, the pair is still
findable: **Unmatched invoices** and **Unmatched delivery notes** list everything
with no confirmed partner, and you can link a pair by hand from there — those
show as **Linked by hand**.

---

## 7. Checking and correcting the quantities that were read

**Bypass Orders → Batch Review**, or open a single document from **Documents**.

For each line the document gives, check against the paper: description, product
code, quantity, unit, unit price, line total, VAT. Correct anything wrong before
approving — corrections made here are what gets posted.

Two things the system does that are worth understanding:

- **It refuses to guess.** Where a figure cannot be corroborated, it is left
  blank rather than filled with something plausible. A blank means "read it off
  the document yourself", not "zero".
- **It checks its own arithmetic.** Line totals are tested against quantity ×
  price. But arithmetic agreeing does not prove the quantity was read correctly
  — both could be wrong together. Your eyes on the document are still the check
  that matters.

The statuses a document moves through: **Needs review** → **Needs
authorisation** → **Ready to post** → **Posted**. A document only affects stock,
supplier balances or the ledger at **Posted**, and only a person moves it there.

---

## 8. The historical documents

Twenty documents from before the system went live are held and validated, and
**none of them have been posted**. They are waiting on decisions nobody but HMH
can make.

Where they stand today, from the measured run:

| | |
|---|---|
| Classified automatically | **18 of 20** |
| Need capturing by hand (both handwritten) | 2 |
| Duplicate of another upload | 1 |
| Total read and corroborated | 14 |
| **Total withheld — a figure must be keyed in** | **7** |
| Material lines read | **34 of 55** |
| Posted to any ledger | **none** |

**Only 2 of the 20 can create a supplier liability at all** — the two supplier
tax invoices. The other eighteen are purchase orders, quotations and similar,
which need authorising but do not put money on a supplier's account.

**Site allocation is manual for the whole batch.** Seven documents name a site
and none of those names matched a site record, so every document needs its site
chosen by hand. Nothing was allocated to a wrong site — the system declined
rather than guessed — but do not expect it to be filled in for you.

The per-document list of what each one is waiting for is in the private report
outside this repository, because it names real projects and suppliers.

The order that works: create any missing suppliers, set each project's company,
then work through the documents. Approve them **one at a time**, checking each
against the paper, because these are real historical balances and a mistake here
becomes a wrong supplier statement.

---

## 9. Checking what a supplier is owed

**Procurement → Suppliers**, then click the supplier.

Their profile gathers what the system holds against them: purchase orders,
delivery notes, invoices and their statuses. That is the place to answer "what
have we had from them and what have we been billed for".

Two things to carry with you:

- **An invoice being captured does not mean it is paid.** Payment is recorded
  separately, under Finance → Payments. An invoice sitting in the system with
  no payment against it is outstanding, regardless of how it got there.
- **A credit note reduces what is owed.** It is a separate document kind, and
  outstanding figures exclude credit notes from what is payable rather than
  adding them as another bill.

For a figure across the whole project rather than one supplier, use the money
view below.

---

## 10. The project's financial position

**Procurement → External Procurement → Money position.**

This is the money counterpart to Material position, built from the BOQ
lifecycle: what has been committed, what has been invoiced, what has been paid,
and what remains outstanding.

**The one rule that matters here: the stages do not add up.** A rand that has
been committed, invoiced and paid appears in all three. They are stages of the
same money, not separate amounts, and adding them reports roughly three times
the real spend. The system marks which figures must be kept apart for exactly
this reason.

Header-only invoices — captured with a total but no line items — are reported
separately, because they cannot be attributed to BOQ items. A large
header-only figure is a sign that invoices are being captured without their
lines, which is worth fixing at the source.

---

## What to do when something looks wrong

| What you see | What it means | What to do |
|---|---|---|
| A figure is blank | It could not be read with confidence | Read it off the document and key it in |
| "Duplicates" | This file has been uploaded before | Nothing. The first copy is the live one |
| A match you disagree with | A proposal, not a decision | **Reject** it. It will not come back |
| No suggestion for a pair you expect | Not enough evidence to propose | Link it by hand from the Unmatched tabs |
| A screen will not load | Usually the backend being mid-release | Tell whoever is deploying; it is not your data |

---

## Three rules that do not bend

1. **Uploading a document never posts anything.** Only a person at **Ready to
   post** does that.
2. **An invoice is never marked paid because a document arrived.** Payment is a
   separate, deliberate action.
3. **The system will not invent a supplier's tax invoice**, a figure, or a
   match. Where it does not know, it says so and waits for you.
