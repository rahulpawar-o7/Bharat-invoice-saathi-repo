"""
Optional AI analysis of a wholesaler's PURCHASE invoice (printed, handwritten or mixed).

Uses the Gemini API that Vyastha already integrates for "Ask Vyastha"
(GEMINI_API_KEY in backend/.env). No new credential or vendor is introduced.
Optional: GEMINI_INVOICE_MODEL (falls back to GEMINI_MODEL, then gemini-3.8-flash).
If the configured model does not exist for the API ("404 NOT_FOUND ... is not found for API version"), the next
model in FALLBACK_MODELS is tried and the one that worked is remembered, so a wrong model name in the server
settings no longer stops every invoice from being read.
A stronger / vision-capable model reads handwriting better; it is a cost/quality choice.

Analysis NEVER saves anything. It returns a structure the user reviews on the
Preview page; only an explicit save creates Draft rows.

Honesty rules enforced in code (not just in the prompt):
  * unreadable -> None (never a default, never a calculation);
  * a field is flagged "needs review" when the model reports low/unreadable
    confidence, when a handwritten value is not reported as high confidence, when a
    value was overwritten/corrected, when it could not be parsed, or when the whole
    document is reported as poorly legible;
  * model confidence is a hint for the reviewer, never proof that a value is right;
  * crossed-out lines are not turned into products (they are reported as skipped).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from lib import gemini_models
from lib import units as _units

logger = logging.getLogger(__name__)

SUPPORTED_MIME = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
    "image/webp": "webp", "application/pdf": "pdf",
}
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_EXTRACTED_LINES = 300

ITEM_FIELDS = ("name", "sku", "barcode", "unit", "quantity", "purchase_price",
               "discount_percent", "discount_amount", "gst_rate", "mfg_date", "exp_date")
HEADER_FIELDS = ("supplier_name", "supplier_contact", "supplier_gstin", "invoice_number", "purchase_date",
                 "subtotal", "discount_total", "gst_total", "other_charges", "invoice_total")
HEADER_NUMERIC = ("subtotal", "discount_total", "gst_total", "other_charges", "invoice_total")
MAX_PAGES = 10
NUMERIC_ITEM_FIELDS = {"quantity", "purchase_price", "discount_percent", "discount_amount", "gst_rate"}
DATE_ITEM_FIELDS = {"mfg_date", "exp_date"}

PROMPT = """You are reading a wholesaler's PURCHASE invoice (goods bought by a shop).
The invoice may be PRINTED, HANDWRITTEN, or a MIX (e.g. a printed form filled in by hand).
Return ONLY a JSON object, no markdown, with this shape:
{
  "document_type": "printed"|"handwritten"|"mixed"|"unknown",
  "legibility": "good"|"fair"|"poor",
  "multiple_invoices_detected": boolean (true if the files clearly belong to DIFFERENT invoices: different invoice
                               numbers, suppliers or dates; false for pages/photos of one invoice),
  "supplier_name": string|null, "supplier_contact": string|null (phone/email/address as written),
  "supplier_gstin": string|null (15 characters, only if printed or written), "invoice_number": string|null,
  "purchase_date": "YYYY-MM-DD"|null, "subtotal": number|null (before invoice-level discount and GST),
  "discount_total": number|null (a discount on the WHOLE invoice, not per line), "gst_total": number|null,
  "other_charges": number|null (freight, packing, round-off as a positive amount), "invoice_total": number|null,
  "header_confidence": {"<each header field above>": C},
  "items": [
    {"name": string|null, "sku": string|null, "barcode": string|null, "unit": string|null,
     "quantity": number|null, "purchase_price": number|null,
     "discount_percent": number|null, "discount_amount": number|null, "gst_rate": number|null,
     "mfg_date": "YYYY-MM-DD"|null, "exp_date": "YYYY-MM-DD"|null,
     "handwritten": boolean,
     "crossed_out": boolean,
     "corrected_fields": [field names whose value was overwritten or corrected by hand],
     "confidence": {"<field>": C, ...for every field you filled in or could not read},
     "note": string|null}
  ],
  "warnings": [short strings about anything the reader should double-check]
}
C is one of "high", "medium", "low", "unreadable".
The input may be several pages or several photos of ONE invoice; read them together as one document and list
each product once.
Rules:
- Copy only what is actually written or printed. Never guess, infer, complete or calculate a value.
- If a value cannot be read, use null and set its confidence to "unreadable". If you can read it
  but are unsure (messy handwriting, smudges, ambiguous digits such as 1/7 or 0/6), give your best
  reading and set confidence to "low".
- Handwritten corrections: if a number or word was overwritten, use the FINAL value if it is clear,
  list the field in corrected_fields and use confidence "low" or "medium". If you cannot tell which
  value is final, use null and "unreadable".
