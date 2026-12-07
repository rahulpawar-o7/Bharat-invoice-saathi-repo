"""
Purchase invoice -> Draft Inventory -> explicit verification.

Business rule (non-negotiable): nothing becomes active stock until the user
explicitly selects that line and confirms verification.

Data model (all collections are scoped by ``user_id`` = business data owner):

  purchases           one row per supplier invoice (header + original file ref)
  purchase_files      raw bytes of the uploaded invoice (kept out of `purchases`)
  purchase_lines      the Draft Inventory. status: DRAFT | VERIFYING | ACTIVE | REJECTED
  product_batches     one row per verified purchase line (qty + MFG/EXP + source invoice)
  inventory_transactions   existing ledger; verified lines add one ``IN_PURCHASE`` row
  products            existing ACTIVE inventory. Drafts are NEVER stored here, so
                      billing, low-stock alerts, analytics and AI keep seeing only
                      verified products and draft quantities are never counted.

Stock safety:
  * Each line is claimed atomically (DRAFT -> VERIFYING) so repeated or
    concurrent clicks cannot apply the same line twice.
  * A unique index on ``inventory_transactions.purchase_line_id`` and on
    ``product_batches.purchase_line_id`` is a second, database-level guard.
  * Everything is validated before the first write; if a write fails midway,
    an undo journal reverses every change and the lines return to DRAFT.

This module only needs an object exposing the Motor collection API, so it is
unit-tested with an in-memory fake (see tests/fake_db.py).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

DRAFT = "DRAFT"
VERIFYING = "VERIFYING"
ACTIVE = "ACTIVE"
REJECTED = "REJECTED"

MAX_VERIFY_BATCH = 500
STALE_VERIFYING_AFTER = timedelta(minutes=5)
# Two logical states besides the legacy `status` (DRAFT / VERIFYING / ACTIVE / REJECTED):
#   verification_status: PENDING -> APPROVED        (set only by an explicit, confirmed verification)
#   inventory_status:    NOT_ADDED -> ACTIVE        (set only once stock has really been created/updated)
# Verification and stock activation stay ONE atomic action; the two fields make "approved" and "in inventory"
# separately visible and auditable, and a failure leaves both at PENDING / NOT_ADDED.
PENDING, APPROVED, NOT_ADDED = "PENDING", "APPROVED", "NOT_ADDED"

# Fields the user may edit on a draft line.
EDITABLE_FIELDS = {
    "name", "sku", "barcode", "category", "unit", "quantity", "purchase_price",
    "gst_rate", "selling_price", "mfg_date", "exp_date", "image",
    "matched_product_id", "description", "discount_percent", "discount_amount",
    "min_stock_level", "update_selling_price",
}
NUMERIC_FIELDS = {"quantity", "purchase_price", "gst_rate", "selling_price",
                  "discount_percent", "discount_amount", "min_stock_level"}
BOOL_FIELDS = {"update_selling_price"}     # explicit approval to overwrite an EXISTING product's selling price
# Fields the analysis can flag "Needs Review". A flag is cleared only by the user
# (editing the value or explicitly confirming it); it blocks verification until then.
REVIEWABLE_FIELDS = {
    "name", "sku", "barcode", "unit", "quantity", "purchase_price", "discount_percent",
    "discount_amount", "gst_rate", "mfg_date", "exp_date",
}
MAX_SAVE_ITEMS = 300
EXTRACTION_STATUSES = {"MANUAL", "EXTRACTED", "FAILED"}
DATE_FIELDS = {"mfg_date", "exp_date"}
# ~180 KB of image as a data URL. The UI compresses to 150 KB; the cap is low on purpose
# because the image is stored on the product and GET /products returns every product.
MAX_IMAGE_CHARS = 250_000


class PurchaseError(Exception):
    """Base error carrying an HTTP-style status code."""

    status_code = 400

    def __init__(self, message: str, status_code: Optional[int] = None, extra: Any = None):
        super().__init__(message)
        self.message = message
        if status_code:
            self.status_code = status_code
        self.extra = extra


class DuplicateInvoiceError(PurchaseError):
    status_code = 409


class LineValidationError(PurchaseError):
    status_code = 422


class VerificationFailed(PurchaseError):
    status_code = 500


from decimal import Decimal  # noqa: E402
from lib import units as _units  # noqa: E402
from lib import purchase_insights as _ins  # noqa: E402  (no circular import: insights never imports this module)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return str(uuid.uuid4())


def _is_duplicate_key(exc: Exception) -> bool:
    return exc.__class__.__name__ == "DuplicateKeyError"


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def invoice_key(supplier_name: str, invoice_number: str) -> Optional[str]:
    """Duplicate-detection key. None when there is no invoice number to compare."""
    number = _norm(invoice_number)
    if not number:
        return None
    return f"{_norm(supplier_name)}|{number}"


def sha256_pages(pages: List[bytes]) -> str:
    """One hash for an invoice made of several files. A single file hashes exactly as before."""
    if len(pages) == 1:
        return sha256_hex(pages[0])
    import hashlib
    return hashlib.sha256("|".join(sha256_hex(p) for p in pages).encode()).hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Field cleaning
# ---------------------------------------------------------------------------

def _to_number(value: Any, field: str) -> Optional[float]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        raise LineValidationError(f"{field} must be a number")
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        raise LineValidationError(f"{field} must be zero or greater")
    return number


def _to_date(value: Any, field: str) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    text = str(value).strip()[:10]
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise LineValidationError(f"{field} must be a date in YYYY-MM-DD format")
    return text


def clean_line_fields(raw: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    """Validate/normalise user- or OCR-supplied fields. Never invents values:
    absent optional fields stay None / empty."""
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        if key not in EDITABLE_FIELDS:
            continue
        if key in NUMERIC_FIELDS:
            out[key] = _to_number(value, key)
            if key == "discount_percent" and out[key] is not None and out[key] > 100:
                raise LineValidationError("discount_percent cannot be more than 100")
            if key == "quantity" and out[key] is not None and _units.quantity_problem(out[key], "kg") \
                    and "decimal places" in _units.quantity_problem(out[key], "kg"):
                raise LineValidationError("quantity can have at most 3 decimal places")
            if key == "min_stock_level" and out[key] is not None and (out[key] < 0 or out[key] != int(out[key])):
                raise LineValidationError("min_stock_level must be a whole number, 0 or more")
            if key == "selling_price" and out[key] is not None:
                # POS refuses any price with more than 2 decimals, so never store one.
                if round(out[key], 2) != out[key]:
                    raise LineValidationError("selling_price cannot have more than 2 decimal places")
        elif key in DATE_FIELDS:
            out[key] = _to_date(value, key)
        elif key in BOOL_FIELDS:
            out[key] = value is True or str(value).lower() in ("true", "1", "yes")
        elif key == "image":
            if value and len(str(value)) > MAX_IMAGE_CHARS:
                raise LineValidationError("Product image is too large (max ~180 KB)")
            out[key] = value or None
        else:
            out[key] = (str(value).strip() if value is not None else "")
    if out.get("mfg_date") and out.get("exp_date") and out["exp_date"] < out["mfg_date"]:
        raise LineValidationError("Expiry date cannot be before the manufacturing date")
    if not partial:
        for key in EDITABLE_FIELDS:
            if key in NUMERIC_FIELDS or key in DATE_FIELDS or key == "image":
                out.setdefault(key, None)
            elif key in BOOL_FIELDS:
                out.setdefault(key, False)
            else:
                out.setdefault(key, "")
    return out


def extraction_meta(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Review information that came with an analysed row. Never user-editable directly."""
    flags = raw.get("review_fields") or []
    conf = raw.get("confidence") if isinstance(raw.get("confidence"), dict) else {}
    return {
        "review_fields": sorted({f for f in flags if f in REVIEWABLE_FIELDS}) if isinstance(flags, list) else [],
        "confidence": {k: str(v)[:12] for k, v in conf.items() if k in REVIEWABLE_FIELDS},
        "handwritten": raw.get("handwritten") is True,
        "note": str(raw.get("note") or "")[:300],
    }


