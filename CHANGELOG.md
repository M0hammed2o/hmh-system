# CHANGELOG — HMH Construction OS

## [2026-12-02] — Company-scoped access, consolidated invoicing, BOQ lifecycle reporting, receipt safeguards, and a working PDF rasteriser

- **Office-level roles had no company boundary, because there was no company on a user.** `check_project_access` returned immediately for `OWNER`, `OFFICE_ADMIN`, `OFFICE_USER`, `PROCUREMENT_LEAD` and `READ_ONLY`, and its docstring called that "company-wide access". It was not company-wide: `users` carried no company reference of any kind, so there was no company for it to be wide across, and every one of the sixty-odd endpoints that calls that helper inherited system-wide reach. **Migration 0086** adds `users.company_scope` and `user_company_access`, and the check now applies a company boundary to every role — including `OWNER` — before the project check. `accessible_company_ids` and `accessible_project_ids` give list endpoints a query-level filter, because an endpoint that fetches everything and then drops rows still returns the true `total` and so discloses how many records exist elsewhere.
- **The migration defaults everyone to `ALL_COMPANIES`, deliberately.** Defaulting to the restrictive value with an empty grant table would have locked every existing account out of every project the moment it ran, which is an outage, not a security improvement. The back-fill then narrows each account whose companies follow from evidence already in the database — at least one project assignment, and no assigned project whose company is unrecorded — and grants exactly those companies, so a user working across two subsidiaries keeps both. Everyone it could not establish is left alone and listed by `GET /api/v1/company-access/review` with the reason. Nothing is guessed: inventing a company for an account is precisely what makes an access-control migration dangerous.
- **An invoice could reference exactly one purchase order.** `invoices.purchase_order_id` is a single column, and suppliers do not work that way — a merchant delivering to one site all month issues one month-end invoice covering every order placed in it, and a large order is invoiced in instalments as material is released. Neither was expressible, so consolidated invoices attached to the first order and the rest stayed open as committed-but-never-invoiced forever. **Migration 0087** adds `invoice_purchase_order_links` and `invoice_po_allocations`, mirroring the pair that 0083/0084 established for deliveries, because it is the same problem one relationship over. The old column is kept and keeps working: it now holds the first confirmed order rather than being cleared when a second arrives, since clearing it would be the tidier model and would break every existing reader for exactly the invoices this feature exists to support.
- **Committed quantity cannot be claimed twice, and the lock is now proved rather than argued.** A purchase-order line commits a finite quantity; allocating more of it than was ordered is refused, counting every other confirmed link and summing the request's own rows first — two rows of 30 against a commitment of 50 each pass a per-row check, because that compares against what is *already* committed. The row lock that makes this hold under concurrency was previously reasoned about and never demonstrated. `tests/test_concurrency_allocation.py` now drives two real PostgreSQL connections in two threads through a `threading.Barrier`, and the test was confirmed to catch the bug by temporarily disabling the lock: without it **both** allocations commit and the line ends up 60 allocated against a commitment of 50.
- **Over-invoicing by value warns; over-allocating quantity refuses.** Deliberately not symmetric. A supplier legitimately invoices slightly above a purchase order — a price escalation, a part-load surcharge — and refusing would block a real invoice; quantity over-allocation is almost always a double-claim. The value tolerance is five rand, which absorbs the rounding endemic in this paperwork: one supplier's invoice and the matching order in the client's own batch differ by exactly five cents purely from the direction each document rounds in.
- **BOQ reporting could not distinguish a commitment from an invoice from a payment.** A rand of spend passes through up to six states and exists in records for several of them at once; a purchase order for R10 000 that has been invoiced and paid appears as a commitment, an invoice and a payment, and any report summing "all procurement activity" reports R30 000 of expenditure on R10 000 of cement. `boq_financial_service` returns each stage as its own labelled figure, emits **no** total-expenditure key for anyone to grab, and carries `do_not_sum` naming the keys that must be kept apart. The panel lays the stages out as a sequence with arrows rather than a row of tiles, because a row of tiles invites exactly the addition the module exists to prevent.
- **Invoice lines are authoritative for allocated BOQ cost; deliveries stay authoritative for quantity.** These two genuinely disagree in practice and the disagreement is a finding, not an error to be averaged away. Valuing deliveries from invoice prices would silently convert a billing dispute into a stock error. Historical invoices without lines keep their full value and are reported as `header_only_invoices` with a count and a total — a BOQ allocation is never invented for a 2024 invoice, which would move real money onto a line nobody chose.
- **A receipt now has to prove a payment happened.** Being classified a receipt is a guess about the layout, not an observation that money moved. `receipt_evidence_service` requires the marks of a completed counter transaction — a tender, a change amount, a payment method, a till or terminal reference — and refuses a pro-forma that merely asks for payment, or a bare PAID stamp. Both are real: the client's batch contains three PAID stamps and not one receipt, and one of those stamps is on HMH's own purchase order, which is self-certification and evidences nothing.
- **A receipt for an already-invoiced purchase settles it instead of duplicating it.** A counter sale is frequently also invoiced at month end. Where the receipt matches an invoice on file the payment is recorded against it and no second liability is created; a receipt covering part of the balance records a partial payment, and one exceeding it is refused with both figures rather than quietly driving the supplier's balance negative. The purchase and its payment are now written inside a savepoint: the previous behaviour let the payment fail and left the invoice standing, which for a receipt means an unpaid payable for money that has already gone — and the next person to see it pays it again.
- **Scanned PDFs could not be turned into pixels at all, in any environment.** `document_ai_service` has imported `fitz` in its OCR fallback since long before this work, but **PyMuPDF was never declared in `requirements.txt`** — so that import failed silently everywhere and the path it guards had never run once. Every document in the client's historical batch is a photograph with no text layer, so `pypdf` returns an empty string for all twenty and all three extraction strategies started from nothing. `PyMuPDF` and `Pillow` are now dependencies and all rasterisation goes through `pdf_render_service`, verified on all twenty: every one renders to a 1109×1568 page image, 1 000 KB of PDF becoming 7 038 KB of page images. Oversized documents and formats the provider cannot read directly are now rendered and downscaled instead of refused outright.
- **OCR reported itself as available on a machine where every call would fail.** `import pytesseract` succeeding proves only that the Python binding is installed; it is a thin wrapper around a subprocess, and the binding being present while the executable is not is the normal state of a fresh machine — and the actual state of this one. `tesseract_available()` now runs `get_tesseract_version()`. Page rotation is detected from content rather than from the PDF's `/Rotate` attribute, which reads 0 on both of the visibly sideways scans in the batch; where no orientation engine is present the renderer records "not assessed" rather than guessing, because a page turned the wrong way by a heuristic reads as confident nonsense while an untouched sideways page is visibly sideways.
- **"MT" was being read as metric tonnes.** South African builders' merchants print MT for *metres* on timber — the client's own quotations carry 340.8 MT of roof batten and 19.2 MT of webs — while bulk and aggregate documents use it for tonnes. The unit table mapped it to tonnes, turning a 340.8 metre order into 340 800 kg: a thousandfold error on a structural material, arrived at silently and with a number plausible enough to be believed. It is now left uncanonicalised, so it never converts, while two MT quantities still compare to each other. Found by testing the real documents against the existing code.
- **Twenty regression tests derived from the client's real scans**, sanitised of every supplier name, account number, banking detail and document number. They encode the shapes that actually break extractors: line values VAT-inclusive under a "TOTAL EXCLUDING VAT" heading on one merchant and VAT-exclusive on a near-identical layout from another; a zero-rated fuel levy sitting outside the VAT-exclusive total; a blank tax cell that must not acquire the default 15%; four quantities on one weighbridge line of which only the volume is billable; retail and net price columns side by side; a printed line total that is not the product of the two figures printed beside it; and two genuine documents identical in every amount, which is why deduplicating on totals would have destroyed R17 444.89 of real liability.
- **A statement line's document number was being read into its amount.** The parser split the reference from the figure with a lazy regex whose amount class allowed internal spaces — which it must, because statements print `5 750.00`. So `Tax Invoice 85956<tab>5 750.00` parsed as reference `Tax Invoice` and amount `85956 5 750.00`, which strips to **859 565 750.00**: a R5 750 line read as R859 million, a statement total of R1.86 billion against a R13 168 balance, and a reference missing its document number, so an invoice the system *does* hold was reported as not recorded. Nothing posts from a statement, so no liability was created — what it destroyed was the finding the screen exists to produce. The amount is now built from the last whitespace-separated token and extended leftward only while the join is a real thousands group, so a five-digit document number stays in the reference. Found in the browser, which is the argument for running the browser suite.
- **The external procurement screen had never rendered.** `projectsApi.list()` returns a page object; the screen passed it straight into `setProjects` and then called `projects.map(...)`, which throws on first render — a blank page, not a broken control. Every other page in the application reads `.items`. The type checker had it as an error all along and nobody saw it, because `npm run typecheck` runs `tsc --noEmit` against a root `tsconfig.json` carrying `"files": []` and two project references: without `--build` it checks no files and exits 0. Against the real project the application reports 118 pre-existing type errors. The two in this feature are fixed; the script's vacuousness is documented in `docs/FINANCIAL_INTEGRITY_AUDIT.md` with a recommendation, and left for a change that can take on the other 116.
- **The browser suite for this feature had never passed either.** Its locators matched visible button text where the DOM carries an `aria-label`, and that attribute wins the accessible name — so `/^External invoice$/` matched nothing and all eleven cases failed at the same line. Corrected, and extended with `money-position.spec.mjs`, whose load-bearing assertion is a negative one: **no total expenditure figure appears anywhere on the screen**, so a later convenience total fails the suite rather than reaching the client as a number two to three times the real spend.