- Lines that are crossed out or struck through: set crossed_out true (keep name if readable).
- purchase_price is the per-unit price paid by the buyer. Never output selling prices.
- discount_percent only if shown as a percentage; discount_amount only if shown as an amount.
- gst_rate is the tax percentage shown for that line, if any. Do not compute it.
- Dates must be YYYY-MM-DD; if the date is ambiguous or partial, use null."""


class ExtractionUnavailable(Exception):
    pass


class ModelUnavailable(ExtractionUnavailable):
    """The API key works but none of the candidate models exists for it (wrong GEMINI_*MODEL value)."""


class ModelBusy(ExtractionUnavailable):
    """Gemini is overloaded or too slow right now (503 / timeouts), also after a retry and the other models."""


# Same model list and retry / timeout rules as Ask Vyastha (lib/gemini_models.py).
FALLBACK_MODELS = gemini_models.PREFERRED_MODELS


def candidate_models() -> List[str]:
    """Configured model first (GEMINI_INVOICE_MODEL, then GEMINI_MODEL), then the preferred list, no duplicates."""
    return gemini_models.candidate_models(os.environ.get("GEMINI_INVOICE_MODEL") or os.environ.get("GEMINI_MODEL") or "", purpose="invoice")


_is_model_not_found = gemini_models.is_model_not_found


def extraction_available() -> bool:
    from lib import ocr_client
    if ocr_client.provider() != "gemini" and ocr_client.configured():
        return True
    return bool(os.environ.get("GEMINI_API_KEY"))


# ---------------------------------------------------------------------------
# Value cleaning
# ---------------------------------------------------------------------------

def _num(value: Any):
    try:
        if value is None or value == "" or isinstance(value, bool):
            return None
        n = float(str(value).replace(",", "").replace("₹", "").strip())
        return n if n >= 0 and n == n and n not in (float("inf"),) else None
    except (TypeError, ValueError):
        return None


def _date(value: Any):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        from datetime import datetime
        try:
            datetime.strptime(value.strip(), "%Y-%m-%d")
            return value.strip()
        except ValueError:
            return None
    return None


def _text(value: Any) -> str:
    return str(value).strip() if value not in (None, "null") else ""


def _present(value: Any) -> bool:
    return value is not None and str(value).strip() not in ("", "null")


def _conf(value: Any) -> str:
    """Normalise a model-reported confidence to high|medium|low|unreadable."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "high" if value >= 0.85 else "medium" if value >= 0.6 else "low"
    v = str(value or "").strip().lower()
    return v if v in ("high", "medium", "low", "unreadable") else ""


def _clean_value(field: str, raw: Any):
    if field in NUMERIC_ITEM_FIELDS or field in HEADER_NUMERIC:
        return _num(raw)
    if field == "supplier_gstin":
        return _text(raw).upper().replace(" ", "")
    if field in DATE_ITEM_FIELDS or field == "purchase_date":
        return _date(raw)
    return _text(raw)


def _needs_review(field: str, raw: Any, value: Any, conf: str, *, handwritten: bool,
                  corrected: bool, poor: bool, unit: Any = "pc") -> bool:
    got_raw = _present(raw)
    empty = value is None or value == ""
    if got_raw and empty:
        return True                      # something was written but is not a usable value
    if not got_raw:
        return conf == "unreadable"      # absent / defaulted by us is fine; unreadable is not
    if conf in ("low", "unreadable"):
        return True
    if corrected or poor:
        return True
    if handwritten and conf != "high":
        return True                      # handwriting is verified unless clearly legible
    if field == "quantity" and isinstance(value, float) and _units.quantity_problem(value, unit):
        return True                      # fractional for a whole-number unit, or more than 3 decimals
    return False


# ---------------------------------------------------------------------------
# Normalisation of the model's JSON
# ---------------------------------------------------------------------------

