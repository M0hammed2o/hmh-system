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
