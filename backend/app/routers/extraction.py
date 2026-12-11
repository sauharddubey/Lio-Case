import logging

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.db.session import get_db
from app.routers.pdf import MAX_PDF_BYTES, is_pdf_upload
from app.schemas.extraction import ExtractionRequest, ExtractionResponse
from app.services.extraction import extract_vendor_data
from app.services.pdf import extract_text, render_pages

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/extraction", tags=["extraction"])


@router.post("", response_model=ExtractionResponse, response_model_by_alias=True,
             dependencies=[Depends(get_current_user)])
def extract(payload: ExtractionRequest, db: Session = Depends(get_db)) -> ExtractionResponse:
    """Extract structured vendor data from PDF text via OpenAI.

    Returns ``{success, data?, error?, missingFields?, warnings?}`` — errors are
    part of the payload, not HTTP errors, so the UI can show partial-extraction
    warnings.
    """
    return extract_vendor_data(payload.text, db)


@router.post("/pdf", response_model=ExtractionResponse, response_model_by_alias=True,
             dependencies=[Depends(get_current_user)])
async def extract_pdf(file: UploadFile, db: Session = Depends(get_db)) -> ExtractionResponse:
    """Extract structured vendor data from an uploaded PDF.

    Tiered: extracts from the PDF's text first and only renders the pages and
    sends them as images when the text-only result fails a plausibility check
    (e.g. a legal name / tax ID printed only in an image footer). Same response
    envelope as ``POST /extraction``, plus ``extractionMode``.
    """
    if not is_pdf_upload(file):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Please upload a PDF file"
        )
    pdf_bytes = await file.read()
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="PDF exceeds the 10MB limit",
        )

    # Text extraction is best-effort: a scanned PDF has no text layer and goes
    # straight to the page images.
    try:
        text = await run_in_threadpool(extract_text, pdf_bytes)
    except Exception:  # noqa: BLE001
        logger.warning("Text extraction failed; continuing with page images", exc_info=True)
        text = ""

    # Pages are rendered lazily — only if the text-only step needs escalation.
    return await run_in_threadpool(
        extract_vendor_data, text, db, lambda: render_pages(pdf_bytes)
    )