## [2026-12-01b] — External procurement: invoice line items, line-to-line reconciliation, credit notes, receipts, supplier statements

- **Supplier invoices had no lines.** `Invoice` was a header and a total, so the system could say how much was owed and never what it was owed for. Everything downstream worked around it: migration 0083 had to anchor its allocations on `delivery_items` and said so in its own docstring, `ProcurementReconciliation` could only compare document totals, and the proof pack accounting reads before approving a payment showed a single figure where the itemised detail belonged. **`invoice_items`** (migration 0084) closes that: supplier product code, catalogue reference, verbatim and normalised descriptions, quantity, unit, four-decimal unit price, discount by amount or percentage, per-line VAT treatment and rate, line totals excluding and including VAT, project / site / BOQ allocation, source document, per-line extraction confidence, and whether a person or a model produced the line.
- **The header stays authoritative, and nothing recomputes it.** Every existing consumer of what a supplier is owed sums `invoices.total_amount` — `dashboard_service`, `suppliers.py`, `po_service`, `procurement_analytics_service`, `reconciliation_service` — so if capturing line detail could move that figure, adding lines to a 2024 invoice would silently shift project spend and supplier balances years after the fact. `reconcile_against_header` reports the difference between the lines and the header and resolves it in neither direction: which of the two numbers is wrong is a question about the paper document. A supplier's own arithmetic is occasionally wrong, and a system that balances a tax invoice by editing it has falsified a financial record.
- **Arithmetic is Decimal throughout, and a printed figure is never overwritten.** `0.1 + 0.2` is not `0.3` in binary floating point and an invoice is a financial record. A figure the supplier printed is stored exactly as printed even when our own arithmetic disagrees, and the disagreement is recorded as a warning on the line. Unit price is `NUMERIC(14,4)` because suppliers quote fractions of a cent per unit on small components, and rounding the rate before multiplying it by a five-figure quantity moves the line total by rands — 100 000 at R0.0525 comes to R5 250.00, which a two-decimal rate gets wrong. Derivation runs both ways: quantity × rate when the total is missing, and the net worked back out of a VAT-inclusive-only line, which is the shape of an older scan.
- **A zero-rated line cannot carry VAT, in the database and not only in the code.** A rate printed beside a zero-rated line is a transcription error, and storing it is how a zero-rated line adds 15% to a VAT return. `ck_invoice_item_zero_rated_has_no_vat` refuses it even from a code path that bypasses the service. Totals are reported broken down by VAT treatment, because a single VAT figure cannot show that the zero-rated portion was treated as zero-rated — which is what a VAT return turns on. Transport, fuel levies, discounts and rounding are typed as what they are and are excluded from material reconciliation: nobody delivers a fuel levy, and matching one against delivered stock counts a charge as goods received.
- **A historical invoice keeps its own VAT rate.** Lines captured onto a 14%-era invoice are rated at 14% from `invoices.vat_rate_used`, not at today's 15%, because defaulting would restate a historical financial record by an amount nobody authorised.
- **True line-to-line reconciliation** — `invoice_delivery_allocations.invoice_item_id`, nullable, so every row migration 0083 wrote stays valid and keeps meaning what it meant. 0083's unique key was `(link_id, delivery_item_id)`, which permitted one allocation per delivered line and would have refused the second half of a split; 0084 widens it to include the invoice line, `NULLS NOT DISTINCT` so the header-level guarantee survives for rows that have no invoice line. One invoice line across several deliveries, several invoice lines against one delivered line, several deliveries per invoice and several invoices per delivery all work, and partial delivery, partial invoicing and consolidated invoices are the same mechanism rather than special cases.
- **Over-allocation is now refused on both sides.** 0083 checked the delivery side only. Without the invoice side a line billed for 50 bags could be satisfied by three separate deliveries of 50 and the system would report 150 reconciled against a bill for 50. A third check totals the request itself: two rows of 30 against a delivered line of 50 each pass the per-row check, because that compares against what is already committed, and only the request total catches the split. Concurrent requests are serialised by locking the link row and then the delivered lines in id order — a fixed order, so two requests cannot hold half of each other's locks — and the dialect is checked rather than assumed, because a lock that is only an optimisation must not be able to fail an allocation.
- **Units convert where the conversion is definitional, and refuse where it is not.** Tonnes to kilograms, metres to millimetres, litres to millilitres. A bag does **not** convert to kilograms: a bag of cement is 50 kg and a bag of lime is 25 kg, so converting would silently restate a delivered quantity. An incomparable pair returns no figure and says which two units it could not reconcile, because a converted number nobody can justify is worse than none — it will be believed. Where one side states no unit the comparison still runs and is labelled an assumption.
- **Line pairs are suggested, not imposed.** Greedy on description similarity, strongest first, each line used once — not an optimal assignment, because an optimal solver pairs two mediocre matches to improve a total score, which reads as arbitrary to the person checking it, and this list exists to be checked. A shared supplier product code outranks any description comparison. Quantity and price differences are *reported* rather than used to deny a pairing: a partial delivery is exactly the case where the quantities differ and the lines still belong together, and a price discrepancy is a finding, not grounds for refusing the match. Every suggested quantity arrives capped at what was delivered and what other invoices have not already claimed, so a reviewer who accepts the list as-is cannot create an over-allocation.
- **Per material: invoiced, delivered, reconciled, returned, outstanding on each side, and what the gap is worth.** Built from line items on both sides, not from document totals, because "how much cement is still owed to us" cannot be answered from totals. Material measured in two units appears as two rows with the units stated: summing tonnes with bags produces a number that means nothing. Grouping is by catalogue item where both sides name one — the only identity the business has actually asserted — and by normalised description otherwise, which the row says so nobody mistakes it for a catalogue figure.
- **Credit notes have somewhere to live** — `invoices.document_kind` (migration 0084), `'TAX_INVOICE'` by default so every existing row and every existing query keeps its present answer. A credit note is an invoice of kind `CREDIT_NOTE` with a negative total. That is a deliberate architectural choice and the reason is arithmetic: every consumer of what a supplier is owed already sums `total_amount`, so one negative row nets through all of them at once, where a separate `credit_notes` table would have had to be subtracted in each of those places by hand and whichever one was missed would overstate what is owed indefinitely. The caller supplies a positive figure and `ck_invoice_kind_sign` enforces the sign in the database, because the service is not the only thing that can write the row. A credit note is never matched to a delivery note — it reverses a purchase rather than billing for one, and matching it would show the same material as paid for twice.
- **Matching now runs as part of ingestion, in both directions.** Posting an imported invoice captures its extracted lines and then searches for the delivery notes it covers; posting an imported delivery receipt searches for the invoice that bills it. Neither can fail the posting it follows — the liability and the stock movement are the point of those postings and they stand with or without a match — and each records in the audit event how many links it proposed and how many it confirmed. Only an unambiguous explicit cross-reference is confirmed automatically. `rematch_project` re-runs the matcher over everything still unmatched and is idempotent: a pair somebody has confirmed or rejected is never raised again, and the unique index is the backstop if that is ever wrong.
- **Receipts** (migration 0085) are the one document that evidences a purchase *and* its settlement in the same moment. Posted as a supplier invoice a till slip creates an unpaid liability for money that has already left the account, and the business pays it a second time — so `RECEIPT` is its own type with its own posting path, which records the purchase and the payment together. The payment is a real payment record captured from the till slip, which is a different thing from a PAID stamp on a supplier invoice: that stamp remains evidence only. A receipt with no number of its own gets a reference derived from the document checksum, so a second upload of the same slip collides with the first and is refused as a duplicate instead of creating a second purchase. Posting always stops for review first.
- **Supplier statements** (migration 0085) are never posted, and `_UNSUPPORTED` says why in as many words. Every line on a statement normally restates an invoice already on file, so posting one would create a second liability for each — the largest double-count a single document in this pipeline could produce. They are reconciled instead, and the reconciliation reports four things per line: recorded here, amount differs, not recorded here, or already settled on our side and still showing on theirs. References are compared the way a person does, so `INV 85956`, `inv-85956` and `85956` are one document. A pending payment does not count as settled — that is a request, not a settlement, and treating it as one repeats the PAID-stamp mistake. The other direction is reported too: invoices we hold that the statement does not mention, which is how a duplicate capture on our side surfaces.
- **Classification puts both new types ahead of the invoice markers they carry.** A statement prints invoice numbers, dates and totals, so almost every invoice marker appears on one; `statement of account` and the ageing buckets settle it first. `cash sale`, `till slip` and `change due` do the same for a receipt. The existing position-and-ambiguity rules still apply, so a document that names two types on one line stays `UNKNOWN` and stops for a person rather than guessing.
- **Standalone external invoice capture**: `POST /projects/{id}/procurement/external-invoices`, one request, no purchase order, quotation, material request or requisition needed and none created. A supplier name resolves against the suppliers on file and refuses rather than minting a duplicate — a typed string is how a second "Buildit" appears beside "Build It", after which the balance is split across two accounts and neither is right. The response carries the invoice, the line-versus-header variance and whatever delivery notes the matcher found, so the straightforward external purchase is one screen.
- Frontend: `/reconciliation/external` gains external invoice capture, credit note capture, statement reconciliation, a line-match dialog and a material position table, with shortcuts to it from Invoice Reconciliation (which is built around a purchase order an external invoice does not have) and from Deliveries. Request bodies are built field by field rather than spread: a spread posts `""` into a numeric field and 422s, or posts an unknown key the schema discards in silence so the figure vanishes with no error anywhere.
- **Deliberate architectural decisions, with reasons.** `ProcurementReconciliation` was reviewed and **left alone**: it is one nullable foreign key per document type, which is the right record for the inside-the-system flow it was built for, and widening it to many-of-each would mean a second set of join tables beside `invoice_delivery_links` — the redundant competing reconciliation system that must be avoided. The division is now explicit: purchase-order-anchored reconciliation stays there, and reconciliation with no purchase order lives in the links. Invoice lines carry a BOQ allocation and nothing reads it yet: BOQ expenditure still derives from deliveries and purchase orders, and making invoice lines feed it as well would double-count against the delivery-driven figures. Which side is authoritative for BOQ actuals is a decision worth taking deliberately rather than inheriting from this change.
- Two bugs found and fixed during this work: `sum()` over an empty sequence returns the integer `0` and `0.quantize()` raises, so reconciling a statement for a supplier with no invoices captured yet — the exact case the feature exists to catch — crashed the endpoint; and the per-line project split compared two nullable `company_id` values, where two `NULL`s compare equal and every project with no company recorded would have been allocatable from every other, so an unknown isolation boundary is now refused rather than assumed.
- Tests: **88 added in `test_invoice_items.py`, all passing**, covering the arithmetic, the header variance, mixed VAT, backward compatibility with header-only invoices and 0083-era allocations, over-allocation on both sides and within one request, unit conversion and its refusals, line suggestion, credit notes, receipts, statement reconciliation, the database-level refusals, and project-access enforcement on every new route. Regression: **188 passed, 0 failed** across `test_invoice_delivery_links`, `test_procurement_reconciliation`, `test_invoice_proof_pack`, `test_invoice_auto_create_fixes`, `test_invoice_parsing_and_delivery`, `test_partial_delivery`, `test_unified_delivery`, `test_delivery_boq_update`, `test_delivery_documents`, `test_delivery_note_cleanup`, `test_provisional_charge_reconciliation` and `test_import_receiving_pipeline`. Migrations verified on PostgreSQL 18: empty→head, no-op re-run, down to 0083 and back, and a rehearsal on a database seeded at 0083 with representative historical rows where all three affected tables were byte-identical by checksum afterwards. `tsc --noEmit` clean and a production `vite build` clean in 34.90s.
- **Not done, and not hidden.** An invoice still carries at most one purchase order (`invoices.purchase_order_id` is a single column), so several purchase orders against one invoice is still not expressible. The concurrent-allocation row lock is reasoned, not proven by a concurrency test — the per-row and per-request checks are tested, the interleaving is not. The Playwright suite `external-procurement.spec.mjs` and its seed script are written and runnable but **were not run**: it needs a local demo stack this machine did not have the memory to raise alongside the test database, so nothing here is browser-verified. And none of the 20 scanned HMH documents has been read: all three extraction strategies are unavailable on this machine for independent reasons, measured and written up in `docs/EXTERNAL_PROCUREMENT_EXTRACTION_BLOCKER.md`, so no extraction result for them exists and none is claimed.