def line_problems(line: Dict[str, Any]) -> Dict[str, List[str]]:
    """blocking = must be fixed before verification; recommended = shown as
    'missing information' but verification is still allowed.

    ``selling_price`` is blocking for a product that will be CREATED (a price of 0 or none would bill at 0 in POS).
    It can be waived only by an explicit owner override on the verify request (see verify_lines); a product
    matched to an existing one keeps that product's price and does not need it.
    """
    blocking: List[str] = []
    recommended: List[str] = []
    if not (line.get("name") or "").strip():
        blocking.append("name")
    qty = line.get("quantity")
    if qty is None or qty <= 0:
        blocking.append("quantity")
    else:
        why = _units.quantity_problem(qty, line.get("unit"))
        if why and "whole number" in why:
            blocking.append("quantity_whole_number")
        elif why:
            blocking.append("quantity_decimals")
    if line.get("purchase_price") is None:
        blocking.append("purchase_price")
    if line.get("review_fields"):
        blocking.append("needs_review")   # analysis flagged values the user has not confirmed yet
    sp = line.get("selling_price")
    price_missing = sp is None or float(sp) <= 0
    if price_missing and (not line.get("matched_product_id") or line.get("update_selling_price")):
        blocking.append("selling_price")
    if not (line.get("sku") or line.get("barcode") or line.get("matched_product_id")):
        recommended.append("sku_or_barcode")
    if not line.get("image"):
        recommended.append("image")
    return {"blocking": blocking, "recommended": recommended}


def _status_fields(line: Dict[str, Any]) -> Dict[str, str]:
    active = line.get("status") == ACTIVE
    return {"verification_status": line.get("verification_status") or (APPROVED if active else PENDING),
            "inventory_status": line.get("inventory_status") or ("ACTIVE" if active else NOT_ADDED)}


def public_line(line: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in line.items() if k not in ("_id", "verify_token", "verify_plan", "verify_actor")}
    out.update(_status_fields(line))
    out["missing"] = line_problems(line)
    return out


# ---------------------------------------------------------------------------
# Purchases (invoice header + draft lines). Creating these NEVER touches stock.
# ---------------------------------------------------------------------------

