"""
Barcode numbering for Vyastha.

Internal barcodes are EAN-13 numbers in the GS1 "restricted circulation" range
(prefix 2). That range is reserved for in-store / internal use and is never issued to
a manufacturer, so a generated code can NOT be mistaken for (or impersonate) a
manufacturer-assigned GTIN/UPC. EAN-13 is read by every retail scanner and by the
camera scanner already used in Vyastha POS (Html5QrcodeSupportedFormats.EAN_13).

    2 + 11-digit sequence + check digit          e.g. 2000000000017

The sequence is a per-business counter (see purchase_inventory.assign_barcode), so a
barcode is unique inside one business, which is the namespace POS searches in. Two
different businesses may own the same internal number; they never scan against each
other's catalogue.

Existing barcodes (from the invoice, typed by the user, or on a product already) are
never replaced and may be any string; describe_barcode() only reports how it can be
drawn so the label printer can pick a symbology.
"""

from __future__ import annotations

import re

INTERNAL_PREFIX = "2"
MAX_INTERNAL_SEQUENCE = 10**11 - 1


def ean_check_digit(body: str) -> int:
    """GS1 check digit for the digits BEFORE the check digit (12 for EAN-13, 7 for EAN-8)."""
    if not body.isdigit():
        raise ValueError("digits only")
    total = 0
    for position, char in enumerate(reversed(body)):
        total += int(char) * (3 if position % 2 == 0 else 1)
    return (10 - total % 10) % 10


def is_valid_gtin(code: str) -> bool:
    """True for a correctly check-digited EAN-13, UPC-A (12) or EAN-8."""
    return bool(re.fullmatch(r"\d{8}|\d{12}|\d{13}", code or "")) and \
        ean_check_digit(code[:-1]) == int(code[-1])


def build_internal_ean13(sequence: int) -> str:
    if not isinstance(sequence, int) or sequence < 1 or sequence > MAX_INTERNAL_SEQUENCE:
        raise ValueError("sequence out of range")
    body = INTERNAL_PREFIX + str(sequence).zfill(11)
    return body + str(ean_check_digit(body))


def is_internal_ean13(code: str) -> bool:
    return bool(re.fullmatch(r"2\d{12}", code or "")) and is_valid_gtin(code)


def describe_barcode(code: str) -> str:
    """Symbology a label should use for this value: EAN-13 | UPC-A | EAN-8 | CODE-128 | NONE."""
    code = (code or "").strip()
    if not code:
        return "NONE"
    if is_valid_gtin(code):
        return {13: "EAN-13", 12: "UPC-A", 8: "EAN-8"}[len(code)]
    if all(32 <= ord(c) < 127 for c in code):
        return "CODE-128"
    return "UNPRINTABLE"