## [2026-12-01] — External procurement: matching supplier invoices to delivery notes

- **Nothing in the system could say "this invoice is for that delivery".** Every match was anchored on a purchase order — `procurement_matching_service` matches invoice→PO and delivery→PO, and `ai_import_matching_service.match_existing_invoice` looks for a record with the same reference only so it can refuse a duplicate ("this is the duplicate-invoice signal, not a relationship to build"). Material bought outside the system has no purchase order, so its invoice and its delivery note could both be captured and never be connected. `invoice_matching_results.delivery_id` looks like it was meant for this: it is read once, in `build_proof_pack`, and written nowhere.
- **`invoice_delivery_links` and `invoice_delivery_allocations`** (migration 0083). Many-to-many in both directions, because supplier paperwork is: one consolidated invoice covering a dozen delivery notes, and one bulk delivery note split across several invoices. A column on `invoices` could have held neither.
- **Matching runs from whichever document exists.** `propose_for_invoice` and `propose_for_delivery` are the same scorer read from opposite ends; a delivery note photographed on site routinely arrives weeks before the invoice, and recording it must not wait for one. Supplier and project are hard filters, not scored signals — one supplier's invoice cannot bill another's delivery, and crossing projects would breach the isolation every other query enforces.
- **Every proposal carries its evidence**, in the words the reviewer reads, including the checks that could not be made. Delivery lines record a quantity and no rate, so the value of a delivery is unknown unless its lines came from a priced purchase-order line; where that is missing the amount signal is omitted *and says so*, because a confidence that silently skipped the money check reads as though the money checked out.
- **Nothing is auto-confirmed on a fuzzy score.** A link is confirmed automatically only when the documents reference each other explicitly — a fact read off the paper rather than a similarity — and only when the caller asks. Two candidates scoring within 0.05 of each other are both flagged ambiguous and neither is confirmed.
- **A rejected pair is kept, not deleted.** Deleting it would let the matcher raise the same wrong pair on its next run, and the reviewer would reject it forever.
- **Over-allocation is refused.** Two invoices each claiming the same delivered quantity is how one purchase reaches project cost twice; the refusal names the delivered quantity, what other confirmed invoices already claim, and the excess. Allocations are replaced rather than merged, so a line left out is deliberately removed — merging would leave no way to clear one.
- **Reconciliation states are derived, never stored**, and delivery, invoice and payment stay independent: a delivery note arriving is not evidence anyone has been billed, an invoice arriving is not evidence anything was delivered, and neither says anything about payment, which is still derived from `Payment` rows by `payment_service`.
- New screen at `/reconciliation/external`: suggested matches, unmatched invoices, unmatched delivery notes. The suggestion card shows each signal and its weight, flags ambiguity in words, and shows "Linked by hand" rather than a score for a manual link — there is no model behind a human decision and 1.0 would claim one.
- Two bugs caught before shipping and fixed: `PurchaseOrderItem` prices a line as `rate`, not `unit_price`, so the amount signal would have silently reported "no price" on every priced delivery; and the conflicting-purchase-order penalty was subtracted before any positive signal had been added, so `max(0, 0.0 - 0.30)` discarded it and the weights added afterwards landed on an unpenalised total. Penalties are now held separately and applied in `finalise()`.
- Tests: 29 added in `test_invoice_delivery_links.py`, all passing. Migration 0083 verified empty→head, no-op on re-run, and down to 0082 and back. `tsc --noEmit` and a production `vite build` clean.
- **Not done, and not hidden**: supplier invoices are still header-only — there is no `invoice_items` table — so line-item allocation anchors on delivery lines, and `allocated_amount` is a recorded judgement rather than an extracted invoice line. `ProcurementReconciliation` remains one-of-each and is untouched. Purchase orders are still one-per-invoice. Receipts and supplier statements are not yet document types the classifier knows.

