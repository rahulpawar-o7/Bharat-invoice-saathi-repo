"""
Unit-aware quantity rules shared by the purchase module.

The set of units that may be fractional is imported from POS (lib.pos_service.FRACTIONAL_UNITS) so that a
quantity accepted when stock is received can always be sold, and one POS would reject can never be received.
Quantities are handled as Decimal with at most 3 decimal places (the same precision POS uses, "milli" units);
floats are only used at the storage boundary, after rounding to those 3 places.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Optional

try:                                    # single source of truth with POS
    from lib.pos_service import FRACTIONAL_UNITS
except Exception:                       # pragma: no cover - POS module unavailable in a stripped deployment
    FRACTIONAL_UNITS = frozenset({
        "kg", "g", "gm", "gram", "grams", "mg", "l", "ltr", "litre", "liter", "ml",
        "m", "mtr", "meter", "metre", "cm", "ft", "feet", "sqft", "sqm",
    })

MAX_DECIMALS = 3
_Q = Decimal("0.001")


def unit_allows_fraction(unit: Any) -> bool:
    return str(unit or "").strip().lower() in FRACTIONAL_UNITS


def to_decimal(value: Any) -> Decimal:
    """Exact decimal for an int/str/float. floats use their shortest repr (0.1 -> Decimal('0.1')), never binary noise."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(str(value).strip().replace(",", ""))


def quantity_problem(qty: Any, unit: Any) -> Optional[str]:
    """None when the quantity is acceptable for this unit, otherwise a user-facing reason."""
    try:
        d = to_decimal(qty)
    except (InvalidOperation, ValueError, TypeError):
        return "Quantity must be a number"
    if d <= 0:
        return "Quantity must be greater than 0"
    if d != d.quantize(_Q):
        return f"Quantity can have at most {MAX_DECIMALS} decimal places"
    if d != d.to_integral_value() and not unit_allows_fraction(unit):
        return (f"Quantity must be a whole number for unit '{str(unit or 'pc')}'. "
                "Choose a unit such as kg, g, l, ml or m for fractional quantities.")
    return None


def normalise(d: Decimal) -> Any:
    """Decimal -> int when whole, else float rounded to 3 places (the value stored in the database)."""
    d = d.quantize(_Q)
    return int(d) if d == d.to_integral_value() else float(d)


def legacy_quantity(qty: Any, unit: Any) -> Decimal:
    """Quantity a legacy (non-POS) invoice moves in stock. Fractional units keep their exact decimals; every other
    unit keeps the historical whole-number truncation, so existing behaviour for pieces/boxes is unchanged."""
    d = to_decimal(qty)
    return d if unit_allows_fraction(unit) else Decimal(int(d))


def stock_apply(stock: Any, delta: Any, *, floor_zero: bool = True) -> Any:
    """stock + delta in exact Decimal (3 places), never below 0 unless asked; returns int when whole, else float."""
    new = to_decimal(stock or 0) + to_decimal(delta)
    if floor_zero and new < 0:
        new = Decimal(0)
    return normalise(new)
