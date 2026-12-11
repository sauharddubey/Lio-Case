from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool

from app.core.deps import get_current_user
from app.schemas.extraction import PdfParseResponse
from app.services.pdf import extract_text

router = APIRouter(prefix="/pdf", tags=["pdf"])

MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB, matches the upload UI's stated limit


def is_pdf_upload(file: UploadFile) -> bool:
    """Accept PDFs by content type or by file extension (any case).

    Browsers report an empty or generic type for some files (e.g. "Quote.Pdf"),
    so the extension is checked as well.
    """
    if file.content_type in ("application/pdf", "application/x-pdf"):
        return True
    return (file.filename or "").lower().endswith(".pdf")


@router.post("/parse", response_model=PdfParseResponse, dependencies=[Depends(get_current_user)])
async def parse_pdf(file: UploadFile) -> PdfParseResponse:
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

    try:
        # CPU-bound: keep it off the event loop.
        text = await run_in_threadpool(extract_text, pdf_bytes)
    except Exception:  # noqa: BLE001 — mirror the original catch-all
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Failed to parse PDF",
        )

    return PdfParseResponse(text=text)