## [2026-11-07] — Fuel storage: price per litre, editing, and removal

- **Fuel cost could not be entered anywhere on the Fuel Management screens.** The costing machinery already existed — `_weighted_avg_cost_per_litre` computed a proper weighted average, `FuelIssue.unit_cost`/`total_cost` were frozen at issue time, and both `cost_summary` and the dashboard reported off them — but cost reached the system through exactly one column, `fuel_deliveries.cost_per_litre`, and no form asked for it. A tank stocked by an opening balance therefore produced NULL-cost issues forever and project fuel spend under-reported by exactly that fuel. A price can now be recorded wherever fuel enters a tank: on both delivery paths, on the opening balance, and on a stock adjustment that adds stock (migration 0082, `fuel_stock_adjustments.cost_per_litre`, nullable with no default).
- **Litres with no recorded price are excluded from both sides of the average**, never counted at zero. 1000 uncosted litres plus 500 at R24 average R24.00, not R8.00 — counting the uncosted litres at zero would value real fuel at nothing and drag every existing tank's average toward it. NULL, not 0, is how a missing price is recorded, which is why the new column has no default. The denominator is litres that *entered*, not litres on hand: that is what a moving-average price means, and it is how deliveries have always behaved, so no existing tank's average moves.
- **A storage location can be corrected in place** (`PATCH .../storage/{id}`). Without it the only way to fix a wrong name or capacity was to create a second tank beside the first, which is how a project ends up with three tanks that are all the same tank. Partial update, so a field the form does not render cannot be blanked by omission. Site and fuel type are refused once fuel has moved through — every issue and adjustment snapshotted the fuel type from the tank, and diesel litres do not become petrol because somebody changed a dropdown. The lock keys on movements rather than on the balance, because a tank drained to zero still has diesel behind it. Project, active state and the opening balance are not editable at all.
- **A storage location can be removed** (`POST .../storage/{id}/retire`), and the response says which of two things happened: a tank nothing was ever recorded against is deleted outright, one with any fuel history is deactivated so that history survives it. A reactivate route exists because otherwise a mistaken removal was recoverable only by SQL.
- **A tank still holding fuel is written off first, with a reason.** Both `list_storage` and the dashboard read active tanks only, so deactivating a tank holding 800 L would have dropped 800 L out of every stock figure while the deliveries and issues that put them there stayed exactly where they were, with nothing reconciling the two. The balance is now posted as a `LOSS` adjustment carrying the reason, so the disappearance is an entry rather than a silence.
- **Deactivating a tank was purely cosmetic.** Nothing checked `is_active` on any write path, so a hidden tank could still accumulate stock that neither the storage list nor the dashboard could show. Issues, adjustments, reconciliations, all three delivery paths and order validation now refuse one.
- Form labels on the Fuel Management page were decorative — a `Label` beside the control with no `htmlFor` — so every input and select on that page was nameless to a screen reader. `Field` now generates the association.
- Request bodies on the storage and legacy-delivery forms are built field by field instead of spreading form state. The spread would have posted `cost_per_litre: ""` and rejected a delivery that records fine today, and posted an unknown key on create that Pydantic discards in silence, so the price would simply have vanished with no error anywhere.
- A price entered today does not retro-value yesterday's issues: `unit_cost` is frozen onto the issue row at issue time. Correct for weighted-average costing, and asserted by a test, but worth saying out loud.
- Tests: 21 backend cases added (66 in `test_fuel_management.py`, all passing) and an 11-case Playwright suite, `fuel-storage-manage.spec.mjs`, driven against a local throwaway database seeded by `scripts/seed_fuel_storage_audit.py`. Migration 0082 verified empty-to-head, no-op on re-run, and down to 0081 and back on a copy seeded with real fuel rows — nine of ten non-empty tables byte-identical afterwards, the tenth being the adjustments table whose price column the downgrade deliberately drops. `tsc --noEmit` and a production `vite build` clean.

