"""
Scoring of REAL extraction output against ground truth. Pure functions (unit-tested without any AI).

The safety question for an invoice reader is not "how often is it right" but "when it is wrong, does it SAY so".
For every expected product field the outcome is one of:
  correct        value equals the expected value
  flagged_wrong  value differs / is null AND the field is in review_fields (the user will be asked to check it)
  silent_wrong   value differs, is non-null, and is NOT flagged   <- the dangerous outcome
  missed_item    an expected product was not extracted at all
and extracted products that match no expected product are `invented_items`.
Fields listed under "unreadable" in the ground truth must come back null or flagged; a confident value there is silent_wrong.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List

FIELDS = ("name", "quantity", "purchase_price", "unit", "gst_rate", "barcode", "sku")
NUMERIC = {"quantity", "purchase_price", "gst_rate"}


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _same(field: str, got: Any, want: Any) -> bool:
    if got in (None, "") and want in (None, ""):
        return True
    if got in (None, "") or want in (None, ""):
        return False
    if field in NUMERIC:
        try:
            return abs(float(got) - float(want)) < 0.005
        except (TypeError, ValueError):
            return False
    if field == "name":
        return difflib.SequenceMatcher(None, _norm(got), _norm(want)).ratio() >= 0.85
    return _norm(got) == _norm(want)


def match_items(extracted: List[Dict[str, Any]], expected: List[Dict[str, Any]]) -> Dict[int, int]:
    """expected index -> extracted index, greedy by name similarity (>= 0.6) or equal barcode."""
    used, out = set(), {}
    for ei, e in enumerate(expected):
        best, best_score = None, 0.0
        for xi, x in enumerate(extracted):
            if xi in used:
                continue
            score = difflib.SequenceMatcher(None, _norm(x.get("name")), _norm(e.get("name"))).ratio()
            if e.get("barcode") and x.get("barcode") == e["barcode"]:
                score = 1.0
            if score > best_score:
                best, best_score = xi, score
        if best is not None and best_score >= 0.6:
            out[ei] = best
            used.add(best)
    return out


def score_document(extracted: Dict[str, Any], truth: Dict[str, Any]) -> Dict[str, Any]:
    items, expected = extracted.get("items", []), truth.get("items", [])
    unreadable = {(u["item"], u["field"]) for u in truth.get("unreadable", [])}
    matched = match_items(items, expected)
    counts = {"correct": 0, "flagged_wrong": 0, "silent_wrong": 0}
    problems: List[str] = []
    for ei, e in enumerate(expected):
        if ei not in matched:
            continue
        x = items[matched[ei]]
        flags = set(x.get("review_fields") or [])
        for f in FIELDS:
            if f not in e and (ei, f) not in unreadable:
                continue
            want = None if (ei, f) in unreadable else e.get(f)
            got = x.get(f)
            if (ei, f) in unreadable:
                ok = got in (None, "") or f in flags            # unreadable: null, or flagged for review
                counts["correct" if ok else "silent_wrong"] += 1
                if not ok:
                    problems.append(f"item {ei} {f}: unreadable in the source but extracted {got!r} without a flag")
            elif _same(f, got, want):
                counts["correct"] += 1
            elif f in flags or got in (None, ""):
                counts["flagged_wrong"] += 1
            else:
                counts["silent_wrong"] += 1
                problems.append(f"item {ei} {f}: expected {want!r}, got {got!r} (not flagged)")
    invented = [i for i in range(len(items)) if i not in set(matched.values())]
    missed = [ei for ei in range(len(expected)) if ei not in matched]
    total = sum(counts.values()) or 1
    return {**counts, "total_fields": sum(counts.values()), "silent_wrong_rate": counts["silent_wrong"] / total,
            "missed_items": len(missed), "invented_items": len(invented), "problems": problems}


def verdict(score: Dict[str, Any], max_silent_rate: float = 0.0) -> str:
    """PASS only when nothing wrong was presented as reliable and no product was invented."""
    ok = score["silent_wrong_rate"] <= max_silent_rate and score["invented_items"] == 0
    return "PASS" if ok else "FAIL"