def normalise_extraction(payload: Any) -> Dict[str, Any]:
    """Turn raw model JSON into header + product rows + review information."""
    if not isinstance(payload, dict):
        raise ValueError("Extraction result is not an object")

    doc_type = _text(payload.get("document_type")).lower()
    doc_type = doc_type if doc_type in ("printed", "handwritten", "mixed") else "unknown"
    legibility = _text(payload.get("legibility")).lower()
    legibility = legibility if legibility in ("good", "fair", "poor") else "fair"
    poor = legibility == "poor"

    warnings = [str(w).strip()[:300] for w in (payload.get("warnings") or []) if _present(w)][:20]
    multiple = payload.get("multiple_invoices_detected") is True
    if multiple:
        warnings.insert(0, "These files look like DIFFERENT invoices. Upload each invoice separately so their products "
                           "are never mixed into one purchase.")
    if poor:
        warnings.append("The invoice is hard to read. Every extracted value is marked for review.")

    items: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for raw in (payload.get("items") or [])[:MAX_EXTRACTED_LINES]:
        if not isinstance(raw, dict):
            continue
        label = _text(raw.get("name"))
        if raw.get("crossed_out") is True:
            skipped.append({"name": label or "(unreadable line)", "reason": "crossed out on the invoice"})
            continue
        # A row with nothing at all in it is noise; a row with ANY content is kept so
        # that the user can see it (an unreadable name must not silently drop a line).
        if not any(_present(raw.get(f)) for f in ITEM_FIELDS):
            continue

        handwritten = raw.get("handwritten") is True or doc_type == "handwritten"
        corrected = {str(f) for f in (raw.get("corrected_fields") or []) if isinstance(f, str)}
        conf_in = raw.get("confidence") if isinstance(raw.get("confidence"), dict) else {}

        row: Dict[str, Any] = {}
        confidence: Dict[str, str] = {}
        review: List[str] = []
        for field in ITEM_FIELDS:
            value = _clean_value(field, raw.get(field))
            if field == "unit" and value == "":
                value = "pc" if not _present(raw.get("unit")) else value
            if field == "discount_percent" and value is not None and value > 100:
                value = None
                review.append(field)
            row[field] = value
            conf = _conf(conf_in.get(field)) or ("low" if handwritten else "medium")
            confidence[field] = conf
            if _needs_review(field, raw.get(field), value, conf, handwritten=handwritten,
                             corrected=field in corrected, poor=poor, unit=row.get("unit")) and field not in review:
                review.append(field)
        # name / quantity / price are required to save, so a hole there is always shown
        for must in ("name", "quantity", "purchase_price"):
            if row[must] in (None, "") and must not in review:
                review.append(must)
        row.update({
            "handwritten": handwritten,
            "corrected_fields": sorted(corrected & set(ITEM_FIELDS)),
            "confidence": confidence,
            "review_fields": [f for f in ITEM_FIELDS if f in review],
            "note": _text(raw.get("note"))[:300],
        })
        items.append(row)

    header: Dict[str, Any] = {}
    header_conf_in = payload.get("header_confidence") if isinstance(payload.get("header_confidence"), dict) else {}
    header_review: List[str] = []
    for field in HEADER_FIELDS:
        value = _clean_value(field, payload.get(field))
        header[field] = value
        conf = _conf(header_conf_in.get(field)) or "medium"
        if field == "supplier_gstin" and value:
            from lib.purchase_insights import is_valid_gstin
            if not is_valid_gstin(value):
                header_review.append(field)          # a GSTIN that is not 15 valid characters is never trusted
                continue
        if _needs_review(field, payload.get(field), value, conf,
                         handwritten=doc_type in ("handwritten", "mixed"), corrected=False, poor=poor):
            header_review.append(field)

    return {
        "header": header, "header_review": header_review, "items": items,
        "document_type": doc_type, "legibility": legibility,
        "warnings": warnings, "skipped": skipped, "multiple_invoices_detected": multiple,
    }


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

def _call_gemini(pages: List[tuple]) -> str:
    try:
        from google import genai
        from google.genai import types
    except Exception as exc:  # SDK missing
        raise ExtractionUnavailable("google-genai is not installed") from exc
    client = gemini_models.build_client(genai, types, os.environ["GEMINI_API_KEY"])
    contents = [*(types.Part.from_bytes(data=d, mime_type=("image/jpeg" if m == "image/jpg" else m)) for d, m in pages), PROMPT]
    config = types.GenerateContentConfig(response_mime_type="application/json", temperature=0)
    configured = [os.environ.get("GEMINI_INVOICE_MODEL") or os.environ.get("GEMINI_MODEL") or ""]
    try:
        response = gemini_models.generate_sync(client, purpose="invoice", configured=configured, contents=contents, config=config)
    except gemini_models.ModelUnavailable as exc:
        raise ModelUnavailable(str(exc) + ". Set GEMINI_INVOICE_MODEL to a model your API key can use.") from exc
    except gemini_models.ModelBusy as exc:
        raise ModelBusy(str(exc)) from exc
    return response.text or ""


async def extract_invoice(data: bytes, mime: str) -> Dict[str, Any]:
    return await extract_invoice_pages([(data, mime)])


async def extract_invoice_pages(pages: List[tuple]) -> Dict[str, Any]:
    """Analyse one invoice made of 1..MAX_PAGES files (a multi-page PDF counts as one file; several photos
    are sent together). Raises ExtractionUnavailable when no AI is configured."""
    if not extraction_available():
        raise ExtractionUnavailable("GEMINI_API_KEY is not configured")
    if not pages or len(pages) > MAX_PAGES:
        raise ValueError(f"Send between 1 and {MAX_PAGES} files per invoice")
    # Independent reader (VIIE). OCR_PROVIDER=gemini (the default) never reaches this block.
    from lib import ocr_client
    mode = ocr_client.provider()
    if mode != "gemini" and ocr_client.configured():
        try:
            payload = await asyncio.to_thread(ocr_client.analyze_pages_sync, pages)
            if payload.get("items") or mode == "viie" or not os.environ.get("GEMINI_API_KEY"):
                return normalise_extraction(payload)
            logger.info("VIIE found no product rows; trying Gemini")
        except ocr_client.OcrUnavailable as exc:
            logger.warning("VIIE unavailable: %s", exc)
            if mode == "viie" or not os.environ.get("GEMINI_API_KEY"):
                raise ModelBusy(str(exc)) from exc
    if not os.environ.get("GEMINI_API_KEY"):
        raise ExtractionUnavailable("GEMINI_API_KEY is not configured")
    text = await asyncio.to_thread(_call_gemini, pages)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    return normalise_extraction(json.loads(text))
