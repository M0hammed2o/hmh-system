"""
PDF rasterisation and page-image preparation.

Why this module exists
----------------------
Every document in the client's historical batch is a **scan**: a PDF whose pages
are a single photograph with no embedded text layer at all. ``pypdf`` — the only
PDF dependency the backend declared before this module — returns an empty string
for every one of them, so all three extraction strategies in
``ai_import_extraction_service`` started from nothing:

* vision     needed the provider key,
* OCR text   needed a rasteriser to turn the page into an image for tesseract,
* regex      needed text that was never there.

``document_ai_service`` already *used* ``fitz`` in its OCR fallback, but PyMuPDF
was never listed in ``requirements.txt``. That import therefore failed silently
in every deployed environment, and the fallback it guards has never once run in
production. Adding the dependency and routing every rasterisation through this
one module is the fix.

Rotation
--------
Two documents in the batch are photographed sideways, and both report
``page.rotation == 0``: the rotation is in the *pixels*, not in the PDF's
``/Rotate`` attribute. Trusting ``/Rotate`` therefore detects nothing. We detect
from content instead — via tesseract's orientation-and-script detection when the
binary is present, and otherwise we leave the page alone and say so, because a
guessed rotation that is wrong is worse than none: it turns a readable page into
an unreadable one and the confidence score gives no hint why.

Everything here is advisory and non-raising: a caller that cannot rasterise must
degrade to the next strategy, never fail the ingest.
"""

from __future__ import annotations

import io
import os
import shutil
import logging
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# Rasterisation defaults.
#
# 200 dpi is the floor at which 8-10pt invoice body text survives OCR; 150 loses
# decimal points in totals, which is the one place a misread is most expensive.
DEFAULT_DPI = 200
# A ceiling so a 600-page document cannot exhaust memory one page at a time.
MAX_PAGES = 60
# Per-image cap after encoding. The provider's own limit is far higher; this is
# about not posting 40 MB when 2 MB reads identically.
MAX_IMAGE_BYTES = 4 * 1024 * 1024

# Ceiling on the *sum* of the page images handed to one provider request.
#
# MAX_IMAGE_BYTES caps a single page. Nothing capped the total, so a 60-page
# scan could in principle assemble 240 MB of PNG -- against a provider
# request limit of 32 MB, and base64 inflates whatever we send by 4/3. The
# request would be refused after all the rendering work was done, and the
# failure would read as a provider error rather than "this document is too
# big, split it". 18 MB of raw image is ~24 MB encoded, which leaves room
# for the prompt and the JSON envelope.
MAX_TOTAL_IMAGE_BYTES = 18 * 1024 * 1024
# Longest edge the provider down-samples to anyway. Sending more costs tokens
# and buys nothing.
MAX_EDGE_PX = 1568

PNG_MIME = "image/png"
JPEG_MIME = "image/jpeg"


class RasterisationUnavailable(RuntimeError):
    """PyMuPDF is absent, or the bytes are not a PDF this build can open."""


@dataclass
class RenderedPage:
    """One rasterised page, ready to hand to OCR or to a vision provider."""

    page_number: int                      # 1-based, as a human would cite it
    image_bytes: bytes
    media_type: str
    width: int
    height: int
    dpi: int
    rotation_applied: int = 0             # degrees clockwise, 0/90/180/270
    rotation_basis: str = "not assessed"  # how that angle was arrived at

    @property
    def size_kb(self) -> int:
        return round(len(self.image_bytes) / 1024)