## [2026-10-16] — Fleet & workshop: repair history, repair editing, mechanic payments, three more companies

- **Only ten repairs were ever visible.** The cap was never in the database — both the repair list and the cost list already returned everything. It was `.slice(0, 10)` in `VehiclesPage` and `SiteVehicles`, while the heading above printed the true count, so staff saw "35 entries" and ten rows. Both endpoints now paginate in the database (`GET /vehicles/{id}/repairs`, `GET /vehicles/{id}/costs`), with free-text search over title/description/workshop plus status and date filters that cover the whole history, not the page. Ordering carries `id` as a tie-breaker: ordering by date alone is not a stable sort, and repairs opened on the same day could otherwise reshuffle between queries, hiding some and repeating others. Page sizes 10/25/50, maximum capped so nothing can request the whole history at once. The repair list also stopped issuing two queries per row.
- **Repairs can now be corrected after saving.** `PATCH /vehicles/repairs/{id}` existed but no screen offered it, it had no audit trail, and it would rewrite any field. Every accepted change is now recorded field by field (who, when, before, after); a resubmitted form that changed nothing is not recorded. Fields the repair's financial history depends on are refused with a message naming the obstacle — moving a repair that has costs, material requests or mechanic payments booked against it; editing an approved quote or invoice; cutting an amount below what has already been paid. The lock is narrow: description, odometer and notes stay editable throughout.
- **Mechanic payment tracking** (`mechanic_payments`, migration 0078) — a new Workshop tab recording what has been paid to mechanics for vehicle repairs. What is owed is derived from the repair (invoiced amount, else quote, else booked costs) and never stored again, so payment tracking cannot recognise a repair cost a second time; the status follows the money rather than being settable by hand. Partial payments, overpayment refusal, duplicate-reference refusal, and controlled reversal instead of deletion. Deliberately separate from `payments`, which settles supplier invoices — routing repairs through that table would mean raising a supplier invoice per mechanic job. Where a mechanic is an existing supplier, that link is kept.
- **Three further group companies** — Kukhanya Kabusha, Premium Structures, Ophezulu (migration 0077, idempotent: inserts only where no company of that name exists, matched case- and whitespace-insensitively). Only the name is written; registration and VAT numbers are left NULL rather than invented, since they appear on documents going to suppliers and SARS.
- Adding companies alone would have been wrong in two ways. The frontend offered companies as literal `<option>` tags in three screens, so registering one meant editing every form — replaced by `CompanySelect`, which reads the companies table. More seriously, `issuing_company` is a key into a hardcoded letterhead dict in `email_service`, so **a purchase order issued by a new company would have rendered under the HMH Group letterhead**. The resolver now falls back to the companies table by id or name; the two legacy keys still render exactly as before, so documents already issued are unchanged.
- Audit values: a `Numeric` field was recorded as the string `"180000.0"` rather than the number, so a before/after pair could not be compared — the entire point of the trail. Caught by the integration test.
- Tests: 92 added (33 repair history/editing, 52 mechanic payments, 7 integration). Full backend suite 1433 passed, 2 failed — both pre-existing and failing identically with these changes stashed. Migrations 0077 and 0078 apply on an empty database, round-trip, and re-running inserts nothing. Frontend production build clean.
- Known gaps, deliberately not addressed: a repair has no `parts_cost` column (parts reach a repair through material requests and issuances; `total_parts_cost` is hardcoded to 0.0), and the **fuel** timeline still slices to 10 in both vehicle views — same bug class, different feature, needs pagination on the fuel endpoints.

