"""
OCR Analyzer
------------
Extracts text and images from:
- Images: JPEG, PNG, WebP, AVIF, HEIC
- Documents: PDF (text layer + embedded images)

Engine configurable via OCR_ENGINE env var: easyocr (default) | tesseract
"""
from __future__ import annotations
import base64, io, logging, os, time, warnings
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram, make_asgi_app
from pydantic import BaseModel

from image_utils import decode_image, ImageError, SUPPORTED_FORMATS

warnings.filterwarnings("ignore")

log = logging.getLogger("ocr-analyzer")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

OCR_ENGINE    = os.getenv("OCR_ENGINE",    "easyocr")
OCR_LANG      = os.getenv("OCR_LANG",      "en")
MODEL_NAME    = os.getenv("MODEL_NAME",    "ocr")
MODEL_VERSION = os.getenv("MODEL_VERSION", "1")
ANALYZER_ID   = "ocr-analyzer"

SUPPORTED_DOC_FORMATS = {"pdf"}

# ── Engine loader ─────────────────────────────────────────────────────────────

def _load_tesseract():
    import pytesseract
    log.info(f"Tesseract OCR ready (lang={OCR_LANG})")
    return {"engine": "tesseract", "pytesseract": pytesseract}


def _load_easyocr():
    import easyocr
    langs  = OCR_LANG.split("+")
    reader = easyocr.Reader(langs, gpu=False)
    log.info(f"EasyOCR ready (langs={langs})")
    return {"engine": "easyocr", "reader": reader}


ENGINES = {"tesseract": _load_tesseract, "easyocr": _load_easyocr}

if OCR_ENGINE not in ENGINES:
    raise RuntimeError(f"Unknown OCR_ENGINE={OCR_ENGINE}. Available: {list(ENGINES)}")

log.info(f"Loading OCR engine: {OCR_ENGINE}")
_engine = ENGINES[OCR_ENGINE]()
log.info(f"OCR engine ready")


# ── Image OCR ─────────────────────────────────────────────────────────────────

def ocr_image(img, image_bytes: bytes) -> str:
    if OCR_ENGINE == "tesseract":
        from PIL import ImageEnhance, ImageFilter
        pytesseract = _engine["pytesseract"]
        img = img.convert("L")
        img = ImageEnhance.Contrast(img).enhance(2.0)
        img = img.filter(ImageFilter.SHARPEN)
        if img.width < 1000:
            scale = 1000 / img.width
            img = img.resize((int(img.width * scale), int(img.height * scale)))
        return pytesseract.image_to_string(img, lang=OCR_LANG, config="--psm 3").strip()

    if OCR_ENGINE == "easyocr":
        reader  = _engine["reader"]
        results = reader.readtext(image_bytes, detail=0)
        return " ".join(results).strip()

    return ""


# ── PDF processing ────────────────────────────────────────────────────────────

def process_pdf(pdf_bytes: bytes) -> tuple[str, list[bytes]]:
    """
    Extract text and page images from PDF.
    Returns (extracted_text, list_of_page_image_bytes).
    """
    import fitz  # pymupdf

    doc        = fitz.open(stream=pdf_bytes, filetype="pdf")
    text_parts = []
    page_images = []

    for page_num, page in enumerate(doc):
        # Extract text layer
        page_text = page.get_text().strip()
        if page_text:
            text_parts.append(page_text)

        # Extract embedded images separately
        img_list = page.get_images(full=True)
        if img_list:
            for img_ref in img_list:
                try:
                    xref      = img_ref[0]
                    base_img  = doc.extract_image(xref)
                    img_bytes = base_img["image"]
                    # Add to page_images for visual analysis
                    page_images.append(img_bytes)
                    # Also run OCR on embedded images
                    from PIL import Image
                    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
                    img_text = ocr_image(img, img_bytes)
                    if img_text:
                        text_parts.append(img_text)
                except Exception as e:
                    log.debug(f"Could not extract image from page {page_num}: {e}")
        else:
            # No embedded images — render full page for visual analysis
            mat = fitz.Matrix(3.0, 3.0)
            pix = page.get_pixmap(matrix=mat)
            page_images.append(pix.tobytes("jpeg"))

    doc.close()
    return "\n".join(text_parts), page_images


# ── Metrics ───────────────────────────────────────────────────────────────────

REQ_TOTAL      = Counter("ocr_requests_total",            "Requests",
                         ["engine", "content_type", "type", "pipeline"])
REQ_LAT        = Histogram("ocr_request_dur_s",           "Latency",
                         ["engine", "type", "pipeline"])
OCR_TEXT_FOUND = Counter("cmpe_ocr_text_found_total",     "OCR found text",
                         ["type", "pipeline"])
OCR_TEXT_MISS  = Counter("cmpe_ocr_text_not_found_total", "OCR found no text",
                         ["type", "pipeline"])
PDF_PAGES      = Counter("cmpe_pdf_pages_total",          "PDF pages processed",
                         ["type", "pipeline"])

