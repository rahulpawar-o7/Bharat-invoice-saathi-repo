"""
Read-side intelligence for the purchase-invoice workflow. Nothing here activates a product, changes
stock or edits a draft; the only writes are the audit trail (verification_events) and the
per-business learned-corrections table.

Every number shown to a user is computed from stored records. Warnings carry a code, a severity and an
action so the UI can say what to do, not just that something is wrong.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

NEAR_EXPIRY_DAYS = 30
PRICE_JUMP_PCT = 20.0          # a purchase price this far from the previous one is "unusual"
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def is_valid_gstin(value: str) -> bool:
    return bool(GSTIN_RE.match((value or "").strip().upper()))


# ---------------------------------------------------------------------------
# Pure calculations
# ---------------------------------------------------------------------------

def expiry_status(exp_date: Optional[str], today: Optional[date] = None) -> Optional[str]:
    """'expired' | 'near_expiry' | 'ok' | None (no/invalid date)."""
    if not exp_date:
        return None
    try:
        d = datetime.strptime(str(exp_date), "%Y-%m-%d").date()
    except ValueError:
        return None
    days = (d - (today or date.today())).days
    if days < 0:
        return "expired"
    return "near_expiry" if days <= NEAR_EXPIRY_DAYS else "ok"


def price_change(previous: Optional[float], current: Optional[float]) -> Optional[Dict[str, float]]:
    """Previous vs current purchase price. None when there is nothing to compare."""
    if previous is None or current is None or previous <= 0:
        return None
    diff = round(float(current) - float(previous), 2)
    return {"previous": float(previous), "current": float(current), "difference": diff,
            "percent": round(diff / float(previous) * 100, 1)}


def margin(selling: Optional[float], purchase: Optional[float]) -> Optional[Dict[str, float]]:
    """ESTIMATED gross margin on one unit (selling price vs purchase price). It excludes GST, discounts,
    carrying cost, wastage and every other expense, so it is not net profit."""
    if selling is None or purchase is None or selling <= 0:
        return None
    amount = round(float(selling) - float(purchase), 2)
    return {"amount": amount, "percent": round(amount / float(selling) * 100, 1), "kind": "estimated_gross"}


def line_net_value(item: Dict[str, Any]) -> float:
    """quantity x price less the line discount (percent wins over amount if both are present)."""
    qty, price = item.get("quantity"), item.get("purchase_price")
    if qty is None or price is None:
        return 0.0
    gross = float(qty) * float(price)
    if item.get("discount_percent"):
        return gross * (1 - float(item["discount_percent"]) / 100)
    return gross - float(item.get("discount_amount") or 0)


def duplicate_groups(items: List[Dict[str, Any]]) -> List[List[int]]:
    """Indices of products that look like the same product more than once (barcode, SKU or name)."""
    buckets: Dict[Tuple[str, str], List[int]] = {}
    for i, it in enumerate(items):
        for kind in ("barcode", "sku", "name"):
            key = norm(it.get(kind)) if kind == "name" else str(it.get(kind) or "").strip().lower()
            if key:
                buckets.setdefault((kind, key), []).append(i)
    seen, groups = set(), []
    for idxs in buckets.values():
        if len(idxs) > 1 and tuple(idxs) not in seen:
            seen.add(tuple(idxs))
            groups.append(idxs)
    return groups


def _differs(expected: float, found: float) -> bool:
    return abs(expected - found) > max(1.0, abs(expected) * 0.005)


def check_invoice_totals(header: Dict[str, Any], items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Compare what the product lines add up to with what the invoice itself states. A mismatch is a
    prompt to look at the original, never proof of which side is wrong (prices may include tax).
    ``discount_total`` means a discount applied to the whole invoice, on top of any line discounts.
    """
    out: List[Dict[str, Any]] = []
    net = round(sum(line_net_value(i) for i in items), 2)
    gst = round(sum(line_net_value(i) * float(i["gst_rate"]) / 100 for i in items if i.get("gst_rate")), 2)
    num = lambda k: (None if header.get(k) in (None, "") else float(header[k]))  # noqa: E731
    subtotal, gst_total, grand = num("subtotal"), num("gst_total"), num("invoice_total")
    discount, other = num("discount_total") or 0.0, num("other_charges") or 0.0

    if subtotal is not None and _differs(net, subtotal):
        out.append({"code": "subtotal_mismatch", "severity": "warning", "expected": net, "found": subtotal,
                    "message": f"The product lines add up to {net:,.2f} but the invoice subtotal is {subtotal:,.2f}.",
                    "action": "Check for a missing, extra or wrongly read product or quantity."})
    if gst_total is not None and any(i.get("gst_rate") for i in items) and _differs(gst, gst_total):
        out.append({"code": "gst_mismatch", "severity": "warning", "expected": gst, "found": gst_total,
                    "message": f"GST worked out from the line rates is {gst:,.2f} but the invoice states {gst_total:,.2f}.",
                    "action": "Check the GST % of each line against the invoice."})
    if grand is not None and (subtotal is not None or items):
        expected = (subtotal if subtotal is not None else net) - discount + (gst_total if gst_total is not None else gst) + other
        if _differs(round(expected, 2), grand):
            out.append({"code": "total_mismatch", "severity": "warning", "expected": round(expected, 2), "found": grand,
                        "message": f"Subtotal less discount plus GST and charges is {expected:,.2f} but the grand total is {grand:,.2f}.",
                        "action": "Compare the totals with the original invoice."})
    return out


