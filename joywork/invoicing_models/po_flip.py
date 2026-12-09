"""Business rules for PO-flip portals (invoice against a purchase order).

Where this sits: step C of the per-invoice flow. Input is OUR invoice plus what
code read from the portal (the PO, and any invoice already there with the same
number). Output is either a skip reason or a FILL PLAN: the exact values that
may be typed into the invoice form.

Everything here is plain code. The only LLM involvement is proposing which
invoice line corresponds to which PO line when the wording differs, and that
proposal is checked by ``verify_mapping`` before it is used.

Sections:
  1. Line mapping (deterministic first, LLM proposal second, code verification)
  2. validate()        the skip / proceed decision
  3. build_fill_plan() values formatted for the portal
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from joywork.llm import LLM
from joywork.models import (BillingRecord, ExistingInvoice, FillPlan, Invoice,
                            PlanValue, ValidationOutcome)
from joywork.money import CENT, format_date, format_decimal, money_equal

# ---------------------------------------------------------------------------
# 1. Line mapping: invoice line_id -> PO line index
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def auto_map_lines(invoice: Invoice, record: BillingRecord,
                   methods: dict[int, str] | None = None) -> dict[int, int]:
    """Map the lines code can match by rule; leave the rest unmapped.

    Pass 1: identical description (ignoring case and punctuation).
    Pass 2: a PO line that is the ONLY one with the same unit price.

    ``methods`` (optional) is filled with how each line was paired, so the fill
    plan shown to the human states the basis for every pairing.
    """
    methods = methods if methods is not None else {}
    mapping: dict[int, int] = {}
    used: set[int] = set()
    for line in invoice.line_items:
        for po_line in record.lines:
            if po_line.index not in used and _norm(po_line.description) == _norm(line.description):
                mapping[line.line_id] = po_line.index
                methods[line.line_id] = "same description"
                used.add(po_line.index)
                break
    for line in invoice.line_items:
        if line.line_id in mapping:
            continue
        candidates = [p for p in record.lines if p.index not in used
                      and p.unit_price is not None and money_equal(p.unit_price, line.unit_price)]
        if len(candidates) == 1:
            mapping[line.line_id] = candidates[0].index
            methods[line.line_id] = "only PO line with this unit price"
            used.add(candidates[0].index)
    return mapping


_MAPPING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"pairs": {"type": "array", "items": {
        "type": "object",
        "properties": {"invoice_line_id": {"type": "integer"},
                       "po_line_index": {"type": ["integer", "null"]}},
        "required": ["invoice_line_id", "po_line_index"],
        "additionalProperties": False}}},
    "required": ["pairs"],
    "additionalProperties": False,
}


def propose_line_mapping(llm: LLM, invoice: Invoice, record: BillingRecord,
                         known: dict[int, int]) -> dict[int, int]:
    """Ask the LLM to pair the lines code could not match. Result is UNVERIFIED."""
    todo = [l for l in invoice.line_items if l.line_id not in known]
    if not todo:
        return dict(known)
    taken = set(known.values())
    invoice_text = "\n".join(f"  id {l.line_id}: {l.description} | qty {l.quantity} | "
                             f"unit {l.unit_price}" for l in todo)
    po_text = "\n".join(f"  index {p.index}: {p.description} | qty {p.quantity} | "
                        f"unit {p.unit_price}" for p in record.lines if p.index not in taken)
    answer = llm.structured(
        "You match invoice lines to purchase-order lines that describe the same goods "
        "or service in different words. Use null when no purchase-order line fits; "
        "a wrong match is worse than no match.",
        f"INVOICE LINES:\n{invoice_text}\n\nPURCHASE ORDER LINES:\n{po_text}",
        _MAPPING_SCHEMA)
    mapping = dict(known)
    for pair in answer.get("pairs", []):
        if pair["po_line_index"] is not None:
            mapping[int(pair["invoice_line_id"])] = int(pair["po_line_index"])
    return mapping


def verify_mapping(invoice: Invoice, record: BillingRecord, mapping: dict[int, int]) -> str | None:
    """Code check of a mapping. Returns a skip reason, or None when it holds."""
    po_lines = {p.index: p for p in record.lines}
    billed: dict[int, Decimal] = {}
    for line in invoice.line_items:
        index = mapping.get(line.line_id)
        if index is None:
            return f"invoice line {line.line_id} ('{line.description}') has no matching PO line"
        po_line = po_lines.get(index)
        if po_line is None:
            return f"invoice line {line.line_id} maps to PO line {index}, which does not exist"
        if po_line.unit_price is not None and not money_equal(po_line.unit_price, line.unit_price):
            return (f"invoice line {line.line_id} unit price {line.unit_price} differs from "
                    f"PO line {index} unit price {po_line.unit_price}")
        if po_line.quantity is not None and line.quantity > po_line.quantity:
            return (f"invoice line {line.line_id} quantity {line.quantity} exceeds "
                    f"PO line {index} quantity {po_line.quantity}")
        billed[index] = billed.get(index, Decimal(0)) + line.amount
    # Amount billed against each PO line must fit what is left on that line.
    for index, amount in billed.items():
        po_line = po_lines[index]
        ceiling = po_line.remaining if po_line.remaining is not None else po_line.amount
        if ceiling is not None and amount > ceiling + CENT:
            return f"PO line {index}: billing {amount} exceeds the {ceiling} available"
    return None


# ---------------------------------------------------------------------------
# 2. validate
# ---------------------------------------------------------------------------

_DONE_STATUSES = ("submitted", "approved", "paid")


def validate(invoice: Invoice, record: BillingRecord | None,
             existing: ExistingInvoice | None, mapping: dict[int, int],
             *, date_format: str = "YYYY-MM-DD",
             decimal_format: str = "1,234.56") -> ValidationOutcome:
    """Apply the PO rules in order; the first failure is the skip reason."""
    ref = invoice.billing_ref.value

    # Rule 1: the PO exists.
    if record is None:
        return ValidationOutcome(ok=False, reason=f"PO not found: {ref}")

    # Rule 2: the lines table was read completely (guards every later money check).
    if record.lines and record.total is not None and not record.lines_sum_to_total():
        return ValidationOutcome(ok=False, reason="PO lines do not add up to the PO total; "
                                                  "the record was not read reliably")

    # Rule 3: portal-side duplicate.
    if existing is not None and existing.status != "not_found":
        same_amount = existing.amount is None or money_equal(existing.amount, invoice.total)
        if existing.status in _DONE_STATUSES and same_amount:
            return ValidationOutcome(ok=False, disposition="already_submitted",
                                     reason=f"already in portal with status '{existing.raw_status}'")
        return ValidationOutcome(ok=False, reason=(
            f"needs human: portal already has {invoice.invoice_number} with status "
            f"'{existing.raw_status}' and amount {existing.amount}"))

    # Rule 4: the PO can be invoiced.
    if record.status != "invoiceable":
        return ValidationOutcome(ok=False, reason=f"PO status '{record.raw_status}' "
                                                  f"is {record.status.replace('_', ' ')}")

    # Rule 5: the invoice fits the PO's remaining balance.
    if record.remaining_amount is not None:
        if invoice.total > record.remaining_amount + CENT:
            return ValidationOutcome(ok=False, reason=(
                f"Exceeds PO balance: invoice {invoice.total} > remaining {record.remaining_amount}"))
    elif record.total is not None and invoice.total > record.total + CENT:
        return ValidationOutcome(ok=False, reason=(
            f"Exceeds PO total: invoice {invoice.total} > PO total {record.total} "
            f"(portal shows no remaining balance)"))

    # Rule 6: every invoice line fits a PO line.
    problem = verify_mapping(invoice, record, mapping)
    if problem:
        return ValidationOutcome(ok=False, reason=problem)

    plan = build_fill_plan(invoice, mapping, date_format=date_format, decimal_format=decimal_format)
    return ValidationOutcome(ok=True, disposition="proceed", fill_plan=plan)


# ---------------------------------------------------------------------------
# 3. build_fill_plan
# ---------------------------------------------------------------------------


def build_fill_plan(invoice: Invoice, mapping: dict[int, int], *,
                    date_format: str = "YYYY-MM-DD",
                    decimal_format: str = "1,234.56") -> FillPlan:
    """Turn the invoice into plan keys -> values, formatted for this portal.

    Line keys use the PO line index (``line[2].quantity``) because that is the
    row the value belongs to on a PO-flip form.
    """
    values: dict[str, PlanValue] = {}

    def text(key: str, value: str | None) -> None:
        if value:
            values[key] = PlanValue(value=value, raw=value, type="text")

    def day(key: str, iso: str | None) -> None:
        if iso:
            values[key] = PlanValue(value=format_date(iso, date_format), raw=iso, type="date")

    def number(key: str, value: Decimal, kind: str) -> None:
        places = 2 if kind == "money" else None
        values[key] = PlanValue(value=format_decimal(value, decimal_format, places),
                                raw=format_decimal(value, "1234.56", places), type=kind)

    text("invoice_number", invoice.invoice_number)
    day("invoice_date", invoice.invoice_date)
    day("due_date", invoice.due_date)
    text("payment_terms", invoice.payment_terms)
    text("notes", invoice.notes)
    number("subtotal", invoice.subtotal, "money")
    number("tax", invoice.tax, "money")
    number("total", invoice.total, "money")

    # Several invoice lines may bill the same PO line: combine them per PO line.
    per_po_line: dict[int, dict[str, Any]] = {}
    for line in invoice.line_items:
        slot = per_po_line.setdefault(mapping[line.line_id], {
            "quantity": Decimal(0), "amount": Decimal(0),
            "unit_price": line.unit_price, "description": line.description})
        slot["quantity"] += line.quantity
        slot["amount"] += line.amount
    for index, slot in sorted(per_po_line.items()):
        text(f"line[{index}].description", slot["description"])
        number(f"line[{index}].quantity", slot["quantity"], "decimal")
        number(f"line[{index}].unit_price", slot["unit_price"], "money")
        number(f"line[{index}].amount", slot["amount"], "money")

    return FillPlan(invoice_number=invoice.invoice_number,
                    billing_ref=invoice.billing_ref.value,
                    values=values, files={"invoice_pdf": invoice.source.pdf_path})