@dataclass
class RenderResult:
    pages: list[RenderedPage] = field(default_factory=list)
    page_count: Optional[int] = None      # total in the document, before capping
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)   # 1-based
    budget_exhausted: bool = False

    @property
    def rendered(self) -> int:
        return len(self.pages)

    @property
    def total_image_bytes(self) -> int:
        return sum(len(p.image_bytes) for p in self.pages)

    @property
    def complete(self) -> bool:
        """
        Every page of the document was rendered, and none failed.

        This is the flag a posting decision must consult. A financial total
        read off pages 1-60 of a 73-page document, or off a document whose
        page 4 failed to rasterise, is not the document's total -- the
        missing page may carry further line items, a discount, or a second
        VAT block. Posting from an incomplete render is how a supplier
        balance silently goes wrong, so callers route these to review
        instead. See `incompleteness_reason` for what to tell the user.
        """
        return (
            not self.truncated
            and not self.budget_exhausted
            and not self.failed_pages
            and self.page_count is not None
            and self.rendered == self.page_count
        )

    @property
    def incompleteness_reason(self) -> Optional[str]:
        """Why this render must not be posted from, in a sentence, or None."""
        if self.complete:
            return None
        bits: list[str] = []
        if self.truncated:
            bits.append(
                f"only the first {self.rendered} of {self.page_count} pages were rendered"
            )
        if self.budget_exhausted:
            bits.append(
                f"the page images reached the {MAX_TOTAL_IMAGE_BYTES // (1024 * 1024)} MB "
                f"request ceiling after {self.rendered} page(s)"
            )
        if self.failed_pages:
            listed = ", ".join(str(n) for n in self.failed_pages)
            bits.append(f"page(s) {listed} could not be rendered")
        if not bits and self.page_count is not None and self.rendered != self.page_count:
            bits.append(f"{self.rendered} of {self.page_count} pages were rendered")
        return (
            "; ".join(bits)
            + ". Totals read from a partial document are not the document's totals, "
            "so this needs review or splitting rather than posting."
        )


# ── Availability ──────────────────────────────────────────────────────────────

def _pymupdf():
    """
    Import PyMuPDF under whichever name this version exposes.

    2.x renamed the package to ``pymupdf`` and emits a FutureWarning for the old
    ``fitz`` alias; 1.x only has ``fitz``. Try the new name first so a current
    install does not warn on every single document.
    """
    try:
        import pymupdf                    # type: ignore
        return pymupdf
    except ImportError:
        pass
    try:
        import fitz                       # type: ignore
        return fitz
    except ImportError as exc:
        raise RasterisationUnavailable(
            "PyMuPDF is not installed, so a scanned PDF cannot be turned into a "
            "page image. Install the 'PyMuPDF' package (it ships as a self-contained "
            "wheel and needs no system libraries)."
        ) from exc


def rasterisation_available() -> bool:
    """True when this process can turn a PDF page into pixels."""
    try:
        _pymupdf()
        return True
    except RasterisationUnavailable:
        return False


def _pillow():
    try:
        from PIL import Image             # type: ignore
        return Image
    except ImportError as exc:
        raise RasterisationUnavailable(
            "Pillow is not installed, so page images cannot be resized or rotated."
        ) from exc


# Where the binary might be, in order of authority. TESSERACT_CMD first so a
# deployment can state it outright; then PATH; then the places the standard
# installers use, because "installed but not on PATH" is the normal outcome of
# the Windows installer and of a container that puts it somewhere deliberate.
_TESSERACT_FALLBACKS = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    "/usr/bin/tesseract",                 # Debian/Ubuntu, incl. our Dockerfile
    "/usr/local/bin/tesseract",           # built from source, Homebrew on Intel
    "/opt/homebrew/bin/tesseract",        # Homebrew on Apple silicon
)

_resolved_cmd: Optional[str] = None
_resolve_attempted = False