# ── API ───────────────────────────────────────────────────────────────────────

app = FastAPI(title=f"OCR Analyzer [{OCR_ENGINE}]")
app.mount("/metrics", make_asgi_app())


class AnalyzeRequest(BaseModel):
    image:      str | None = None   # base64 image
    pdf:        str | None = None   # base64 PDF
    request_id: str | None = None


class AnalyzeResponse(BaseModel):
    request_id:       str | None
    model:            str
    version:          str
    signals:          dict[str, float]
    extracted_text:   str
    extracted_images: list[str] = []  # base64 images extracted from PDF
    latency_ms:       float


@app.get("/health")
def health():
    return {
        "status":                "ok",
        "service":               "ocr-analyzer",
        "engine":                OCR_ENGINE,
        "lang":                  OCR_LANG,
        "supported_image_formats": sorted(SUPPORTED_FORMATS),
        "supported_doc_formats": sorted(SUPPORTED_DOC_FORMATS),
    }


@app.post("/analyze")
def analyze(req: AnalyzeRequest, request: Request):
    req_type = request.headers.get("X-Cmpe-Type",     "unknown")
    pipeline = request.headers.get("X-Cmpe-Pipeline", "unknown")

    t0 = time.perf_counter()

    # ── PDF ──────────────────────────────────────────────────────────────────
    if req.pdf is not None:
        REQ_TOTAL.labels(engine=OCR_ENGINE, content_type="pdf",
                         type=req_type, pipeline=pipeline).inc()
        try:
            pdf_b64   = req.pdf.strip().replace("\n", "").replace(" ", "")
            pdf_bytes = base64.b64decode(pdf_b64)
        except Exception:
            return JSONResponse(status_code=422, content={
                "error":      "invalid_base64",
                "message":    "Invalid base64 encoding for PDF",
                "request_id": req.request_id,
            })

        try:
            text, page_images = process_pdf(pdf_bytes)
            PDF_PAGES.labels(type=req_type, pipeline=pipeline).inc(len(page_images))
        except Exception as e:
            log.error(f"[{req.request_id}] PDF processing failed: {e}")
            return JSONResponse(status_code=422, content={
                "error":      "pdf_processing_failed",
                "message":    f"Could not process PDF: {e}",
                "request_id": req.request_id,
            })

        has_text = 1.0 if text.strip() else 0.0
        if text.strip():
            OCR_TEXT_FOUND.labels(type=req_type, pipeline=pipeline).inc()
        else:
            OCR_TEXT_MISS.labels(type=req_type, pipeline=pipeline).inc()

        lat = (time.perf_counter() - t0) * 1000
        REQ_LAT.labels(engine=OCR_ENGINE, type=req_type, pipeline=pipeline).observe(lat / 1000)
        log.info(f"[{req.request_id}] PDF pages={len(page_images)} text={len(text)} chars {lat:.0f}ms")

        return AnalyzeResponse(
            request_id=req.request_id,
            model=MODEL_NAME,
            version=MODEL_VERSION,
            signals={"extracted_text": has_text},
            extracted_text=text,
            extracted_images=[base64.b64encode(p).decode() for p in page_images],
            latency_ms=round(lat, 2),
        )

    # ── Image ─────────────────────────────────────────────────────────────────
    if req.image is not None:
        REQ_TOTAL.labels(engine=OCR_ENGINE, content_type="image",
                         type=req_type, pipeline=pipeline).inc()
        try:
            img, fmt = decode_image(req.image, ANALYZER_ID)
            image_bytes = base64.b64decode(
                req.image.split(",", 1)[-1].strip().replace("\n", "").replace(" ", "")
            )
        except ImageError as e:
            log.warning(f"[{req.request_id}] {e.error_code}: {e.message}")
            return JSONResponse(status_code=422, content={
                "error":      e.error_code,
                "message":    e.message,
                "request_id": req.request_id,
            })

        text     = ocr_image(img, image_bytes)
        has_text = 1.0 if text else 0.0

        if text:
            OCR_TEXT_FOUND.labels(type=req_type, pipeline=pipeline).inc()
        else:
            OCR_TEXT_MISS.labels(type=req_type, pipeline=pipeline).inc()

        lat = (time.perf_counter() - t0) * 1000
        REQ_LAT.labels(engine=OCR_ENGINE, type=req_type, pipeline=pipeline).observe(lat / 1000)
        log.info(f"[{req.request_id}] OCR fmt={fmt} extracted {len(text)} chars in {lat:.0f}ms")

        return AnalyzeResponse(
            request_id=req.request_id,
            model=MODEL_NAME,
            version=MODEL_VERSION,
            signals={"extracted_text": has_text},
            extracted_text=text,
            latency_ms=round(lat, 2),
        )

    return JSONResponse(status_code=422, content={
        "error":      "missing_content",
        "message":    "Either 'image' or 'pdf' field is required",
        "request_id": req.request_id,
    })
