import base64
import io
import logging
import re
import threading

import pypdfium2 as pdfium
from pypdf import PdfReader

logger = logging.getLogger(__name__)

# Page images sent to the model alongside the text. Quote headers, footers and
# line items sit on the first pages; later pages are usually terms and
# conditions, so capping keeps cost and latency bounded on long PDFs.
MAX_IMAGE_PAGES = 3
RENDER_SCALE = 1.5  # ~108 dpi: small footer print stays legible
JPEG_QUALITY = 80

# PDFium is not thread-safe, not even across separate documents, and FastAPI
# runs rendering in a thread pool. Rendering takes well under a second, so
# serialising it costs little.
_PDFIUM_LOCK = threading.Lock()


def render_pages(pdf_bytes: bytes, max_pages: int = MAX_IMAGE_PAGES) -> list[str]:
    """Render the first pages of a PDF as base64-encoded JPEGs.

    Returns an empty list if the PDF cannot be rendered; extraction then falls
    back to text only.
    """
    with _PDFIUM_LOCK:
        return _render_pages(pdf_bytes, max_pages)


def _render_pages(pdf_bytes: bytes, max_pages: int) -> list[str]:
    try:
        document = pdfium.PdfDocument(pdf_bytes)
    except Exception:  # noqa: BLE001 — a render failure must not block extraction
        logger.warning("Could not open PDF for rendering; extracting from text only")
        return []
    images: list[str] = []
    try:
        for index in range(min(len(document), max_pages)):
            bitmap = document[index].render(scale=RENDER_SCALE)
            buffer = io.BytesIO()
            bitmap.to_pil().convert("RGB").save(buffer, "JPEG", quality=JPEG_QUALITY)
            images.append(base64.b64encode(buffer.getvalue()).decode("ascii"))
    except Exception:  # noqa: BLE001
        logger.warning("Rendering a PDF page failed; using the pages rendered so far")
    finally:
        document.close()
    return images


def _clean(text: str) -> str:
    """Drop trailing whitespace and runs of blank lines; keep column alignment."""
    lines = [line.rstrip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def extract_text(pdf_bytes: bytes) -> str:
    """Extract the text from a vendor-offer PDF.

    Uses pypdf's layout mode, which keeps each table row on one line with its
    columns aligned (Qty / Unit / Unit Price / Total). The default mode emits
    text in content-stream order, which scrambles quote tables: position
    numbers end up next to quantities and header labels get separated from
    their values. Falls back to the default mode for any page layout mode
    cannot handle.
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages: list[str] = []
    for page in reader.pages:
        try:
            text = page.extract_text(extraction_mode="layout") or ""
        except Exception:  # noqa: BLE001 — layout mode is stricter about odd PDFs
            logger.warning("Layout extraction failed for a page; using plain mode")
            text = ""
        if not text.strip():
            text = page.extract_text() or ""
        pages.append(_clean(text))
    return "\n\n".join(pages)