def line_warnings(line: Dict[str, Any], *, previous_price: Optional[float] = None,
                  duplicate: bool = False, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Actionable warnings for one product line (draft or already verified)."""
    w: List[Dict[str, Any]] = []
    add = lambda code, sev, msg, act: w.append({"code": code, "severity": sev, "message": msg, "action": act})  # noqa: E731
    status = expiry_status(line.get("exp_date"), today)
    if status == "expired":
        add("expired", "error", f"Expiry date {line['exp_date']} has already passed.", "Do not stock this item; check the date or reject the line.")
    elif status == "near_expiry":
        add("near_expiry", "warning", f"Expires on {line['exp_date']} (within {NEAR_EXPIRY_DAYS} days).", "Plan to sell it quickly or negotiate with the supplier.")
    if line.get("review_fields"):
        add("low_confidence", "warning", "Some values were read with low confidence.", "Compare them with the original invoice and confirm.")
    sp, pp = line.get("selling_price"), line.get("purchase_price")
    if sp is None:
        add("missing_selling_price", "error", "No selling price. It cannot be activated for POS without one.", "Enter a selling price (or the owner can override to activate at ₹0).")
    elif pp is not None and float(sp) < float(pp):
        add("negative_margin", "warning", "Selling price is below the purchase price.", "Check both prices; this sells at a loss.")
    chg = price_change(previous_price, pp)
    if chg and abs(chg["percent"]) >= PRICE_JUMP_PCT:
        add("price_jump", "warning",
            f"Purchase price changed {chg['percent']:+.1f}% (₹{chg['previous']:g} to ₹{chg['current']:g}).",
            "Confirm the new price with the supplier invoice.")
    if duplicate:
        add("duplicate_in_invoice", "warning", "Another line on this invoice looks like the same product.", "Merge or remove one of them.")
    return w


# ---------------------------------------------------------------------------
# Draft list views (filters)
# ---------------------------------------------------------------------------

VIEWS = ("all", "pending_review", "needs_correction", "ready", "verified", "active")


def matches_view(line: Dict[str, Any], view: str) -> bool:
    """
    pending_review    - draft with values the analysis marked 'needs review'
    needs_correction  - draft missing/invalid required data (name, quantity, purchase price)
    ready             - draft with nothing blocking: can be verified now
    verified / active - already verified; verification and activation are one explicit action, so both
                        show the products that were approved and are in inventory
    """
    status, blocking = line.get("status"), (line.get("missing") or {}).get("blocking", [])
    if view == "verified":                       # explicit approval recorded (verification_status)
        return line.get("verification_status", "APPROVED" if status == "ACTIVE" else "PENDING") == "APPROVED"
    if view == "active":                         # stock really created/updated (inventory_status)
        return line.get("inventory_status", "ACTIVE" if status == "ACTIVE" else "NOT_ADDED") == "ACTIVE"
    if status not in ("DRAFT", "VERIFYING"):
        return view == "all"
    if view == "pending_review":
        return bool(line.get("review_fields"))
    if view == "needs_correction":
        return any(b != "needs_review" for b in blocking)
    if view == "ready":
        return not blocking
    return True


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

async def enrich_lines(db: Any, user_id: str, lines: List[Dict[str, Any]], today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Adds previous price comparison, estimated margin, expiry status and warnings. Read-only."""
    if not lines:
        return lines
    ids = {l["matched_product_id"] for l in lines if l.get("matched_product_id")}
    barcodes = {l["barcode"] for l in lines if l.get("barcode")}
    skus = {l["sku"] for l in lines if l.get("sku")}
    names = {l["name"] for l in lines if l.get("name")}
    products: Dict[str, Dict[str, Any]] = {}
    for field, values in (("id", ids), ("barcode", barcodes), ("sku", skus), ("name", names)):
        if values:
            for p in await db.products.find({"user_id": user_id, field: {"$in": list(values)}}, {"_id": 0}).to_list(5000):
                products[p["id"]] = p
    by = {"id": products, "barcode": {}, "sku": {}, "name": {}}
    for p in products.values():
        for f in ("barcode", "sku", "name"):
            if p.get(f):
                by[f].setdefault(p[f], p)

    per_purchase: Dict[str, List[Dict[str, Any]]] = {}
    for l in lines:
        if l.get("status") in ("DRAFT", "VERIFYING"):
            per_purchase.setdefault(l.get("purchase_id", ""), []).append(l)
    dup_ids = set()
    for group in per_purchase.values():
        for idxs in duplicate_groups(group):
            dup_ids.update(group[i]["id"] for i in idxs)

    for l in lines:
        prod = None
        if l.get("status") == "ACTIVE":
            prod = None                                   # already verified: no "previous price" to compare to
        else:
            prod = by["id"].get(l.get("matched_product_id")) or by["barcode"].get(l.get("barcode")) \
                or by["sku"].get(l.get("sku")) or by["name"].get(l.get("name"))
        prev = prod.get("purchase_price") if prod else None
        l["matched_product"] = ({"id": prod["id"], "name": prod.get("name"), "stock_quantity": prod.get("stock_quantity"),
                                 "unit_price": prod.get("unit_price"), "purchase_price": prev} if prod else None)
        l["price_change"] = price_change(prev, l.get("purchase_price"))
        l["margin"] = margin(l.get("selling_price"), l.get("purchase_price"))
        l["expiry_status"] = expiry_status(l.get("exp_date"), today)
        l["warnings"] = line_warnings(l, previous_price=prev, duplicate=l["id"] in dup_ids, today=today) \
            if l.get("status") != "REJECTED" else []
    return lines


async def log_event(db: Any, user_id: str, *, action: str, actor_id: str = "", purchase_id: str = "",
                    line_id: str = "", product_id: str = "", detail: Optional[Dict[str, Any]] = None) -> None:
    """Audit trail. Best effort by design: a failure to write history must never undo a stock movement."""
    try:
        await db.verification_events.insert_one({
            "id": str(uuid.uuid4()), "user_id": user_id, "action": action, "actor_id": actor_id,
            "purchase_id": purchase_id, "line_id": line_id, "product_id": product_id,
            "detail": detail or {}, "at": _now()})
    except Exception:                                      # pragma: no cover - logged by caller's logger
        pass


async def list_events(db: Any, user_id: str, *, purchase_id: str = "", line_id: str = "") -> List[Dict[str, Any]]:
    flt: Dict[str, Any] = {"user_id": user_id}
    if purchase_id:
        flt["purchase_id"] = purchase_id
    if line_id:
        flt["line_id"] = line_id
    return await db.verification_events.find(flt, {"_id": 0}).sort("at", 1).to_list(2000)


async def dashboard(db: Any, user_id: str) -> Dict[str, Any]:
    """Real counts from the database; every value is 0 for a new business (the UI shows an empty state)."""
    purchases = await db.purchases.find({"user_id": user_id}, {"_id": 0}).to_list(20000)
    lines = await db.purchase_lines.find({"user_id": user_id}, {"_id": 0}).to_list(100000)
    live = [l for l in lines if l.get("status") != "REJECTED"]
    value = 0.0
    value_by_purchase: Dict[str, float] = {}
    for l in live:
        value_by_purchase[l.get("purchase_id", "")] = value_by_purchase.get(l.get("purchase_id", ""), 0.0) + line_net_value(l)
    for p in purchases:
        value += float(p["invoice_total"]) if p.get("invoice_total") not in (None, "") else value_by_purchase.get(p["id"], 0.0)
    return {
        "invoices_uploaded": len(purchases),
        "invoices_processed": sum(1 for p in purchases if p.get("extraction_status") in ("EXTRACTED", "MANUAL")),
        "failed_ai_analysis": sum(1 for p in purchases if p.get("extraction_status") == "FAILED"),
        "products_extracted": sum(1 for l in lines if l.get("extracted")),
        "products_pending_verification": sum(1 for l in lines if l.get("status") in ("DRAFT", "VERIFYING")),
        "products_verified": sum(1 for l in lines if l.get("status") == "ACTIVE"),
        "total_purchase_value": round(value, 2),
        "barcodes_generated": await db.barcode_registry.count_documents({"user_id": user_id}),
    }


async def supplier_intelligence(db: Any, user_id: str) -> List[Dict[str, Any]]:
    """Per supplier: purchase history, total value, frequency and the prices paid per product."""
    purchases = await db.purchases.find({"user_id": user_id}, {"_id": 0}).to_list(20000)
    lines = await db.purchase_lines.find({"user_id": user_id}, {"_id": 0}).to_list(100000)
    by_purchase: Dict[str, List[Dict[str, Any]]] = {}
    for l in lines:
        if l.get("status") != "REJECTED":
            by_purchase.setdefault(l.get("purchase_id", ""), []).append(l)
    groups: Dict[str, Dict[str, Any]] = {}
    for p in purchases:
        key = norm(p.get("supplier_name")) or "unknown"
        g = groups.setdefault(key, {"supplier_name": p.get("supplier_name") or "Unknown supplier", "invoices": 0,
                                    "total_value": 0.0, "dates": [], "products": {}})
        g["invoices"] += 1
        pl = by_purchase.get(p["id"], [])
        g["total_value"] += float(p["invoice_total"]) if p.get("invoice_total") not in (None, "") else sum(line_net_value(l) for l in pl)
        if p.get("purchase_date"):
            g["dates"].append(p["purchase_date"])
        if p.get("supplier_gstin"):
            g["gstin"] = p["supplier_gstin"]
        for l in pl:
            if l.get("purchase_price") is None:
                continue
            prod = g["products"].setdefault(norm(l.get("name")), {"name": l.get("name"), "prices": []})
            prod["prices"].append((p.get("purchase_date") or p.get("created_at", ""), float(l["purchase_price"])))
    out = []
    for g in groups.values():
        dates = sorted(set(g["dates"]))
        gap = None
        if len(dates) >= 2:
            ds = [datetime.strptime(d, "%Y-%m-%d").date() for d in dates]
            gap = round(((ds[-1] - ds[0]).days) / (len(ds) - 1), 1)
        out.append({
            "supplier_name": g["supplier_name"], "gstin": g.get("gstin", ""), "invoices": g["invoices"],
            "total_value": round(g["total_value"], 2), "last_purchase_date": dates[-1] if dates else None,
            "average_days_between_purchases": gap,
            "products": sorted(({"name": p["name"], "purchases": len(p["prices"]),
                                 "last_price": sorted(p["prices"])[-1][1],
                                 "lowest_price": min(x for _, x in p["prices"]),
                                 "highest_price": max(x for _, x in p["prices"])} for p in g["products"].values()),
                               key=lambda r: -r["purchases"])[:50],
        })
    return sorted(out, key=lambda r: -r["total_value"])


# ---------------------------------------------------------------------------
# Learning from the business's OWN corrections (suggestions only, never auto-applied)
# ---------------------------------------------------------------------------

async def record_correction(db: Any, user_id: str, supplier: str, field: str, extracted: str, corrected: str) -> None:
    a, b = norm(extracted), str(corrected or "").strip()
    if not a or not b or a == norm(b):
        return
    key = {"user_id": user_id, "supplier_key": norm(supplier) or "unknown", "field": field, "extracted": a}
    try:
        row = await db.supplier_corrections.find_one(key, {"_id": 0})
        if row:
            await db.supplier_corrections.update_one(key, {"$set": {"corrected": b, "updated_at": _now()},
                                                           "$inc": {"count": 1}})
        else:
            await db.supplier_corrections.insert_one({**key, "corrected": b, "count": 1, "updated_at": _now()})
    except Exception:                                      # pragma: no cover
        pass


async def suggest_corrections(db: Any, user_id: str, supplier: str, items: List[Dict[str, Any]]) -> int:
    """Attach ``suggestions`` to items whose extracted name this business corrected before for the same
    supplier. Scoped by user_id: one business's corrections are never read for another."""
    rows = await db.supplier_corrections.find(
        {"user_id": user_id, "supplier_key": norm(supplier) or "unknown", "field": "name"}, {"_id": 0}).to_list(2000)
    known = {r["extracted"]: r for r in rows}
    n = 0
    for it in items:
        r = known.get(norm(it.get("name")))
        if r and r["corrected"] != it.get("name"):
            it["suggestions"] = {"name": {"value": r["corrected"], "times": r["count"]}}
            n += 1
    return n