async def create_purchase(
    db: Any,
    user_id: str,
    actor_id: str,
    header: Dict[str, Any],
    lines: List[Dict[str, Any]],
    file_bytes: Optional[bytes] = None,
    file_name: str = "",
    file_mime: str = "",
    extraction_status: str = "MANUAL",
    extraction_note: str = "",
    analysis: Optional[Dict[str, Any]] = None,
    extra_pages: Optional[List[tuple]] = None,         # [(bytes, filename, mime)] for pages 2..n
    file_sha256: Optional[str] = None,                 # combined hash when several files form one invoice
) -> Dict[str, Any]:
    supplier = (header.get("supplier_name") or "").strip()
    gstin = (header.get("supplier_gstin") or "").strip().upper()
    if gstin and not _ins.is_valid_gstin(gstin):
        raise LineValidationError("Supplier GSTIN is not a valid 15-character GSTIN")
    number = (header.get("invoice_number") or "").strip()
    purchase_date = _to_date(header.get("purchase_date"), "purchase_date")

    file_hash = file_sha256 or (sha256_hex(file_bytes) if file_bytes else None)
    key = invoice_key(supplier, number)

    # Friendly pre-check (the unique indexes below are the real guard).
    for field, value in (("file_sha256", file_hash), ("invoice_key", key)):
        if value:
            existing = await db.purchases.find_one({"user_id": user_id, field: value}, {"_id": 0})
            if existing:
                raise DuplicateInvoiceError(
                    "This invoice has already been uploaded. "
                    "Open the existing purchase instead of creating a duplicate.",
                    extra={"purchase_id": existing["id"]},
                )

    purchase_id = new_id()
    file_id = None
    purchase: Dict[str, Any] = {
        "id": purchase_id,
        "user_id": user_id,
        "supplier_name": supplier,
        "invoice_number": number,
        "purchase_date": purchase_date,
        "gst_total": _to_number(header.get("gst_total"), "gst_total"),
        "invoice_total": _to_number(header.get("invoice_total"), "invoice_total"),
        "subtotal": _to_number(header.get("subtotal"), "subtotal"),
        "discount_total": _to_number(header.get("discount_total"), "discount_total"),
        "other_charges": _to_number(header.get("other_charges"), "other_charges"),
        "supplier_gstin": gstin,
        "supplier_contact": str(header.get("supplier_contact") or "").strip()[:120],
        "page_count": 1 + len(extra_pages or []) if file_bytes else 0,
        "file_name": file_name or None,
        "file_mime": file_mime or None,
        "file_id": None,
        "extraction_status": extraction_status,  # MANUAL | EXTRACTED | FAILED
        "extraction_note": extraction_note,
        "status": DRAFT,
        "created_by": actor_id,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    if file_hash:
        purchase["file_sha256"] = file_hash
    if key:
        purchase["invoice_key"] = key
    if analysis:
        purchase["document_type"] = str(analysis.get("document_type") or "unknown")[:12]
        purchase["analysis_warnings"] = [str(w)[:300] for w in (analysis.get("warnings") or [])][:20]

    clean_lines = [_prepare_line(raw, extraction_status == "EXTRACTED") for raw in lines]

    if file_bytes:
        file_id = new_id()
        purchase["file_id"] = file_id

    try:
        await db.purchases.insert_one(purchase)
    except Exception as exc:  # unique-index race
        if _is_duplicate_key(exc):
            raise DuplicateInvoiceError("This invoice has already been uploaded.")
        raise

    try:
        if file_bytes:
            await db.purchase_files.insert_one({
                "id": file_id, "user_id": user_id, "purchase_id": purchase_id, "page": 0,
                "data": file_bytes, "created_at": now_iso(),
            })
            for page, (blob, pname, pmime) in enumerate(extra_pages or [], start=1):
                await db.purchase_files.insert_one({
                    "id": new_id(), "user_id": user_id, "purchase_id": purchase_id, "page": page,
                    "file_name": pname, "file_mime": pmime, "data": blob, "created_at": now_iso(),
                })
        docs = []
        for fields in clean_lines:
            docs.append({
                **fields,
                "id": new_id(),
                "user_id": user_id,
                "purchase_id": purchase_id,
                "supplier_name": supplier,
                "invoice_number": number,
                "status": DRAFT,  # ALWAYS draft. Never active on creation.
                "verification_status": PENDING, "inventory_status": NOT_ADDED,
                "extracted": extraction_status == "EXTRACTED",
                "created_at": now_iso(),
                "updated_at": now_iso(),
            })
        for doc in docs:
            await db.purchase_lines.insert_one(doc)
    except Exception as exc:
        if _is_duplicate_key(exc):
            # a retried request raced with the first one: its lines already exist
            await db.purchase_lines.delete_many({"user_id": user_id, "purchase_id": purchase_id})
            await db.purchase_files.delete_many({"user_id": user_id, "purchase_id": purchase_id})
            await db.purchases.delete_one({"user_id": user_id, "id": purchase_id})
            raise DuplicateInvoiceError("These products were already saved from this invoice.")
        # Do not leave a half-created purchase behind.
        await db.purchase_lines.delete_many({"user_id": user_id, "purchase_id": purchase_id})
        await db.purchase_files.delete_many({"user_id": user_id, "purchase_id": purchase_id})
        await db.purchases.delete_one({"user_id": user_id, "id": purchase_id})
        raise

    await _learn(db, user_id, supplier, docs)
    for d in docs:
        await _ins.log_event(db, user_id, action="saved_as_draft", actor_id=actor_id, purchase_id=purchase_id,
                             line_id=d["id"], detail={"name": d.get("name"), "extracted": d.get("extracted")})
    purchase.pop("_id", None)
    purchase["draft_count"] = len(docs)
    purchase["saved_line_ids"] = [d["id"] for d in docs]
    return purchase


def _prepare_line(raw: Dict[str, Any], extracted: bool = False) -> Dict[str, Any]:
    """Validated editable fields + analysis metadata (+ idempotency ref) for one new draft."""
    fields = clean_line_fields(raw)
    fields.update(extraction_meta(raw))
    ref = str(raw.get("ref") or "").strip()[:80]
    if ref:
        fields["client_ref"] = ref
    # Where the barcode came from. "internal" is only ever set by assign_barcode().
    fields["barcode_source"] = "supplied" if (fields.get("barcode") or "") else ""
    fields["extracted_name"] = str(raw.get("extracted_name") or "").strip()[:200]
    return fields


async def _learn(db: Any, user_id: str, supplier: str, docs: List[Dict[str, Any]]) -> None:
    """Remember (for THIS business only) names the user corrected, as future suggestions."""
    for d in docs:
        if d.get("extracted_name") and d.get("name"):
            await _ins.record_correction(db, user_id, supplier, "name", d["extracted_name"], d["name"])


def validate_for_save(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Backend validation for the Preview -> Save step (the UI repeats it for convenience,
    but only this one is trusted). Returns [] when every item may be saved as a draft;
    otherwise one entry per bad item. Required to save: name, a whole quantity > 0 and a
    purchase price. Everything else may stay empty and is completed during verification.
    """
    problems: List[Dict[str, Any]] = []
    for index, raw in enumerate(items):
        errors: List[str] = []
        try:
            fields = clean_line_fields(raw if isinstance(raw, dict) else {})
        except PurchaseError as exc:
            errors.append(exc.message)
            fields = {}
        if not (fields.get("name") or "").strip():
            errors.append("Product name is required")
        qty = fields.get("quantity")
        if qty is None:
            errors.append("Quantity must be greater than 0")
        else:
            why = _units.quantity_problem(qty, fields.get("unit"))
            if why:
                errors.append(why)
        if fields and fields.get("purchase_price") is None:
            errors.append("Purchase price is required")
        if errors:
            problems.append({"index": index, "name": (raw.get("name") if isinstance(raw, dict) else "") or "",
                             "errors": errors})
    return problems


async def add_lines(db: Any, user_id: str, purchase_id: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Add reviewed products to an invoice that is already saved (e.g. the remaining
    products of an invoice of which only some were saved earlier). A product whose
    ``ref`` was already saved is skipped, so a retry or a double click cannot create
    a second copy.
    """
    purchase = await db.purchases.find_one({"user_id": user_id, "id": purchase_id}, {"_id": 0})
    if not purchase:
        raise PurchaseError("Purchase not found", 404)
    problems = validate_for_save(items)
    if problems:
        raise LineValidationError(f"{len(problems)} product(s) need attention. Nothing was saved.", extra=problems)
    prepared = [_prepare_line(raw, purchase.get("extraction_status") == "EXTRACTED") for raw in items]
    saved: List[str] = []
    skipped: List[str] = []
    inserted: List[str] = []
    try:
        for fields in prepared:
            ref = fields.get("client_ref")
            if ref and await db.purchase_lines.find_one({"user_id": user_id, "client_ref": ref}, {"_id": 0, "id": 1}):
                skipped.append(ref)
                continue
            doc = {**fields, "id": new_id(), "user_id": user_id, "purchase_id": purchase_id,
                   "supplier_name": purchase.get("supplier_name", ""),
                   "invoice_number": purchase.get("invoice_number", ""),
                   "status": DRAFT, "verification_status": PENDING, "inventory_status": NOT_ADDED,
                   "extracted": purchase.get("extraction_status") == "EXTRACTED",
                   "created_at": now_iso(), "updated_at": now_iso()}
            try:
                await db.purchase_lines.insert_one(doc)
            except Exception as exc:
                if _is_duplicate_key(exc) and ref:
                    skipped.append(ref)
                    continue
                raise
            inserted.append(doc["id"])
            saved.append(doc["id"])
    except Exception:
        if inserted:
            await db.purchase_lines.delete_many({"user_id": user_id, "id": {"$in": inserted}, "status": DRAFT})
        raise
    await refresh_purchase_status(db, user_id, purchase_id)
    await _learn(db, user_id, purchase.get("supplier_name", ""), [{**f} for f in prepared])
    for line_id in saved:
        await _ins.log_event(db, user_id, action="saved_as_draft", purchase_id=purchase_id, line_id=line_id)
    return {"purchase_id": purchase_id, "saved_line_ids": saved, "skipped_refs": skipped}


async def add_line(db: Any, user_id: str, purchase_id: str, raw: Dict[str, Any]) -> Dict[str, Any]:
    purchase = await db.purchases.find_one({"user_id": user_id, "id": purchase_id}, {"_id": 0})
    if not purchase:
        raise PurchaseError("Purchase not found", 404)
    fields = clean_line_fields(raw)
    doc = {
        **fields, "id": new_id(), "user_id": user_id, "purchase_id": purchase_id,
        "supplier_name": purchase.get("supplier_name", ""),
        "invoice_number": purchase.get("invoice_number", ""),
        "status": DRAFT, "verification_status": PENDING, "inventory_status": NOT_ADDED, "extracted": False,
        "created_at": now_iso(), "updated_at": now_iso(),
    }
    await db.purchase_lines.insert_one(doc)
    await refresh_purchase_status(db, user_id, purchase_id)
    doc.pop("_id", None)
    return public_line(doc)


async def update_line(db: Any, user_id: str, line_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Edit a draft. Saving edits NEVER changes status or stock.

    A "Needs Review" flag is cleared only by the user: by changing that field's value or by
    listing it in ``confirm_fields`` ("I checked this against the invoice").
    """
    patch = dict(patch or {})
    confirm = {f for f in (patch.pop("confirm_fields", None) or []) if f in REVIEWABLE_FIELDS}
    fields = clean_line_fields(patch, partial=True)
    if not fields and not confirm:
        raise PurchaseError("No editable fields supplied")
    line = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
    if not line:
        raise PurchaseError("Draft product not found", 404)
    if line["status"] != DRAFT:
        raise PurchaseError(
            f"Only products in Draft can be edited (this one is {line['status']}). "
            "Use a purchase or stock adjustment to change stock afterwards.", 409)
    merged = {**line, **fields}
    if merged.get("mfg_date") and merged.get("exp_date") and merged["exp_date"] < merged["mfg_date"]:
        raise LineValidationError("Expiry date cannot be before the manufacturing date")
    if fields.get("matched_product_id"):
        product = await db.products.find_one(
            {"user_id": user_id, "id": fields["matched_product_id"]}, {"_id": 0, "id": 1})
        if not product:
            raise LineValidationError("The selected existing product was not found")
    flags = list(line.get("review_fields") or [])
    if flags:
        def _blank(v): return v is None or v == ""
        def _changed(f):
            new, old = fields.get(f), line.get(f)
            return f in fields and not (new == old or (_blank(new) and _blank(old)))
        fields["review_fields"] = [f for f in flags if f not in confirm and not _changed(f)]
    if "barcode" in fields and fields["barcode"] != (line.get("barcode") or ""):
        fields["barcode_source"] = "manual" if fields["barcode"] else ""
    fields["updated_at"] = now_iso()
    # Status is deliberately excluded from the filter-set: only DRAFT rows update.
    res = await db.purchase_lines.update_one(
        {"user_id": user_id, "id": line_id, "status": DRAFT}, {"$set": fields})
    if res.matched_count == 0:
        raise PurchaseError("This product is no longer a draft", 409)
    updated = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
    if "name" in fields and line.get("extracted_name") and fields["name"] != line.get("name"):
        await _ins.record_correction(db, user_id, line.get("supplier_name", ""), "name",
                                     line["extracted_name"], fields["name"])
    return public_line(updated)


async def reject_line(db: Any, user_id: str, line_id: str) -> Dict[str, Any]:
    res = await db.purchase_lines.update_one(
        {"user_id": user_id, "id": line_id, "status": DRAFT},
        {"$set": {"status": REJECTED, "rejected_at": now_iso(), "updated_at": now_iso()}})
    if res.matched_count == 0:
        raise PurchaseError("Only draft products can be rejected", 409)
    line = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
    await refresh_purchase_status(db, user_id, line["purchase_id"])
    await _ins.log_event(db, user_id, action="rejected", purchase_id=line["purchase_id"], line_id=line_id)
    return public_line(line)


async def refresh_purchase_status(db: Any, user_id: str, purchase_id: str) -> str:
    drafts = await db.purchase_lines.count_documents(
        {"user_id": user_id, "purchase_id": purchase_id, "status": {"$in": [DRAFT, VERIFYING]}})
    active = await db.purchase_lines.count_documents(
        {"user_id": user_id, "purchase_id": purchase_id, "status": ACTIVE})
    if drafts == 0 and active > 0:
        status = "VERIFIED"
    elif active > 0:
        status = "PARTIALLY_VERIFIED"
    elif drafts == 0:
        status = "CANCELLED"
    else:
        status = DRAFT
    await db.purchases.update_one(
        {"user_id": user_id, "id": purchase_id},
        {"$set": {"status": status, "updated_at": now_iso()}})
    return status


async def find_match_suggestions(db: Any, user_id: str, line: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Suggest existing products. Suggestions are only hints; nothing is linked
    until the user picks one."""
    out, seen = [], set()
    probes = []
    if line.get("barcode"):
        probes.append({"user_id": user_id, "barcode": line["barcode"]})
    if line.get("sku"):
        probes.append({"user_id": user_id, "sku": line["sku"]})
    for probe in probes:
        p = await db.products.find_one(probe, {"_id": 0})
        if p and p["id"] not in seen:
            seen.add(p["id"])
            out.append({"id": p["id"], "name": p["name"], "sku": p.get("sku", ""),
                        "stock_quantity": p.get("stock_quantity", 0), "reason": "barcode/SKU match"})
    name = _norm(line.get("name"))
    if name:
        products = await db.products.find({"user_id": user_id}, {"_id": 0}).to_list(2000)
        for p in products:
            if p["id"] not in seen and _norm(p.get("name")) == name:
                seen.add(p["id"])
                out.append({"id": p["id"], "name": p["name"], "sku": p.get("sku", ""),
                            "stock_quantity": p.get("stock_quantity", 0), "reason": "same name"})
    return out


async def draft_counts(db: Any, user_id: str) -> Dict[str, int]:
    return {
        "draft": await db.purchase_lines.count_documents({"user_id": user_id, "status": DRAFT}),
        "verifying": await db.purchase_lines.count_documents({"user_id": user_id, "status": VERIFYING}),
        "active": await db.purchase_lines.count_documents({"user_id": user_id, "status": ACTIVE}),
        "rejected": await db.purchase_lines.count_documents({"user_id": user_id, "status": REJECTED}),
    }


# ---------------------------------------------------------------------------
# Verification: the ONLY code path that turns a draft into stock.
# ---------------------------------------------------------------------------

def _qty_decimal(line: Dict[str, Any]) -> Decimal:
    return _units.to_decimal(line["quantity"]).quantize(Decimal("0.001"))


async def _noop() -> None:
    return None


async def _add_stock_once(db: Any, user_id: str, product_id: str, line_id: str, delta: Decimal,
                          extra_set: Dict[str, Any]) -> bool:
    """
    Add ``delta`` to a product's stock EXACTLY ONCE for this purchase line.

    One single-document update that (a) only matches while the line is not yet recorded on the product
    (``applied_purchase_lines``), (b) compares-and-sets the stock it read (so a concurrent POS sale or
    adjustment forces a retry instead of being overwritten) and (c) records the line. The recorded line id is
    what makes retries, double submissions and crash recovery idempotent: whether stock was added is always
    answerable from the product itself. Arithmetic is Decimal with 3 places, never float addition.
    """
    for _ in range(12):
        p = await db.products.find_one({"user_id": user_id, "id": product_id},
                                       {"_id": 0, "stock_quantity": 1, "applied_purchase_lines": 1})
        if p is None:
            raise VerificationFailed("The product to receive stock no longer exists")
        if line_id in (p.get("applied_purchase_lines") or []):
            return False
        old = p.get("stock_quantity")
        new = _units.to_decimal(old or 0) + delta
        res = await db.products.update_one(
            {"user_id": user_id, "id": product_id, "stock_quantity": old, "applied_purchase_lines": {"$ne": line_id}},
            {"$set": {"stock_quantity": _units.normalise(new), **extra_set}, "$push": {"applied_purchase_lines": line_id}})
        if res.matched_count == 1:
            return True
    raise VerificationFailed("Stock is changing too quickly to update safely; please retry")


async def _remove_stock_once(db: Any, user_id: str, product_id: str, line_id: str, delta: Decimal) -> bool:
    """Exact inverse of _add_stock_once (used by rollback and recovery). A no-op if the line was never applied."""
    for _ in range(12):
        p = await db.products.find_one({"user_id": user_id, "id": product_id},
                                       {"_id": 0, "stock_quantity": 1, "applied_purchase_lines": 1})
        if p is None or line_id not in (p.get("applied_purchase_lines") or []):
            return False
        old = p.get("stock_quantity")
        new = max(Decimal(0), _units.to_decimal(old or 0) - delta)
        res = await db.products.update_one(
            {"user_id": user_id, "id": product_id, "stock_quantity": old, "applied_purchase_lines": line_id},
            {"$set": {"stock_quantity": _units.normalise(new)}, "$pull": {"applied_purchase_lines": line_id}})
        if res.matched_count == 1:
            return True
    raise VerificationFailed("Could not reverse stock safely")


async def _reset_line(db: Any, user_id: str, line_id: str, token: Optional[str] = None) -> None:
    flt: Dict[str, Any] = {"user_id": user_id, "id": line_id}
    if token:
        flt["verify_token"] = token
    await db.purchase_lines.update_one(
        flt, {"$set": {"status": DRAFT, "verification_status": PENDING, "inventory_status": NOT_ADDED},
              "$unset": {"verify_token": "", "verify_started_at": "", "verify_plan": "", "verify_actor": "",
                         "verified_at": "", "verified_by": "", "product_id": "", "batch_id": ""}})


async def _recover_line(db: Any, user_id: str, line: Dict[str, Any]) -> str:
    """
    Settle ONE line stuck in VERIFYING after an interrupted request, deterministically:

      * every artefact exists (stock recorded on the product + ledger row + batch)  -> ROLL FORWARD:
        the work was done, only the final marking was lost, so finish it (never add stock a second time);
      * anything is missing                                                          -> ROLL BACK:
        remove whatever was written (stock via the exact inverse, ledger row, batch, a product created
        by this attempt, restored prices) and return the line to Draft / PENDING / NOT_ADDED.

    Returns "rolled_forward" or "rolled_back".
    """
    plan = line.get("verify_plan") or {}
    pid = plan.get("product_id")
    batch = await db.product_batches.find_one({"user_id": user_id, "purchase_line_id": line["id"]}, {"_id": 0, "id": 1})
    txn = await db.inventory_transactions.find_one(
        {"user_id": user_id, "purchase_line_id": line["id"], "type": "IN_PURCHASE"}, {"_id": 0, "id": 1})
    product = await db.products.find_one({"user_id": user_id, "id": pid}, {"_id": 0}) if pid else None
    applied = bool(product and line["id"] in (product.get("applied_purchase_lines") or []))
    token = line.get("verify_token")
    now = now_iso()

    if pid and batch and txn and applied:
        if not plan.get("created_product") and line.get("update_selling_price") and line.get("selling_price") is not None:
            await db.products.update_one({"user_id": user_id, "id": pid}, {"$set": {"unit_price": float(line["selling_price"])}})
        res = await db.purchase_lines.update_one(
            {"user_id": user_id, "id": line["id"], "status": VERIFYING, "verify_token": token},
            {"$set": {"status": ACTIVE, "verification_status": APPROVED, "inventory_status": "ACTIVE",
                      "verified_at": now, "verified_by": line.get("verify_actor") or "", "product_id": pid,
                      "batch_id": batch["id"], "updated_at": now, "recovered": "rolled_forward"},
             "$unset": {"verify_token": "", "verify_started_at": "", "verify_plan": "", "verify_actor": ""}})
        if res.matched_count == 1:
            await refresh_purchase_status(db, user_id, line["purchase_id"])
            await _ins.log_event(db, user_id, action="recovered_rolled_forward", actor_id=line.get("verify_actor") or "",
                                 purchase_id=line["purchase_id"], line_id=line["id"], product_id=pid)
        return "rolled_forward"

    if applied:
        await _remove_stock_once(db, user_id, pid, line["id"], _qty_decimal(line))
    if txn:
        await db.inventory_transactions.delete_one({"user_id": user_id, "id": txn["id"]})
    if batch:
        await db.product_batches.delete_one({"user_id": user_id, "id": batch["id"]})
    if product:
        if plan.get("created_product"):
            # re-read AFTER the stock reversal: the copy above predates it
            now_product = await db.products.find_one({"user_id": user_id, "id": pid}, {"_id": 0}) or {}
            others = [x for x in (now_product.get("applied_purchase_lines") or []) if x != line["id"]]
            if not others and not float(now_product.get("stock_quantity") or 0):
                await db.products.delete_one({"user_id": user_id, "id": pid})
        elif plan.get("restore"):
            await db.products.update_one({"user_id": user_id, "id": pid}, {"$set": plan["restore"]})
    await _reset_line(db, user_id, line["id"], token)
    await refresh_purchase_status(db, user_id, line["purchase_id"])
    await _ins.log_event(db, user_id, action="recovered_rolled_back", purchase_id=line["purchase_id"], line_id=line["id"])
    return "rolled_back"


async def recover_interrupted_verifications(db: Any, user_id: str, *, older_than: Optional[timedelta] = None) -> Dict[str, int]:
    """Settle lines stuck in VERIFYING for longer than ``older_than`` (default STALE_VERIFYING_AFTER; pass
    timedelta(0) from an operator tool / test). Safe to run at any time and repeatedly."""
    cutoff = (datetime.now(timezone.utc) - (STALE_VERIFYING_AFTER if older_than is None else older_than)).isoformat()
    out = {"rolled_forward": 0, "rolled_back": 0}
    stale = await db.purchase_lines.find({"user_id": user_id, "status": VERIFYING}, {"_id": 0}).to_list(1000)
    for line in stale:
        if (line.get("verify_started_at") or "") >= cutoff and older_than is None:
            continue
        out[await _recover_line(db, user_id, line)] += 1
    return out


async def _recover_stale_verifying(db: Any, user_id: str) -> None:
    await recover_interrupted_verifications(db, user_id)


async def _validate_candidates(db: Any, user_id: str, lines: List[Dict[str, Any]],
                               price_override_ids: frozenset = frozenset()) -> None:
    errors = []
    new_barcodes: Dict[str, str] = {}
    new_skus: Dict[str, str] = {}
    for line in lines:
        label = line.get("name") or line["id"]
        problems = [p for p in line_problems(line)["blocking"]
                    if not (p == "selling_price" and line["id"] in price_override_ids)]
        if problems:
            errors.append({"line_id": line["id"], "name": label,
                           "error": "Missing or invalid: " + ", ".join(problems)})
            continue
        if line.get("matched_product_id"):
            product = await db.products.find_one(
                {"user_id": user_id, "id": line["matched_product_id"]}, {"_id": 0, "id": 1})
            if not product:
                errors.append({"line_id": line["id"], "name": label,
                               "error": "The matched existing product no longer exists"})
            continue
        # New product: barcode / SKU must not collide with an existing product.
        barcode = (line.get("barcode") or "").strip()
        if barcode:
            clash = await db.products.find_one({"user_id": user_id, "barcode": barcode}, {"_id": 0, "name": 1})
            if clash or barcode in new_barcodes:
                errors.append({"line_id": line["id"], "name": label,
                               "error": f"Barcode {barcode} already belongs to another product. "
                                        "Match this line to that product instead."})
                continue
            new_barcodes[barcode] = line["id"]
        sku = (line.get("sku") or "").strip()
        if sku:
            clash = await db.products.find_one({"user_id": user_id, "sku": sku}, {"_id": 0, "name": 1})
            if clash or sku in new_skus:
                errors.append({"line_id": line["id"], "name": label,
                               "error": f"SKU {sku} already belongs to another product. "
                                        "Match this line to that product instead."})
                continue
            new_skus[sku] = line["id"]
    if errors:
        raise LineValidationError(
            "Some selected products need attention. Nothing was added to inventory.", extra=errors)


async def _next_free_sku(db: Any, user_id: str) -> str:
    count = await db.products.count_documents({"user_id": user_id})
    n = count + 1
    while await db.products.find_one({"user_id": user_id, "sku": f"SKU-{n:04d}"}, {"_id": 1}):
        n += 1
    return f"SKU-{n:04d}"


async def _apply_line(
    db: Any, user_id: str, actor_id: str, line: Dict[str, Any],
    purchase: Dict[str, Any], journal: List[tuple],
    fault_hook: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    hook = fault_hook or (lambda stage, line: _noop())
    qty = _qty_decimal(line)
    qty_num = _units.normalise(qty)
    stamp = now_iso()
    product_id = line.get("matched_product_id")
    created_product = False
    restore: Dict[str, Any] = {}

    if product_id:
        product = await db.products.find_one({"user_id": user_id, "id": product_id}, {"_id": 0})
        restore = {"purchase_price": product.get("purchase_price"), "unit_price": product.get("unit_price"),
                   "updated_at": product.get("updated_at")}
        journal.append(("restore_fields", product_id, restore))
    else:
        product_id = new_id()
    # Written BEFORE any stock-affecting step, so an interrupted request can be settled deterministically
    # (see _recover_line): it records which product this attempt touches and how to undo it.
    await db.purchase_lines.update_one(
        {"user_id": user_id, "id": line["id"], "status": VERIFYING},
        {"$set": {"verify_plan": {"product_id": product_id, "created_product": not line.get("matched_product_id"),
                                  "restore": restore}}})

    if not line.get("matched_product_id"):
        product = {
            "id": product_id, "user_id": user_id, "name": line["name"].strip(),
            "sku": (line.get("sku") or "").strip() or await _next_free_sku(db, user_id),
            "barcode": (line.get("barcode") or "").strip(),
            "barcode_source": line.get("barcode_source") or "",
            "category": line.get("category") or "General",
            "unit": line.get("unit") or "pc",
            "unit_price": float(line["selling_price"]) if line.get("selling_price") is not None else 0.0,
            "zero_price_override": bool(line.get("_price_override")),
            "purchase_price": float(line["purchase_price"]),
            "gst_rate": line.get("gst_rate"),
            "stock_quantity": 0,           # stock is added below, exactly once, with its ledger row
            "applied_purchase_lines": [],
            "low_stock_threshold": int(line["min_stock_level"]) if line.get("min_stock_level") is not None else 10,
            "description": line.get("description") or "",
            "image": line.get("image"),
            "mfg_date": line.get("mfg_date"),
            "exp_date": line.get("exp_date"),
            "supplier_name": purchase.get("supplier_name", ""),
            "source_purchase_id": purchase["id"],
            "status": ACTIVE, "inventory_status": "ACTIVE",
            "created_at": stamp, "updated_at": stamp,
        }
        await db.products.insert_one(product)
        journal.append(("delete_product", product_id))
        created_product = True
    await hook("after_product", line)

    batch = {
        "id": new_id(), "user_id": user_id, "product_id": product_id,
        "purchase_id": purchase["id"], "purchase_line_id": line["id"],
        "invoice_number": purchase.get("invoice_number", ""),
        "supplier_name": purchase.get("supplier_name", ""),
        "quantity": qty_num, "purchase_price": float(line["purchase_price"]),
        "mfg_date": line.get("mfg_date"), "exp_date": line.get("exp_date"),
        "created_at": stamp,
    }
    await db.product_batches.insert_one(batch)   # unique on purchase_line_id
    journal.append(("delete_batch", batch["id"]))
    await hook("after_batch", line)

    txn = {
        "id": new_id(), "user_id": user_id, "product_id": product_id,
        "product_name": (product or {}).get("name") or line["name"], "quantity": qty_num, "type": "IN_PURCHASE",
        "reason": f"Purchase invoice {purchase.get('invoice_number') or purchase['id'][:8]}"
                  f" from {purchase.get('supplier_name') or 'supplier'}",
        "reference": purchase.get("invoice_number") or purchase["id"],
        "purchase_id": purchase["id"], "purchase_line_id": line["id"],
        "created_at": stamp,
    }
    await db.inventory_transactions.insert_one(txn)  # unique on purchase_line_id (IN_PURCHASE)
    journal.append(("delete_txn", txn["id"]))
    await hook("after_txn", line)

    if await _add_stock_once(db, user_id, product_id, line["id"], qty,
                             {"purchase_price": float(line["purchase_price"]), "updated_at": stamp}):
        journal.append(("unapply_stock", product_id, line["id"], str(qty)))
    await hook("after_stock", line)
    # An EXISTING product's selling price changes only when the user explicitly ticked "update selling price".
    if not created_product and line.get("update_selling_price") and line.get("selling_price") is not None:
        await db.products.update_one({"user_id": user_id, "id": product_id},
                                     {"$set": {"unit_price": float(line["selling_price"])}})

    return {"line_id": line["id"], "product_id": product_id, "batch_id": batch["id"],
            "created_product": created_product}


async def _rollback(db: Any, user_id: str, journal: List[tuple]) -> None:
    for entry in reversed(journal):
        kind = entry[0]
        try:
            if kind == "unapply_stock":
                await _remove_stock_once(db, user_id, entry[1], entry[2], Decimal(entry[3]))
            elif kind == "delete_txn":
                await db.inventory_transactions.delete_one({"user_id": user_id, "id": entry[1]})
            elif kind == "delete_batch":
                await db.product_batches.delete_one({"user_id": user_id, "id": entry[1]})
            elif kind == "delete_product":
                await db.products.delete_one({"user_id": user_id, "id": entry[1]})
            elif kind == "restore_fields":
                await db.products.update_one(
                    {"user_id": user_id, "id": entry[1]}, {"$set": entry[2]})
        except Exception:  # keep unwinding; anything left over is settled by recovery (VERIFYING stays marked)
            pass


async def verify_lines(
    db: Any,
    user_id: str,
    actor_id: str,
    line_ids: List[str],
    confirmed: bool,
    fault_hook: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
    generate_barcodes: bool = False,
    price_override_ids: Optional[Any] = None,
) -> Dict[str, Any]:
    """Activate exactly the explicitly selected draft lines.

    ``price_override_ids``: line ids the OWNER explicitly allows to be activated without a selling price
    (billed at 0 until a price is set). The router only passes it for the business owner; it waives nothing
    but the selling-price rule and is written to the audit trail and onto the product.
    `fault_hook(stage, line)` exists only so tests can simulate a failure.
    """
    if not confirmed:
        raise PurchaseError("Verification must be explicitly confirmed by the user.", 400)
    if not isinstance(line_ids, list) or not line_ids:
        raise PurchaseError("Select at least one draft product to verify.", 400)
    ids = list(dict.fromkeys(str(i) for i in line_ids))  # de-duplicate, keep order
    if len(ids) > MAX_VERIFY_BATCH:
        raise PurchaseError(f"Verify at most {MAX_VERIFY_BATCH} products at a time.", 400)
    override = frozenset(str(i) for i in (price_override_ids or []))

    await _recover_stale_verifying(db, user_id)

    found = await db.purchase_lines.find(
        {"user_id": user_id, "id": {"$in": ids}}, {"_id": 0}).to_list(len(ids) + 5)
    by_id = {l["id"]: l for l in found}
    if len(by_id) != len(ids):
        raise PurchaseError("Some selected products were not found.", 404)

    already_active = [i for i in ids if by_id[i]["status"] == ACTIVE]
    busy = [i for i in ids if by_id[i]["status"] == VERIFYING]
    rejected = [i for i in ids if by_id[i]["status"] == REJECTED]
    candidates = [by_id[i] for i in ids if by_id[i]["status"] == DRAFT]
    if rejected:
        raise PurchaseError("Rejected products cannot be verified.", 409)

    await _validate_candidates(db, user_id, candidates, override)

    # "Save & Generate Barcode": only AFTER the explicit confirmation and validation above, give products
    # that have no barcode an internal one. It is attached to the draft, so if anything below fails the
    # product is still a Draft (a draft's barcode is not in `products`, so POS cannot sell it).
    generated: Dict[str, str] = {}
    if generate_barcodes:
        for line in candidates:
            if not (line.get("barcode") or "").strip():
                res = await assign_barcode(db, user_id, line["id"])
                line["barcode"], line["barcode_source"] = res["barcode"], res["source"]
                generated[line["id"]] = res["barcode"]

    token = new_id()
    claimed: List[Dict[str, Any]] = []
    for line in candidates:
        res = await db.purchase_lines.update_one(
            {"user_id": user_id, "id": line["id"], "status": DRAFT},
            {"$set": {"status": VERIFYING, "verify_token": token, "verify_started_at": now_iso(),
                      "verify_actor": actor_id}})
        if res.matched_count == 1:
            claimed.append(line)
        else:
            busy.append(line["id"])  # another request got there first

    journal: List[tuple] = []
    results: List[Dict[str, Any]] = []
    try:
        purchases: Dict[str, Dict[str, Any]] = {}
        for line in claimed:
            if line["purchase_id"] not in purchases:
                p = await db.purchases.find_one(
                    {"user_id": user_id, "id": line["purchase_id"]}, {"_id": 0})
                if not p:
                    raise VerificationFailed("Source purchase record is missing")
                purchases[line["purchase_id"]] = p
            if fault_hook:
                await fault_hook("before_apply", line)
            line["_price_override"] = line["id"] in override
            results.append(await _apply_line(db, user_id, actor_id, line, purchases[line["purchase_id"]], journal, fault_hook))
            if fault_hook:
                await fault_hook("after_apply", line)

        verified_at = now_iso()
        for line, result in zip(claimed, results):
            res = await db.purchase_lines.update_one(
                {"user_id": user_id, "id": line["id"], "status": VERIFYING, "verify_token": token},
                {"$set": {"status": ACTIVE, "verification_status": APPROVED, "inventory_status": "ACTIVE",
                          "verified_at": verified_at, "verified_by": actor_id,
                          "product_id": result["product_id"], "batch_id": result["batch_id"],
                          "price_override": line["id"] in override, "updated_at": verified_at},
                 "$unset": {"verify_token": "", "verify_started_at": "", "verify_plan": "", "verify_actor": ""}})
            if res.matched_count != 1:
                raise VerificationFailed("Could not finalise a product; changes were rolled back")
            journal.append(("noop",))
    except Exception as exc:
        await _rollback(db, user_id, journal)
        for line in claimed:  # every claimed line goes back to Draft / PENDING / NOT_ADDED
            await _reset_line(db, user_id, line["id"], None)
        if isinstance(exc, PurchaseError):
            raise
        raise VerificationFailed(
            "Verification failed. No stock was added and the products are still in Draft.") from exc

    for purchase_id in {l["purchase_id"] for l in claimed}:
        await refresh_purchase_status(db, user_id, purchase_id)
    for line, result in zip(claimed, results):
        await _ins.log_event(
            db, user_id, action="verified_and_activated", actor_id=actor_id, purchase_id=line["purchase_id"],
            line_id=line["id"], product_id=result["product_id"],
            detail={"quantity": line.get("quantity"), "purchase_price": line.get("purchase_price"),
                    "selling_price": line.get("selling_price"), "created_product": result["created_product"],
                    "barcode": line.get("barcode") or "", "barcode_generated": line["id"] in generated,
                    "price_override": line["id"] in override})

    counts = await draft_counts(db, user_id)
    return {
        "activated": len(claimed),
        "activated_line_ids": [l["id"] for l in claimed],
        "already_active": len(already_active),
        "skipped_in_progress": len(busy),
        "created_products": sum(1 for r in results if r["created_product"]),
        "matched_existing_products": sum(1 for r in results if not r["created_product"]),
        "remaining_in_draft": counts["draft"],
        "generated_barcodes": generated,
        "barcodes": {l["id"]: (l.get("barcode") or "") for l in claimed},
        "price_overrides": sorted(i for i in override if i in {l["id"] for l in claimed}),
    }


# ---------------------------------------------------------------------------
# Barcodes. Assigning a barcode is NOT verification: it never changes a draft's
# status or stock, and a draft's barcode is not in `products`, so POS cannot sell it.
# ---------------------------------------------------------------------------

from lib import barcodes as _barcodes  # noqa: E402

MAX_BARCODE_BATCH = 200
_COUNTER_KIND = "internal_ean13"


async def _next_sequence(db: Any, user_id: str) -> int:
    """Atomic per-business counter (findOneAndUpdate + $inc): two requests never get one number."""
    flt = {"user_id": user_id, "kind": _COUNTER_KIND}
    for attempt in range(3):
        try:
            doc = await db.barcode_counters.find_one_and_update(
                flt, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
            return int(doc["seq"])
        except Exception as exc:
            # two first-ever upserts can race on the unique (user_id, kind) index: retry
            if _is_duplicate_key(exc) and attempt < 2:
                continue
            raise
    raise PurchaseError("Could not allocate a barcode number, please retry", 503)


async def _barcode_in_use(db: Any, user_id: str, code: str, ignore_line_id: str = "") -> bool:
    if await db.products.find_one({"user_id": user_id, "barcode": code}, {"_id": 0, "id": 1}):
        return True
    for row in await db.purchase_lines.find(
            {"user_id": user_id, "barcode": code}, {"_id": 0, "id": 1, "status": 1}).to_list(5):
        if row["id"] != ignore_line_id and row.get("status") != REJECTED:
            return True
    return False


def _barcode_result(line: Dict[str, Any], created: bool) -> Dict[str, Any]:
    code = (line.get("barcode") or "").strip()
    return {
        "line_id": line["id"], "barcode": code, "created": created,
        "source": line.get("barcode_source") or ("supplied" if code else ""),
        "format": _barcodes.describe_barcode(code), "line": public_line(line),
    }


async def assign_barcode(db: Any, user_id: str, line_id: str, regenerate: bool = False) -> Dict[str, Any]:
    """
    Give a SAVED draft an internal EAN-13 barcode.

      * An existing barcode is preserved (never replaced) unless ``regenerate`` is set,
        and ``regenerate`` only replaces a barcode that Vyastha itself generated.
      * Safe against repeated clicks / concurrent requests: the number comes from an
        atomic counter, is recorded in a unique registry, and is attached with a
        compare-and-set on the draft. Losing requests return the winner's barcode.
      * Does not verify, activate or change stock.
    """
    line = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
    if not line:
        raise PurchaseError("Draft product not found", 404)
    status = line.get("status")
    existing = (line.get("barcode") or "").strip()
    if status != DRAFT:
        if status == ACTIVE and existing:
            return _barcode_result(line, False)          # already a product; nothing to do
        raise PurchaseError(f"A barcode can only be assigned while the product is in Draft (this one is {status}).", 409)
    if existing and not regenerate:
        return _barcode_result(line, False)              # preserve whatever is there
    if existing and regenerate and line.get("barcode_source") != "internal":
        raise PurchaseError(
            "This barcode came from the invoice or was typed by you, so it is not replaced "
            "automatically. Clear it in Edit first if you really want a new one.", 409)

    for _ in range(25):
        sequence = await _next_sequence(db, user_id)
        try:
            code = _barcodes.build_internal_ean13(sequence)
        except ValueError:
            raise PurchaseError("Internal barcode range exhausted for this business", 507)
        if await _barcode_in_use(db, user_id, code, line_id):
            continue                                     # number taken by a manual barcode: skip it
        try:
            await db.barcode_registry.insert_one({
                "user_id": user_id, "barcode": code, "line_id": line_id,
                "status": "assigned", "created_at": now_iso()})
        except Exception as exc:
            if _is_duplicate_key(exc):
                continue
            raise
        res = await db.purchase_lines.update_one(
            {"user_id": user_id, "id": line_id, "status": DRAFT, "barcode": line.get("barcode")},
            {"$set": {"barcode": code, "barcode_source": "internal",
                      "barcode_assigned_at": now_iso(), "updated_at": now_iso()}})
        if res.matched_count:
            if existing:                                  # regenerated: retire the old number, never reuse it
                await db.barcode_registry.update_one(
                    {"user_id": user_id, "barcode": existing}, {"$set": {"status": "retired"}})
            fresh = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
            await _ins.log_event(db, user_id, action="barcode_assigned", purchase_id=fresh.get("purchase_id", ""),
                                 line_id=line_id, detail={"barcode": code, "regenerated": bool(existing)})
            return _barcode_result(fresh, True)
        # Lost a race (double click / second tab): release our number, return the winner's.
        await db.barcode_registry.delete_one({"user_id": user_id, "barcode": code, "line_id": line_id})
        current = await db.purchase_lines.find_one({"user_id": user_id, "id": line_id}, {"_id": 0})
        if not current:
            raise PurchaseError("Draft product not found", 404)
        if current.get("status") != DRAFT or (current.get("barcode") or "").strip():
            return _barcode_result(current, False)
        line = current
    raise PurchaseError("Could not assign a barcode, please retry", 503)


async def assign_barcodes(db: Any, user_id: str, line_ids: List[str], regenerate: bool = False) -> List[Dict[str, Any]]:
    """Per-line results; one failing line never blocks the others."""
    ids = list(dict.fromkeys(line_ids or []))
    if not ids:
        raise PurchaseError("Select at least one product")
    if len(ids) > MAX_BARCODE_BATCH:
        raise PurchaseError(f"At most {MAX_BARCODE_BATCH} products per request")
    results: List[Dict[str, Any]] = []
    for line_id in ids:
        try:
            results.append({"ok": True, **await assign_barcode(db, user_id, line_id, regenerate)})
        except PurchaseError as exc:
            results.append({"ok": False, "line_id": line_id, "error": exc.message, "status_code": exc.status_code})
    return results