def _resolve_tesseract() -> Optional[str]:
    """
    Locate the binary once and tell pytesseract where it is.

    pytesseract defaults to the bare name "tesseract" and shells out, so it
    works only when the binary is on PATH of the *serving process* -- which is
    not the same PATH as the shell someone installed it from. Pointing
    `tesseract_cmd` at a resolved absolute path removes that coupling, and
    makes TESSERACT_CMD the single thing a deployment has to set when the
    binary lives somewhere unusual.
    """
    global _resolved_cmd, _resolve_attempted
    if _resolve_attempted:
        return _resolved_cmd
    _resolve_attempted = True

    candidates: list[str] = []
    explicit = os.environ.get("TESSERACT_CMD", "").strip()
    if explicit:
        candidates.append(explicit)
    found = shutil.which("tesseract")
    if found:
        candidates.append(found)
    candidates.extend(_TESSERACT_FALLBACKS)

    for candidate in candidates:
        if candidate != explicit and not os.path.isfile(candidate):
            # An explicit setting is tried even if the path looks wrong, so the
            # resulting error names what was configured instead of silently
            # falling through to a different binary than the one asked for.
            continue
        try:
            import pytesseract            # type: ignore
            pytesseract.pytesseract.tesseract_cmd = candidate
            pytesseract.get_tesseract_version()
            _resolved_cmd = candidate
            logger.info("tesseract resolved to %s", candidate)
            return _resolved_cmd
        except Exception as exc:          # noqa: BLE001 - try the next candidate
            logger.debug("tesseract candidate %s unusable: %s", candidate, exc)

    return None


def tesseract_cmd() -> Optional[str]:
    """The resolved binary path, or None. For diagnostics and the deploy check."""
    return _resolve_tesseract()


def tesseract_available() -> bool:
    """
    True when the tesseract *binary* can actually be run.

    ``import pytesseract`` succeeding proves only that the Python binding is
    installed — the binding is a thin wrapper around a subprocess, and it is
    perfectly normal for the wrapper to be present while the executable it shells
    out to is not. Checking the import alone reports OCR as available on a machine
    where every call will raise.
    """
    return _resolve_tesseract() is not None


# ── Rotation ──────────────────────────────────────────────────────────────────

def detect_rotation(image_bytes: bytes) -> tuple[int, str]:
    """
    Return ``(degrees_clockwise, basis)`` to bring the page upright.

    Only tesseract's orientation-and-script detection is trusted. When it is
    unavailable we return ``(0, ...)`` rather than guessing: a page rotated the
    wrong way by a heuristic reads as confident nonsense, whereas an untouched
    sideways page is visibly sideways and a vision provider handles it natively.
    """
    if not tesseract_available():
        return 0, "not assessed (no local OCR binary to read orientation from)"
    try:
        import pytesseract                # type: ignore
        Image = _pillow()
        with Image.open(io.BytesIO(image_bytes)) as img:
            osd = pytesseract.image_to_osd(img, output_type=pytesseract.Output.DICT)
        angle = int(osd.get("rotate", 0)) % 360
        confidence = float(osd.get("orientation_conf", 0) or 0)
        # Below ~2.0 the detector is effectively guessing on sparse documents —
        # an invoice with little body text is exactly that case.
        if angle and confidence < 2.0:
            return 0, f"left as-is (orientation confidence {confidence:.1f} too low to act on)"
        if angle:
            return angle, f"detected by OCR orientation (confidence {confidence:.1f})"
        return 0, "already upright"
    except Exception as exc:              # noqa: BLE001 - advisory only
        logger.debug("rotation detection failed: %s", exc)
        return 0, "not assessed (orientation detection failed)"


def _apply_rotation(image_bytes: bytes, degrees: int) -> bytes:
    if degrees % 360 == 0:
        return image_bytes
    Image = _pillow()
    with Image.open(io.BytesIO(image_bytes)) as img:
        # Pillow's `rotate` is counter-clockwise; tesseract reports the clockwise
        # angle needed to right the page. `expand` keeps the corners.
        turned = img.rotate(-degrees, expand=True)
        out = io.BytesIO()
        turned.save(out, format="PNG", optimize=True)
        return out.getvalue()


# ── Downscaling ───────────────────────────────────────────────────────────────

