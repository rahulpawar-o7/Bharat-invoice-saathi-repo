"""
Client for the independent invoice reader (VIIE, Google Cloud Run) + adapter into Vyastha's extraction shape.

This module only READS an invoice. It never touches the database, drafts or stock; the result goes through the
same normalise_extraction() checks as every other reader, and the user still reviews it on the Preview page.

Environment (all optional; nothing changes until OCR_PROVIDER is set):
  OCR_PROVIDER      gemini (default) | viie | viie_then_gemini
  VIIE_URL          e.g. https://vyastha-ocr-xxxxx-el.a.run.app   (no trailing slash needed)
  VIIE_SECRET       shared secret sent as X-OCR-Secret (must equal OCR_SHARED_SECRET on the service)
  VIIE_TIMEOUT      seconds to wait for one file (default 100)
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PROVIDERS = ("gemini", "viie", "viie_then_gemini")


class OcrUnavailable(Exception):
    """The reader could not be reached or answered with an error (timeout, 5xx, bad secret, bad file)."""


def provider() -> str:
    p = (os.environ.get("OCR_PROVIDER") or "gemini").strip().lower()
    return p if p in PROVIDERS else "gemini"


def configured() -> bool:
    return bool(os.environ.get("VIIE_URL") and os.environ.get("VIIE_SECRET"))


def _post(data: bytes, mime: str, name: str) -> Dict[str, Any]:
    import requests
    url = os.environ["VIIE_URL"].rstrip("/") + "/v1/ocr/analyze"
    timeout = float(os.environ.get("VIIE_TIMEOUT") or 100)
    headers = {"X-OCR-Secret": os.environ["VIIE_SECRET"]}
    last: Optional[Exception] = None
    for attempt in (1, 2):                      # one retry: a cold Cloud Run instance often fails the first call
        try:
            r = requests.post(url, headers=headers, files={"file": (name, data, mime)}, timeout=(10, timeout))
        except requests.RequestException as exc:
            last = exc
        else:
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403):
                raise OcrUnavailable("The reader rejected the secret (check VIIE_SECRET).")
            if r.status_code == 422:
                raise OcrUnavailable("The reader could not use this file.")
            last = OcrUnavailable(f"reader answered {r.status_code}")
        if attempt == 1:
            time.sleep(3)
    raise OcrUnavailable(f"The reader is not responding ({type(last).__name__}).")


# ----------------------------------------------------------------------------------------------
# Adapter: VIIE JSON -> the dict normalise_extraction() expects (same keys the Gemini reader returns)
# ----------------------------------------------------------------------------------------------

def _d(v: Any) -> Optional[float]:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _gst_rate(it: Dict[str, Any]) -> Optional[float]:
    c, s, i = _d(it.get("cgst_rate")), _d(it.get("sgst_rate")), _d(it.get("igst_rate"))
    if i is not None:
        return i
    if c is not None and s is not None:
        return round(c + s, 4)
    return None                                   # a rate is never inferred from HSN or from amounts


ITEM_CONF = {"name": "name", "quantity": "quantity", "rate": "purchase_price", "unit": "unit", "discount": "discount_amount"}
HEAD_CONF = {"supplier.name": "supplier_name", "supplier.gstin": "supplier_gstin", "invoice.number": "invoice_number",
             "invoice.date": "purchase_date", "totals.subtotal": "subtotal", "totals.grand_total": "invoice_total",
             "totals.total_tax": "gst_total"}


def to_extraction_payload(res: Dict[str, Any]) -> Dict[str, Any]:
    sup, inv, tot = res.get("supplier") or {}, res.get("invoice") or {}, res.get("totals") or {}
    conf = res.get("confidence") or {}
    val = res.get("validation") or {}
    overall = _d(conf.get("overall")) or 0.0
    warnings: List[str] = [str(w) for w in (val.get("errors") or [])] + [str(w) for w in (val.get("warnings") or [])]
    if res.get("status") == "unsupported":
        return {"document_type": "unknown", "legibility": "poor", "items": [],
                "warnings": ["The reader could not find a product table on this file."] + warnings}

    tax = _d(tot.get("total_tax"))
    if tax is None:
        parts = [_d(tot.get(k)) for k in ("cgst", "sgst", "igst", "cess")]
        tax = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
    items = []
    for it in res.get("items") or []:
        c = it.get("confidence") or {}
        note = ""
        ev = it.get("ev") or {}
        if it.get("category") == "vehicle":
            bits = [f"{label} {ev[k]}" for k, label in (("vin", "VIN/Chassis"), ("motor_number", "Motor"),
                                                        ("battery_number", "Battery"), ("charger_number", "Charger")) if ev.get(k)]
            note = ("Vehicle. " + "; ".join(bits))[:300] if bits else "Vehicle: chassis/motor numbers not printed; add them by hand."
        items.append({
            "name": it.get("name"), "sku": it.get("material_code"), "barcode": None, "unit": it.get("unit"),
            "quantity": _d(it.get("quantity")), "purchase_price": _d(it.get("rate")),
            "discount_percent": None, "discount_amount": _d(it.get("discount")), "gst_rate": _gst_rate(it),
            "mfg_date": None, "exp_date": None, "handwritten": False, "crossed_out": False, "corrected_fields": [],
            "confidence": {ITEM_CONF[k]: v for k, v in c.items() if k in ITEM_CONF}, "note": note,
        })
    other = _d(tot.get("freight"))
    return {
        "document_type": "printed",
        "legibility": "poor" if overall < 0.6 else "fair" if overall < 0.85 else "good",
        "multiple_invoices_detected": False,
        "supplier_name": sup.get("name"), "supplier_contact": sup.get("contact") or sup.get("address"),
        "supplier_gstin": sup.get("gstin"), "invoice_number": inv.get("number"), "purchase_date": inv.get("date"),
        "subtotal": _d(tot.get("subtotal")) if tot.get("subtotal") is not None else _d(tot.get("taxable_total")),
        "discount_total": _d(tot.get("discount")), "gst_total": tax, "other_charges": other,
        "invoice_total": _d(tot.get("grand_total")),
        "header_confidence": {HEAD_CONF[k]: v for k, v in conf.items() if k in HEAD_CONF},
        "items": items, "warnings": warnings[:20],
    }


def analyze_pages_sync(pages: List[tuple]) -> Dict[str, Any]:
    """pages = [(bytes, mime), ...]. One file -> one call. Several photos -> read separately and join the rows."""
    names = {"application/pdf": "invoice.pdf", "image/png": "invoice.png", "image/webp": "invoice.webp"}
    results = [_post(d, m, names.get(m, "invoice.jpg")) for d, m in pages]
    payloads = [to_extraction_payload(r) for r in results]
    if len(payloads) == 1:
        return payloads[0]
    merged = next((p for p in payloads if p.get("items")), payloads[0])
    merged = dict(merged)
    merged["items"] = [i for p in payloads for i in p.get("items", [])]
    merged["warnings"] = list(merged.get("warnings", [])) + [
        "Several photos were read separately and joined. Check that no product row appears twice."]
    return merged
