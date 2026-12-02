# HMH backend, with the OCR engine the extraction pipeline needs.
#
# Why this file exists
# --------------------
# Every document in the client's historical batch is a photograph of a page
# with no embedded text layer. Reading one takes two things: a rasteriser
# (PyMuPDF, a pip wheel, already in requirements.txt) and an OCR engine
# (tesseract, which is a system package and is not).
#
# Render's native Python runtime cannot install system packages -- its build
# command is `pip install -r requirements.txt` and there is no apt step. So on
# the current production deployment the pipeline renders every page correctly
# and then has nothing to read it with, unless an AI vision provider is
# configured. That is a real constraint, not an oversight, and this image is
# the way out of it: pointing the Render service at a Dockerfile instead of
# the Python runtime gives the same application with tesseract present.
#
# Switching is a deployment decision, so render.yaml is left alone. To make
# it, replace `runtime: python` with `runtime: docker` and
# `dockerfilePath: ./hmh-backend/Dockerfile` on the hmh-backend service, drop
# its buildCommand, and keep the existing startCommand -- the release step
# still has to run `alembic upgrade head` and still has to fail the deploy if
# the migration fails.
#
# Without this image, and without an ANTHROPIC_API_KEY, a scanned document is
# stored, hashed, de-duplicated and queued for a person. Nothing is invented;
# it simply is not read. GET /api/v1/ai-import/service-status and
# pdf_render_service.capability_report() both report which of the two is
# missing rather than implying the pipeline works.

FROM python:3.11-slim AS base

# tesseract-ocr        the OCR engine itself
# tesseract-ocr-eng    the English language data; without it tesseract
#                      installs but every call fails for want of a model
# libgl1, libglib2.0-0 Pillow/PyMuPDF runtime libraries
#
# --no-install-recommends keeps the image from pulling in all of the other
# language packs, which are large and unused.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr \
      tesseract-ocr-eng \
      libgl1 \
      libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

# Stated outright rather than left to PATH discovery. The serving process does
# not inherit the shell PATH of whoever built the image, and
# pdf_render_service resolves this variable first precisely so a deployment
# can be explicit about which binary it means.
ENV TESSERACT_CMD=/usr/bin/tesseract \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /app

# Dependencies first, so a code change does not re-resolve the whole
# dependency tree on every build.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Fail the build, not the first upload, if the engine is missing. An image
# that reports "local OCR unavailable" at runtime looks like a configuration
# problem to whoever is holding the invoice.
RUN python -c "\
from app.services import pdf_render_service as r;\
rep = r.capability_report();\
print('capability:', rep);\
assert rep['rasterisation'], 'PyMuPDF missing from the image';\
assert rep['local_ocr'], 'tesseract missing from the image';\
print('ocr binary:', rep['local_ocr_binary'])"

# Run as a non-root user. The application writes only to temporary paths and
# to object storage, so it needs nothing in the image at runtime.
RUN useradd --create-home --uid 10001 hmh && chown -R hmh:hmh /app
USER hmh

EXPOSE 8000

# Migrations run as part of the release, and a migration failure must abort
# the deploy rather than leave the application serving against a stale
# schema. This mirrors render.yaml's startCommand; see docs/RUNBOOK.md.
CMD ["sh", "-c", "alembic upgrade head && uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