def _shrink_to_limits(
    image_bytes: bytes,
    *,
    max_edge: int = MAX_EDGE_PX,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> tuple[bytes, str, int, int]:
    """
    Return ``(bytes, media_type, width, height)`` within both limits.

    Falls back to JPEG only when PNG cannot get under the byte cap — a photograph
    of a page compresses far better as JPEG, and at quality 85 the artefacts are
    well below the resolution OCR works at.
    """
    Image = _pillow()
    with Image.open(io.BytesIO(image_bytes)) as img:
        img = img.convert("RGB") if img.mode not in ("RGB", "L") else img
        width, height = img.size
        if max(width, height) > max_edge:
            scale = max_edge / max(width, height)
            width, height = int(width * scale), int(height * scale)
            img = img.resize((width, height), Image.LANCZOS)

        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        data = out.getvalue()
        if len(data) <= max_bytes:
            return data, PNG_MIME, width, height

        for quality in (85, 70, 55):
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=quality, optimize=True)
            data = out.getvalue()
            if len(data) <= max_bytes:
                return data, JPEG_MIME, width, height
        return data, JPEG_MIME, width, height


# ── Rendering ─────────────────────────────────────────────────────────────────

def render_pdf(
    file_bytes: bytes,
    *,
    dpi: int = DEFAULT_DPI,
    max_pages: int = MAX_PAGES,
    correct_rotation: bool = True,
    shrink: bool = True,
) -> RenderResult:
    """
    Rasterise a PDF into page images.

    Raises ``RasterisationUnavailable`` when the renderer is missing or the bytes
    cannot be opened. Per-page failures are collected as warnings so one bad page
    does not lose the rest of the document.
    """
    mod = _pymupdf()
    result = RenderResult()

    try:
        doc = mod.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:              # noqa: BLE001 - surfaced to the caller
        raise RasterisationUnavailable(f"The PDF could not be opened: {exc}") from exc

    try:
        result.page_count = doc.page_count
        if doc.page_count > max_pages:
            result.truncated = True
            result.warnings.append(
                f"The document has {doc.page_count} pages; only the first {max_pages} "
                f"were rendered. Split it if the later pages matter."
            )

        for index in range(min(doc.page_count, max_pages)):
            try:
                page = doc[index]
                pixmap = page.get_pixmap(dpi=dpi)
                data = pixmap.tobytes("png")
                width, height = pixmap.width, pixmap.height
                media_type = PNG_MIME

                degrees, basis = 0, "not assessed"
                if correct_rotation:
                    degrees, basis = detect_rotation(data)
                    if degrees:
                        data = _apply_rotation(data, degrees)

                if shrink:
                    data, media_type, width, height = _shrink_to_limits(data)

                # Stop before overshooting the request ceiling rather than
                # after: a page added past the limit is work thrown away, and
                # the caller needs to know the cut happened here, at this page
                # number, so it can tell the user where to split.
                if (
                    result.pages
                    and result.total_image_bytes + len(data) > MAX_TOTAL_IMAGE_BYTES
                ):
                    result.budget_exhausted = True
                    result.warnings.append(
                        f"Stopped after page {result.rendered}: the page images "
                        f"reached the "
                        f"{MAX_TOTAL_IMAGE_BYTES // (1024 * 1024)} MB that one "
                        f"extraction request can carry. Split the document at "
                        f"page {result.rendered + 1} and import the halves."
                    )
                    break

                result.pages.append(
                    RenderedPage(
                        page_number=index + 1,
                        image_bytes=data,
                        media_type=media_type,
                        width=width,
                        height=height,
                        dpi=dpi,
                        rotation_applied=degrees,
                        rotation_basis=basis,
                    )
                )
            except Exception as exc:      # noqa: BLE001 - keep the other pages
                logger.warning("page %d could not be rendered: %s", index + 1, exc)
                result.failed_pages.append(index + 1)
                result.warnings.append(f"Page {index + 1} could not be rendered: {exc}")
    finally:
        doc.close()

    return result