## [2026-08-04] — Site-clerk Fuel balance, PWA mobile layout, dual-access Site Dashboard entry points

- Site Fuel request page now shows "Estimated fuel remaining" with the fuel type and storage location for the selected project/site, or a clear message when no storage location has been configured — this was previously invisible to the site clerk.
- Fixed a dead `pb-safe` Tailwind class (referenced by the bottom mobile nav but never defined) and added real `env(safe-area-inset-*)` handling to sticky headers and the mobile nav, plus defensive `overflow-x: hidden`.
- Rescaled the maskable PWA icon — measured content extended past the W3C maskable safe-zone radius (257px vs a 204.8px limit on a 512px icon); corrected via image scaling, no AI regeneration.
- Added a "Go to Site Dashboard" link on the universal login page, and on the main dashboard for OWNER/OFFICE_ADMIN (new dual-access role concept, mirroring the backend's company-wide role bypass). Fixed three places (`SiteRoute`, `landingForRole`, `SiteLoginPage`) that would otherwise have produced a login loop for these roles.
- Added Playwright coverage at 360×640, 390×844 and 412×915 for `/site/fuel-request` and `/site` (no horizontal overflow, no clipped header/submit controls), plus dual-access routing and Fuel-balance display tests. 19/19 in `pwa-login.spec.mjs`.

## [2026-08-03] — Fix: three attachment entity types bypassed project isolation

- `PROGRESS_CLAIM`, `PROGRAMME_ACTIVITY`, and `WEEKLY_PLAN` attachments (list/upload/delete/download) were reachable by any authenticated user regardless of project membership — `_entity_project_id()` didn't resolve them to a project, so the project-access check was silently skipped. Fixed by adding the missing resolution.
- Separately corrected a test (`test_stage_status_attachment_requires_project_access`) that used a company-wide office role as its "unauthorised outsider" — that role is intentionally company-wide everywhere in the app, so the test's premise was wrong, not the access-control code. No production code changed for that item.
- `test_attachments.py`: 48/48 passing (was 44/45).

## [2026-08-03] — Release-prep hardening: private Fuel evidence and attachment storage

- Fuel evidence and generic attachment uploads (`/attachments/upload`) now go to a private Supabase bucket, never a permanent public URL. `stored_path` is an internal `supabase://<key>` reference; access is only through `GET /attachments/{id}/download`, which re-checks project/entity permission and redirects to a fresh short-lived signed URL.
- The `/uploads` static file mount no longer serves files outside development/test — it previously exposed every local-disk upload with no authentication.
- Outside development/test, missing `SUPABASE_URL`/`SUPABASE_SERVICE_KEY` now fails application startup; a failed private upload raises a controlled error instead of silently falling back to local (ephemeral, unauthenticated) disk.
- Five upload flows that write directly into the shared attachments table outside the Fuel/attachment_service path (delivery notes/signatures, stock usage evidence, stage milestone photos, generated MR/PO PDFs) are unchanged and documented as a residual gap in `KNOWN_BUGS.md`.
- 22 new backend tests added; no production database or Supabase account accessed.

## [2026-08-03] — Release-prep hardening: fail-closed migrations, safer enum DDL

- Backend no longer runs `alembic upgrade head` from a FastAPI startup hook; a migration failure previously logged an error and let the process start anyway, serving traffic against a stale schema. The release/start command is now the sole migration path: `alembic upgrade head && uvicorn ...`.
- Migration `0069`'s `attachment_entity_enum` additions no longer swallow every exception; each value is checked against `pg_enum` first and added only if missing, so a genuine DDL failure now aborts the migration instead of being hidden.
- No deployment performed; verified against disposable local databases only.

## [2026-08-02] — Fuel targeted gap closure (migration 0070)

- Added site-clerk one-step Fuel requests with “my requests”, approval history and next approver.
- Added destination-specific mandatory evidence, audited admin override, configurable vehicle/equipment feasibility and reading provenance.
- Added access-checked notification deep links with independent read state, safe 401 return and clear 403 behavior.
- Added durable non-blocking Fuel workflow emails with recipient resolution, failure logs and bounded retry.
- Added mobile capture compression/progress/retry and verified private evidence is absent from PWA caches.
- No deployment performed.

## [2026-08-02] — Fuel Management, installable PWA and reliable login routing (migration 0069)

- Added independent configurable fuel types, storage, order workflow, partial/verified deliveries, issues/reversals, calculated stock, thresholded reconciliation, adjustments, monitoring and CSV reports.
- Added explicit `fuel.*` permissions, project isolation, audit/notification integration, attachment entities and immutable legacy transaction protection.
- Added six responsive Fuel routes and a dedicated navigation group; legacy page remains at `/fuel-legacy`.
- Added valid branded icons, manifest scope/start URL, service worker, offline fallback, safe update prompt and no-cache deployment headers.
- Hardened `/login`, retained `/site-login` phone/PIN compatibility, server-verified guards, role-safe return destinations, session-expiry handling and production hostname resolution.
- Added 14 backend integration tests and 4 Playwright PWA/login browser tests.
- Migration cycle, 51-test focused backend regression, TypeScript and production Vite build pass.
<!-- Newest first. Dates and commits verified from `git log --format="%h %ad %s" --date=short`. -->

## [2026-07-19] — Municipality Progress Claim + Programme Planning + Weekly Plans (migration 0068)

New modules: municipality progress claims, programme activities, and weekly work plans.

**Backend**
- Alembic migration 0068: `municipality_progress_claims`, `progress_claim_lines`, `progress_claim_evidence`, `programme_activities`, `weekly_plans`, `weekly_plan_items` tables; `CLAIM_READY_FOR_PRICING`, `CLAIM_APPROVED`, `WEEKLY_PLAN_DUE` alert types; `PROGRESS_CLAIM`, `PROGRAMME_ACTIVITY`, `WEEKLY_PLAN` attachment entities
- Models: `MunicipalityProgressClaim`, `ProgressClaimLine`, `ProgressClaimEvidence`, `ProgrammeActivity`, `WeeklyPlan`, `WeeklyPlanItem` (anti-double-count unique constraint on claim lines)
- Services: `progress_claim_service` (generate from 3 sources, state machine, PDF export), `programme_service`, `weekly_plan_service`, `progress_propagation_service` (WeeklyPlanItem → ProgrammeActivity → StageStatus → Lot → Project chain)
- API: 6 routers registered in `main.py` (`/projects/{id}/progress-claims`, `/progress-claims`, `/projects/{id}/programme`, `/programme`, `/projects/{id}/weekly-plans`, `/weekly-plans`)
- **No-pricing rule enforced**: `rate`, `unit_price`, `claim_amount` deliberately absent from `ProgressClaimLine`
- AP-02 / AP-04 / AP-15 compliance maintained

**Frontend**
- `ProgressClaimsPage` + `ProgressClaimDetailPage`: project picker, claim CRUD, generate lines, status transitions, Export PDF, no-pricing notice
- `ProgrammePlanPage`: activity CRUD, baseline lock, progress bars, critical path/milestone indicators
- `WeeklyPlanPage`: dual-column plan list + item detail, mark-done, submit/approve flow
- API clients: `progressClaims.ts`, `programme.ts`, `weeklyPlans.ts`
- AppRouter: 4 new routes; AppSidebar: 3 new items under "Progress" group

**Tests**
- 38 tests (T01-T38) in `tests/test_progress_claims.py` — all pass
- `StageMaster` model corrected: added `code`, `is_active`, `updated_at` columns to match live DB schema

---

## [2026-07-11] ec5d1f2 — Warehouse Transfer Approval + Supplier Payment Due Alerts

**Warehouse Transfer (project-to-project stock movement):**
- Site clerk submits transfer request with mandatory reason; office notified via WhatsApp
- 3 OFFICE_AND_ABOVE votes required; auto-executes on third vote (writes paired TRANSFER_OUT/TRANSFER_IN ledger rows)
- OWNER single-vote override
- Reject with reason supported
- Pending transfers panel visible on ProjectWarehousePage

**Supplier Payment Due Alerts:**
- `payment_due_days` integer field added to suppliers (e.g., 30 = Net 30)
- Invoice `due_date` auto-computed from `invoice_date + payment_due_days` when not manually set
- Daily scan: `PAYMENT_DUE` alert when due within 7 days; `OVERDUE_PAYMENT` alert when overdue; 23h deduplication
- Manual trigger button in Notification Settings page
- Cron endpoint `POST /api/v1/internal/scan-payment-due` for Task Scheduler / Render cron
- Migrations: 0066 (warehouse transfer tables) + 0067 (supplier payment_due_days column)

---

## [2026-07-10] b4b5e2e — Company Dropdown + Issuing Company Autofill

- Project create/edit forms: "Client Name" free-text replaced with Company select (HMH Group / Minerat Construction & Civils)
- Procurement pipeline: issuing company selector pre-fills from `project.client_name` via `clientNameToIssuingKey()` helper

## [2026-07-10] b648872 — Project Cost Summary Page

- New route `/projects/:projectId/cost-summary`
- Full project cost breakdown in a single view

## [2026-07-10] f75a5ba — Machine Hours in Fuel Log

- `hours_operated` optional float field added to fuel log entries
- Table shows L/hr calculation when hours are recorded
- Migration: 0063 (fuel_per_hour)

## [2026-07-10] acb63ab — Daily Summary Trigger + Label Fix

- "Send Daily Summary Now" button added to Notification Settings page
- Authenticated trigger endpoint `POST /notification-settings/trigger-daily-summary`

---

## [2026-07-09] 99720ec — BOQ Access Control, Extra MR Reasons, WhatsApp Cron, Company-Project Linking

- BOQ write operations gated to OFFICE_AND_ABOVE (site staff can no longer modify BOQ directly)
- Extra "reason" field on MR order amendments
- WhatsApp cron authenticated UI trigger
- Company-project linking via CompaniesPage

## [2026-07-09] 47f9a8e — Rafiq Label + Override Dialog Clarity

- "Office Admin" display label renamed to "Rafiq" in override dialogs for clarity

---

## [2026-07-08] cfbea07 / 3b4e62b / 2d2d8d8 / 1b9c376 — Workshop Module Complete (Phases A–D)

**Phase A — 3-person MR approval:**
- Workshop repair request creates an MR with 3-vote gate; OWNER override

**Phase B — Email suppliers for quotes:**
- After MR approval, system emails configured suppliers requesting parts quotations
- MREmailLog records each send

**Phase C — Quote upload and 3-person approval:**
- Suppliers' quote PDFs uploaded by office; 3-person approval gate before PO creation

**Phase D — PO, Invoice, Delivery Note:**
- Full PO → delivery note → invoice chain for workshop repair jobs
- Parts issuance from project warehouse stock to repair job

---

## [2026-07-07 to 2026-07-08] — Vehicle Fleet Management (Phases 1–5)

- Workshop module Phase 1: backend models (RepairJob, vehicle enhancements)
- Phase 2: Site dashboard Workshop tab for site staff
- Phase 3: Office vehicle management page (assign/unassign to projects, repair workflow)
- Phase 4: Parts issuance log from office
- Phase 5: Parts history tab on vehicle detail panel
- VIN field on vehicles (migration 0045)
- Site vehicle features migration (0057)
- Auto-assign vehicle to project warehouse on assignment
- Site dashboard vehicles tab: bulk fuel, repair, transfer requests

---

## [2026-07-01] — Test: Delivery → BOQ Update + BOQ Fixes

- Integration test `test_delivery_boq_update.py` added
- BOQ deduplication: unit case normalisation
- BOQ specificity matching improved
- PDF table row re-joining for split cells in quote extraction

---

## [2026-06-30] — Procurement Quote Extraction + Document Centre Fixes

- Alphanumeric units in quote line-item parser
- Per-item idempotency on quote extraction
- Email body MR match improvement
- Supplier Document Centre: MR lookup uses MREmailLog (not PO chain)

---

## [2026-06-19] Phase 3M — Procurement Pipeline 7 Bug Fixes + 41-Test E2E Suite

See memory: `project_phase3m_pipeline_fixes.md`
- 7 production bugs fixed in MR→PO→Delivery→Invoice pipeline
- 41-test e2e suite added (`test_e2e_procurement_pipeline.py`)

---

## [2026-05-26] Phase 3V — Security Hardening + Upload Validation

See memory: `project_phase3v_security.md`
- Upload MIME validation
- Admin endpoint hardening
- JWT startup secret-key check
- `check_project_access()` project isolation helper

---

## [2026-05-26] Phase B Security Audit

- 1 CRITICAL + 5 HIGH + 6 MEDIUM fixed
- 2 MEDIUM + 1 LOW accepted as risk
- WhatsApp HMAC verification, cron endpoint hardening, exception leak fixes, input validation
- See `SECURITY_AUDIT_PHASE_B.md` for full detail

---

## [2026-04 to 2026-05] Initial Build (Migrations 0001–0055)

Full system build covering:
- Core schema: projects, sites, lots, BOQ, suppliers, items, users, access control
- Full procurement pipeline: MR → Quote → PO → Delivery → Invoice → Payment
- Stock ledger (append-only) + `stock_balances` materialized view
- WhatsApp notification system: SystemAlert, AlertRecipient, NotificationQueue, background drain loop
- Gmail SMTP/IMAP + Document AI (Claude + Google Vision) OCR pipeline
- Site dashboard portal (restricted tablet view for site staff)
- Subcontractor work-done module, municipality invoices
- Audit log, reconciliation, procurement analytics, proof packs
- BOQ templates, allocation, job cards
- Fuel management module
- Phase 3Q.1: Notification Settings page, recipient management, per-category subscriptions
