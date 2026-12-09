"""Money, quantity and date helpers.

Where this sits: used by extraction checks, PO validation, the fill plan and the
pre-submit form check. Every amount in the system passes through here so that we
never compare floats and never let the LLM reformat a value.

Canonical forms inside the engine:
  * amounts / quantities -> ``decimal.Decimal`` (stored on disk as strings)
  * dates                -> ISO ``YYYY-MM-DD`` strings

Portal forms (what gets typed into, or read from, a page) are described by the
profile's ``formats`` section, e.g. ``{date: "MM/DD/YYYY", decimal: "1,234.56"}``.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

# Rounding slack allowed when comparing two money values (one cent).
CENT = Decimal("0.01")

# ---------------------------------------------------------------------------
# Decimals
# ---------------------------------------------------------------------------

# Profile decimal formats we understand, mapped to (thousands sep, decimal sep).
_DECIMAL_STYLES = {
    "1,234.56": (",", "."),
    "1234.56": ("", "."),
    "1.234,56": (".", ","),
    "1234,56": ("", ","),
    "1 234,56": (" ", ","),
}


def parse_decimal(text: str | int | Decimal, style: str = "1,234.56") -> Decimal:
    """Turn portal or PDF text such as ``"$1,295.00"`` into a Decimal.

    Raises ``ValueError`` when the text is not a number, so callers skip the
    invoice instead of working with a guess.
    """
    if isinstance(text, Decimal):
        return text
    if isinstance(text, int):
        return Decimal(text)
    if style not in _DECIMAL_STYLES:
        raise ValueError(f"unknown decimal style: {style!r}")
    thousands, point = _DECIMAL_STYLES[style]

    raw = str(text).strip()
    # Accounting negatives: "(12.00)" means -12.00.
    negative = raw.startswith("(") and raw.endswith(")")
    # Drop currency symbols, letters and spaces; keep digits, separators, sign.
    cleaned = re.sub(r"[^\d,.\-]", "", raw)
    if thousands:
        cleaned = cleaned.replace(thousands, "")
    if point != ".":
        cleaned = cleaned.replace(point, ".")
    if cleaned in ("", "-", "."):
        raise ValueError(f"not a number: {text!r}")
    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {text!r}") from exc
    return -value if negative else value


def format_decimal(value: Decimal, style: str = "1,234.56", places: int | None = 2) -> str:
    """Format a Decimal the way the portal expects it to be typed.

    ``places=None`` keeps the value's own precision (used for quantities such as
    ``4`` or ``1.5``); money uses two places.
    """
    if style not in _DECIMAL_STYLES:
        raise ValueError(f"unknown decimal style: {style!r}")
    thousands, point = _DECIMAL_STYLES[style]
    if places is None:
        text = format(value.normalize(), "f")
    else:
        text = format(value.quantize(Decimal(1).scaleb(-places)), "f")
    whole, _, frac = text.partition(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    if thousands:
        whole = re.sub(r"(?<=\d)(?=(\d{3})+$)", thousands, whole)
    return sign + whole + (point + frac if frac else "")


def money_equal(a: Decimal, b: Decimal, tolerance: Decimal = CENT) -> bool:
    """True when two amounts match within the rounding tolerance."""
    return abs(a - b) <= tolerance


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

# Profile date tokens -> strptime/strftime codes.
_DATE_TOKENS = [("YYYY", "%Y"), ("MMM", "%b"), ("MM", "%m"), ("DD", "%d"), ("YY", "%y")]


def _strf(pattern: str) -> str:
    """Convert a profile date pattern (``MM/DD/YYYY``) to a strftime pattern."""
    out = pattern
    for token, code in _DATE_TOKENS:
        out = out.replace(token, code)
    return out


def parse_date(text: str, pattern: str = "YYYY-MM-DD") -> date:
    """Parse portal date text using the profile's date pattern."""
    return datetime.strptime(text.strip(), _strf(pattern)).date()


def format_date(iso: str | date, pattern: str = "YYYY-MM-DD") -> str:
    """Format a canonical ISO date the way the portal expects it."""
    value = iso if isinstance(iso, date) else date.fromisoformat(iso)
    return value.strftime(_strf(pattern))
