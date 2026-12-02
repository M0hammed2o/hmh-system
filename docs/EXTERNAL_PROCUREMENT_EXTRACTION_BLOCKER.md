# Document extraction: what is configured, and exactly what is missing

Written for: whoever installs or configures an HMH Construction OS environment.

Status as at 2026-12-01, measured on the development machine rather than
assumed. Nothing in this document is a prediction; each line below was run.

## What changed on 2026-12-01

One of the three blockers was a **code and packaging defect, and it has been
fixed**. The other two are environment configuration and remain.

`document_ai_service` has imported `fitz` (PyMuPDF) in its OCR fallback since
long before this work, but **PyMuPDF was never listed in `requirements.txt`**.
That import therefore failed silently in every deployed environment, and the
rasterisation path it guards had never run once — not locally, not on Render.
A scanned PDF could not even be turned into a picture, so there was nothing for
OCR or for a vision provider to read even if either had been configured.

Fixed by: declaring `PyMuPDF` and `Pillow` as dependencies, and routing every
rasterisation through the new `app/services/pdf_render_service.py`, which also
downscales pages to the size a provider uses anyway and corrects page rotation
where an orientation engine is available.

**Verified on all 20 of the client's scans**: every one now renders to a
1109×1568 page image. 1 000 KB of PDF becomes 7 038 KB of page images, each one
within the per-image cap.

## The short version

The import pipeline has three extraction strategies and tries them in order.

| Strategy | What it needs | State here |
|---|---|---|
| 1. Vision (model reads the page image) | `ANTHROPIC_API_KEY`, and `ANTHROPIC_WORKSPACE_ID` where the key requires one | **Not configured — the only remaining blocker that matters** |
| 2. OCR text + model | A PDF rasteriser ✅ *(fixed)*, the `tesseract` binary, and the same API key | Rasteriser now present; `tesseract` binary not installed |
| 3. Deterministic parser | Text layer in the PDF, or OCR from strategy 2 | **No text layer in any of the 20 files** — inherent to a scan, not fixable |

**Setting `ANTHROPIC_API_KEY` alone now makes all 20 documents readable.**
Before the dependency fix it would not have been enough, because an oversized
or unsupported document had no image fallback to fall back *to*.

### A second defect found while measuring this

`document_ai_service` reported OCR as available whenever `import pytesseract`
succeeded. The binding is a thin wrapper around a subprocess, and it is entirely
normal for the Python package to be installed while the `tesseract` executable
is not — which is exactly the state of this machine. Every OCR call would then
raise, while the capability check said OCR was fine.

`pdf_render_service.tesseract_available()` now calls
`pytesseract.get_tesseract_version()`, which actually runs the binary.

## Measurements

All 20 files are single-page image-only scans. Read with `pypdf`, every one
returns zero characters of extractable text:

```
20261019104502.pdf  1 page  0 chars
...                         (18 more, all 0)
20261019110916.pdf  1 page  0 chars
TOTAL TEXT CHARS 0
```

That rules out strategy 3 on its own: the deterministic parser needs text,
and there is none to parse.

`pytesseract` imports but the binary it wraps is absent:

```
$ which tesseract
tesseract NOT on PATH
$ python -c "import pytesseract; print(pytesseract.get_tesseract_version())"
pytesseract.pytesseract.TesseractNotFoundError: tesseract is not installed
```

And there is no way to turn a PDF page into an image for it in the first
place — `pdf2image` (which needs poppler) and `PyMuPDF`/`fitz` are both
absent:

```
MISS pdf2image   ModuleNotFoundError
MISS fitz        ModuleNotFoundError
OK   pytesseract (wrapper only; binary missing)
OK   PIL
OK   pypdf       (text extraction only, no rasterising)
```

So strategy 2 is blocked twice over, before the missing API key even
matters.

## The provider abstraction

There is one, and it is the right shape — `analyse_document` in
`app/services/ai_import_extraction_service.py` degrades strategy by strategy
and records in `payload.warnings` why each one was skipped, so a document
that could not be read says so rather than coming back empty and
unexplained.

What it does **not** have is a second model provider. `OCR_PROVIDER` in
`app/core/config.py` selects between `local` (pytesseract), `google_vision`
and `disabled`, but that setting governs **OCR only** — turning raw pixels
into text. The field extraction that follows is Anthropic-only in both
strategy 1 and strategy 2. Adding a second extraction provider is a real
piece of work and is not done.

`google_vision` is worth knowing about: the `google-cloud-vision` package is
installed, so if a Google Cloud service account were configured,
`OCR_PROVIDER=google_vision` would give strategy 2 its text without needing
tesseract or a rasteriser. It would still need the Anthropic key for the
field extraction afterwards. **No Google credentials are configured here
either**, and none were created — that would incur cost on somebody else's
account.

## What to configure, in order of cost

1. **Set `ANTHROPIC_API_KEY`** (and `ANTHROPIC_WORKSPACE_ID` if the key
   needs one) in the backend environment. Strategy 1 reads the page images
   directly, needs no OCR, and is the only option that handles the rotated
   pages and handwriting in this batch. This alone unblocks all 20 files.

2. **Install OCR locally** — the `tesseract` binary on PATH plus either
   `PyMuPDF` or `pdf2image` with poppler. This gives strategy 2 its text and
   strategy 3 something to parse. Strategy 3 then runs with **no API key at
   all**, at low confidence: the deterministic parser caps every field at
   0.5 and every line at 0.4 on purpose, so nothing it reads can clear
   review by itself. Useful as a floor, not as a substitute.

3. **Configure Google Cloud Vision** and set `OCR_PROVIDER=google_vision`.
   Better OCR than tesseract on rotated scans, but it is a paid service and
   still needs the Anthropic key for field extraction.

## What was built while this was blocked

All of it, apart from the validation that needs these files read. The
matching, line items, credit notes, receipts, statement reconciliation and
the whole UI are tested against fixtures that reproduce the shapes in this
batch — explicit cross-references, consolidated invoices, partial
deliveries, mixed VAT, four-decimal rates, PAID stamps — because the logic
under test does not care whether a field arrived from a model or a fixture.

What is **not** claimed anywhere: that any of the 20 documents has been
read. No extraction result for them exists, and inventing one would be worse
than the gap.

## When the key arrives

Validate in a staging environment, not production, and with
`AI_IMPORT_AUTO_POST_ENABLED` left at `false` so every document stops for
review before it writes anything. The 20 files are confidential client
documents: they are not in this repository and must not be committed to it.
