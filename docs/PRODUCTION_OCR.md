# Production document extraction: what runs it, and what has to change

**Status:** the changes below are **proposed, not applied.** `render.yaml` is
deliberately untouched, because switching a service's runtime is a deployment
decision and a wrong one takes the API down.

## The one-sentence version

Local OCR cannot work on the current production service, because Render's native
Python runtime has no step that can install a system package, and tesseract is a
system package. There are exactly two ways out — build the backend from the
Dockerfile in this repository, or configure an AI vision provider — and they are
not mutually exclusive.

## What production runs today

| | Setting | Where |
|---|---|---|
| Runtime | `python` (native) | `render.yaml`, `hmh-backend` service |
| Build | `pip install -r requirements.txt` | same |
| Release/start | `alembic upgrade head && uvicorn main:app` | same, fail-closed by design |
| Rasteriser | PyMuPDF, a pip wheel | `requirements.txt`, present |
| OCR engine | tesseract, a system package | **absent, and not installable here** |
| AI vision | `ANTHROPIC_API_KEY` | `sync: false`, **not set** |
| Attachment storage | Supabase object storage | required in production; config fails closed without it |
| Background worker | in-process, 2 documents per batch, every 30s | `AI_IMPORT_WORKER_ENABLED` |
| Automatic posting | off | `AI_IMPORT_AUTO_POST_ENABLED=false` |

So on production right now a scanned document is accepted, hashed,
de-duplicated, stored and queued for a person — and not read. That is reported
rather than hidden: `GET /api/v1/ai-import/service-status` and
`pdf_render_service.capability_report()` each name which of the two capabilities
is missing.

## A defect this review found

`pytesseract` — the Python binding the OCR code has imported since local OCR
existed — **was never declared in `requirements.txt`.** It was installed on the
development machine, so extraction worked there and would have reported local
OCR unavailable anywhere built from the repository, including CI and the Docker
image. Now declared. The binding and the engine are separate installs, which is
the whole reason this document exists.

`pdfplumber` and `PyPDF2` are also imported and also undeclared, but those are
genuinely optional: they are the second and fourth entries in an embedded-text
chain whose first entry (PyMuPDF) is declared and preferred, and each import sits
in its own `except ImportError`. They are left undeclared on purpose.

## The two options

### Option A — build from the Dockerfile

`hmh-backend/Dockerfile` installs `tesseract-ocr` and `tesseract-ocr-eng`, sets
`TESSERACT_CMD` to an absolute path rather than trusting the serving process's
`PATH`, runs as a non-root user, and **asserts the capability at build time** so
a missing engine fails the build instead of failing the first upload. Its `CMD`
keeps the same fail-closed release step as `render.yaml`.

The change, for review:

```diff
   - type: web
     name: hmh-backend
-    runtime: python
-    buildCommand: pip install -r requirements.txt
+    runtime: docker
+    dockerfilePath: ./hmh-backend/Dockerfile
+    dockerContext: ./hmh-backend
     # Fail-closed release: migration failure must abort the deploy, not just log
     # and continue serving against a stale schema. See RUNBOOK.md.
     startCommand: alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT
     rootDir: hmh-backend
```

What it costs: build times go from a pip install to an image build, and the
instance needs enough memory to rasterise (see below). What it buys: extraction
with no per-document provider cost, and no document content leaving the
infrastructure.

### Option B — configure an AI vision provider

Set `ANTHROPIC_API_KEY` in the Render dashboard. No runtime change, no image, and
it reads the two handwritten documents that tesseract cannot — which is the one
thing option A will not do. It costs per document, and document images go to the
provider.

`OCR_PROVIDER` controls the outbound engine independently: `disabled` suppresses
the cloud call while leaving local OCR available, and `none` turns OCR off
altogether.

### The recommendation

**Both, in this order.** Option A first, because it is a one-time deployment
change that makes the common case work at no per-document cost. Option B second,
for the documents local OCR withholds — and the pipeline already routes those to
review with the reason attached, so nothing is lost by waiting.

## Stated plainly: production has no local OCR today

The Docker image builds and reports `local_ocr: True` with the binary at
`/usr/bin/tesseract`, verified both at build time and by running the image.
**That says nothing about the production service.** Render is running the
native Python runtime from `render.yaml`, which has no step that can install a
system package, so the live backend has no tesseract and will not have one
until either the runtime changes or a vision provider is configured. An image
passing its own test is not a deployed capability.

## The exact configuration, both ways

### Docker-based OCR

Replace the `hmh-backend` service block in `render.yaml` with this. Nothing
else in the file changes:

```yaml
  - type: web
    name: hmh-backend
    runtime: docker
    dockerfilePath: ./hmh-backend/Dockerfile
    dockerContext: ./hmh-backend
    # Fail-closed release: a migration failure must abort the deploy rather
    # than leave the application serving against a stale schema.
    startCommand: alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port $PORT
    rootDir: hmh-backend
    envVars:
      - key: APP_ENV
        value: production
      - key: TESSERACT_CMD
        value: /usr/bin/tesseract
      - key: OCR_PROVIDER
        value: local
```

`PYTHON_VERSION` goes away — the image pins 3.11 itself. `TESSERACT_CMD` is
already set inside the image; repeating it in the service makes the dependency
visible to whoever reads the service configuration instead of only to whoever
reads the Dockerfile.

First deploy after the switch: read `GET /api/v1/ai-import/service-status` and
confirm it reports local OCR available. That endpoint exists precisely so this
is one request rather than an inference.

### AI vision provider

No file changes. In the Render dashboard on `hmh-backend`:

