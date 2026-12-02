# Historical import: what the pipeline does with 20 real documents

**2026-12-02.** Twenty documents the client supplied, put through the
application's own ingestion path against an isolated staging database. This file
carries no client values; the per-document version, which quotes them, is kept
outside this repository.

## How this run differed from the last one, and why that mattered

The earlier measurement called `analyse_document` with the file bytes already in
hand. That is the extraction engine, but it is not the ingestion path: it skips
storage, the database, supplier and project matching, duplicate detection and
the status machine. So the parts a client cares most about were the parts not
being measured.

This run creates a throwaway database, migrates it to head, seeds records
standing in for the real projects, sites, suppliers and materials, and then calls
`upload_document` followed by `process_document` — the two functions the upload
route and the background worker call.

**The first attempt failed on all twenty documents.** Every one reported
`create_signed_url only supports private 'supabase://' stored paths`. Local
storage returns a *web* path, `/uploads/<relative>`, while the bytes go to
`UPLOAD_DIR/<relative>`; the pipeline treated that web path as a filesystem path,
and because it starts with a slash `os.path.isabs` called it absolute, so the
`UPLOAD_DIR` join was never tried. The file was not found, processing fell
through to fetching a signed URL, and signed URLs exist only for Supabase paths.

Production configures Supabase and fails closed without it, so the live site was
never affected. Every deployment *without* Supabase was — which is every
developer machine and every CI run. It stayed hidden precisely because the
measurements that mattered bypassed storage. Fixed, with eight tests, by giving
the storage module one `local_path_for()` that the read path and the delete path
both use, including the traversal check the delete path already had.

## What the run produced

21 documents: the 20 files plus one deliberate re-upload of the first.

| | |
|---|---|
| Classified | **18 of 20** |
| Unclassified | 2 — both handwritten, and both routed to manual capture |
| Duplicate detected on re-upload | yes, by content hash, not filename |
| Line items extracted | **34** |
| Posted to any ledger | **none** |

Field coverage, counted over all 21:

| Field | Extracted | Withheld |
|---|---|---|
| Document reference | 15 | 6 |
| Document date | 18 | 3 |
| Supplier name | 18 | 3 |
| Subtotal | 16 | 5 |
| VAT amount | 6 | 15 |
| Document total | 14 | 7 |
| Zero-rated amount | 2 | 19 |
| Project name | 14 | 7 |
| Site name | 7 | 14 |

Matching against the seeded records: **supplier matched on 13 of 20**. Project
matched on all 20, but that is **configuration, not extraction** — the batch was
created against one project and every document in it inherits that project. The
distinction matters and is kept throughout the per-document report.

## Line items: the number that changed most

8 before, **34 now**, and the increase came from a defect rather than from
relaxing anything. The description was taken as the text before the first figure
on the row; on every layout that leads with a stock code that text is empty, so
the row was discarded *before* its arithmetic was tried — neither recorded nor
warned about. Four priced rows on one quotation, ten on another, twelve on a
third.

Every one of the 34 is still kept only because quantity × unit price equals the
printed line total. That rule is untouched, and a test pins it, so the increase
cannot contain an invented figure. A further 15 rows were seen and reported as
warnings rather than silently dropped.

**The denominator, honestly.** An earlier report gave "8 line items" with no
denominator, which made it sound like a ceiling. Counting the item rows in the
manual transcription of the same 20 documents gives **at least 24**, and that
count is a floor — the extraction of it was imperfect. So 34 rows is more than
the floor, because some tables yield more rows than the transcription recorded,
and a precise percentage would be a fabricated precision. What can be said is
that line-item capture went from a small fraction of the batch to most of it.

## Statuses, which are the safety property

| Status | Count | What it means |
|---|---|---|
| `AWAITING_AUTHORISATION` | 18 | A legacy document needs a person to authorise it before anything is created |
| `AWAITING_REVIEW` | 2 | The two supplier tax invoices — the only two documents in the batch that would create a liability |
| `DUPLICATE` | 1 | The re-upload, detected and not queued |

That split is the correct one. Of twenty documents, only two are supplier tax
invoices; the rest are purchase orders, quotations, pro formas and one delivery
note, none of which creates a payable. The pipeline reached that conclusion from
the documents.

## VAT coverage is low on purpose

6 of 21. Most of these documents are purchase orders and quotations that print a
VAT *percentage* and a total without a VAT amount, and the parser does not
compute one: a VAT figure derived from a subtotal is not a figure the document
states, and recording it as though it were would be inventing a tax amount. The
warning says so on each affected document.

## Is the batch ready for approval?

**It is ready to be reviewed, not ready to be posted**, and that is the right
place for it to be.

What an approver would be looking at:

- Two supplier invoices with a reference, a date, a supplier matched to a record,
  a corroborated line item and a total.
- Eighteen non-liability documents, each classified, most with a reference and a
  supplier.
- Fourteen documents whose total was read and corroborated; seven where it was
  withheld and the document needs a figure typed in.
- Two handwritten documents that need capturing by hand, with the reason
  attached rather than a guess.
- Zero documents where the application returned a figure that disagrees with the
  document.

What is *not* ready: site routing. Seven documents yield a site name and **none**
of them resolved to a seeded site record, so site allocation is manual for the
whole batch. That is a gap, not a safety problem — nothing was allocated to the
wrong site — but it is the next thing worth fixing.

`AI_IMPORT_AUTO_POST_ENABLED` stayed `false` for the entire run, and no record
was posted to any ledger, in staging or anywhere else.

## Reproducing it

The runner, the staging seed and the per-document output all live outside this
repository, because the seed names the client's real projects and suppliers (a
matcher given names that do not appear on the documents measures nothing) and the
output quotes their figures. What is in the repository is the fix, its tests, and
this summary.