def render_image(
    file_bytes: bytes,
    *,
    correct_rotation: bool = True,
) -> RenderedPage:
    """Normalise a standalone image (HEIC included, where Pillow can read it)."""
    _pillow()
    degrees, basis = (detect_rotation(file_bytes) if correct_rotation else (0, "not assessed"))
    data = _apply_rotation(file_bytes, degrees) if degrees else file_bytes
    data, media_type, width, height = _shrink_to_limits(data)
    return RenderedPage(
        page_number=1,
        image_bytes=data,
        media_type=media_type,
        width=width,
        height=height,
        dpi=0,
        rotation_applied=degrees,
        rotation_basis=basis,
    )


# ── Provider block helpers ────────────────────────────────────────────────────

def as_vision_blocks(pages: list[RenderedPage]) -> list[dict]:
    """
    Convert rendered pages into Anthropic content blocks.

    Each image is preceded by a text label so the model can cite a page number
    and so a two-page delivery note does not read as one run-on document.
    """
    import base64

    blocks: list[dict] = []
    for page in pages:
        if len(pages) > 1:
            blocks.append({"type": "text", "text": f"--- page {page.page_number} ---"})
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": page.media_type,
                    "data": base64.standard_b64encode(page.image_bytes).decode("ascii"),
                },
            }
        )
    return blocks


def ocr_pages(pages: list[RenderedPage]) -> tuple[str, list[str]]:
    """
    Run local OCR over rendered pages. Returns ``(text, warnings)``.

    Returns empty text rather than raising when the binary is absent, so the
    caller can report "OCR unavailable" distinctly from "OCR found nothing" —
    those two need different fixes and a caller that conflates them tells the
    user to install software they already have.
    """
    warnings: list[str] = []
    if not tesseract_available():
        return "", [
            "Local OCR is unavailable: the tesseract binary is not installed or not "
            "on PATH. Page images were produced successfully, so configuring an AI "
            "vision provider will read them without needing tesseract at all."
        ]
    try:
        import pytesseract                # type: ignore
        Image = _pillow()
        chunks: list[str] = []
        for page in pages:
            with Image.open(io.BytesIO(page.image_bytes)) as img:
                chunks.append(pytesseract.image_to_string(img))
        return "\n".join(chunks), warnings
    except Exception as exc:              # noqa: BLE001 - advisory
        logger.warning("local OCR failed: %s", exc)
        return "", [f"Local OCR failed: {exc}"]


def capability_report() -> dict:
    """
    What this process can actually do to a scanned PDF, for the diagnostics
    endpoint and for the deployment checklist. Every value is observed, not
    assumed from a config flag.
    """
    raster = rasterisation_available()
    tess = tesseract_available()
    return {
        "rasterisation": raster,
        "local_ocr": tess,
        # The resolved absolute path, so a deployment that thinks it installed
        # OCR can see which binary -- if any -- the serving process found.
        "local_ocr_binary": tesseract_cmd(),
        "pillow": _has_pillow(),
        "max_pages": MAX_PAGES,
        "max_total_image_mb": MAX_TOTAL_IMAGE_BYTES // (1024 * 1024),
        "summary": _capability_summary(raster, tess),
    }


def _has_pillow() -> bool:
    try:
        _pillow()
        return True
    except RasterisationUnavailable:
        return False


def _capability_summary(raster: bool, tess: bool) -> str:
    if raster and tess:
        return "Scanned PDFs can be rendered and read locally."
    if raster:
        return (
            "Scanned PDFs can be rendered to page images, but no local OCR binary is "
            "present. An AI vision provider reads those images directly; without one, "
            "scanned documents need manual capture."
        )
    return (
        "Scanned PDFs cannot be rendered at all — PyMuPDF is missing. Install it to "
        "enable both the local OCR path and the image fallback for vision."
    )