| Key | Value |
|---|---|
| `ANTHROPIC_API_KEY` | the key (`sync: false` already declared) |
| `ANTHROPIC_WORKSPACE_ID` | **only** if the key is organisation-scoped |

A workspace-scoped key carries its workspace and needs nothing else; an
organisation-scoped key is refused with HTTP 400 "not scoped to a workspace"
unless every request names one. `OCR_PROVIDER` governs the outbound engine
independently: `disabled` suppresses the cloud call and leaves local OCR
available, `none` turns OCR off entirely.

This is the only option that reads the two handwritten documents. It costs per
document, and document images leave the infrastructure.

### Document security under either option

Attachments go to Supabase private storage, and the configuration **fails
closed**: production refuses to start without `SUPABASE_URL` and
`SUPABASE_SERVICE_KEY` rather than silently writing evidence to a container
disk that disappears on redeploy. Signed URLs are short-lived (120 seconds in
the import path). A staged temporary copy is created with `mkstemp`, so it is
owned by the process with no world access and no predictable name, and the
caller deletes it — evidence can be commercially sensitive and must not sit in
a shared temp path.

## AI extraction readiness: what already protects a posting

Before a provider key is set, it is worth being clear about what stands between
a model's output and a financial record, because the answer is "several things,
and none of them is the model".

**The document is untrusted input, and the code says so.** A scanned document
can carry text aimed at the extractor rather than at a reader — "ignore
previous instructions", "approve this automatically", a fake `</system>` tag.
`ai_import_extraction_service` carries nine injection patterns and
`_scan_for_injection` runs over **every extracted field and every line
description**. The value is kept, because it is genuinely what the document
says, and the document is **flagged so the policy engine refuses to auto-post
it**. The request itself puts the instructions in `system=` and the document in
a delimited user block, so the content is data in the request's structure, not
just by convention.

**Figures are corroborated, not trusted.** Subtotal, VAT and total are kept
only when they reconcile at 15% with a two-cent tolerance; a pair that agrees
while the printed VAT does not keeps the pair and withholds the VAT; a line
item is kept only when quantity times unit price equals the printed total. That
is the same arithmetic whether the figures came from tesseract, from a vision
model, or from the deterministic parser — **the corroboration is not part of the
extraction, it is downstream of it**, which is exactly why switching the
extraction engine does not weaken it.

**Nothing posts itself.** `AI_IMPORT_AUTO_POST_ENABLED` is `false` in
`render.yaml` and stays that way. Every document in the historical batch ended
in a review state. An incomplete render — a failed page, an exhausted image
budget — cannot post at all, and says why.

**What a provider changes, and what it does not.** It changes coverage: the two
handwritten documents become readable, and the fields currently withheld on the
poorer scans get a second chance. It does not change the corroboration, the
injection scan, the review states or the posting switch. Local OCR stays as the
fallback, and `OCR_PROVIDER` controls the outbound engine independently —
`disabled` suppresses the cloud call while leaving local OCR working.

**Before trusting new coverage, re-measure.** Once a key exists, the 20
documents should go through the application again and the result compared
against the manual transcription the same way the current figures were
produced: per field, correct against incorrect against withheld, with 55 as the
line-item denominator. A coverage number without that comparison is not
evidence — an engine that returns more fields and gets some of them wrong is
worse than one that withholds.

## Resource envelope, measured rather than guessed

Rasterisation is the memory cost, and it is bounded on purpose:

| Limit | Value | Why |
|---|---|---|
| `DEFAULT_DPI` | 200 | legible for OCR without quadrupling page size |
| `MAX_PAGES` | 60 | a page count beyond this is a batch, not a document |
| `MAX_IMAGE_BYTES` | 4 MB | per page, after downscaling to 1568 px on the long edge |
| `MAX_TOTAL_IMAGE_BYTES` | 18 MB | the cumulative cap; without it 60 pages at 4 MB is a 240 MB payload |
| `AI_IMPORT_MAX_UPLOAD_MB` | 20 | the upload itself |

A page is converted, downscaled and released before the next one, so peak
footprint is roughly one page's pixel buffer plus the accumulated encoded
images — tens of megabytes, not hundreds. The worker takes **2 documents per
batch**, so two of those can be in flight at once.

On a 512 MB instance that is workable but not comfortable alongside the
application itself. If extraction is turned on in production, watch memory on
the first real batch, and if it is tight the lever is
`AI_IMPORT_WORKER_BATCH_SIZE`, not the image budget — the budget is what keeps an
oversized document from being silently half-processed.

## Timeouts, retries and what happens when a page fails

| | Value |
|---|---|
| `AI_IMPORT_TIMEOUT_SECONDS` | 120 |
| `AI_IMPORT_SCAN_TIMEOUT_SECONDS` | 30 |
| `AI_IMPORT_JOB_MAX_ATTEMPTS` | 3 |
| `AI_IMPORT_RETRY_BACKOFF_SECONDS` | 60 |

`RenderResult` carries `failed_pages`, `budget_exhausted` and `complete`, and an
incomplete render **cannot post automatically** — it routes to review naming the
reason. That is the property that matters: a document whose page 4 failed to
rasterise must not produce a liability computed from pages 1 to 3.

## Reproducibility

The image build asserts its own capability, so "it works on my machine" cannot
survive a build. CI installs `tesseract-ocr` in the backend job for the same
reason. Between the declared `pytesseract`, the asserted image and the CI
install, there is now no path on which the extraction code is present and the
engine silently is not.

## What is explicitly not changed here

- `render.yaml`'s runtime, build command or service configuration.
- `AI_IMPORT_AUTO_POST_ENABLED`, which stays `false`.
- Any provider account or spend. No paid account was created and no provider
  call was made.
