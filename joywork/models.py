"""Canonical data shapes the engine speaks, identical for every portal.

Where this sits: everything upstream (PDF extraction, portal reads) is converted
INTO these models, and everything downstream (validation, fill plan, ledger,
report) works only WITH these models. No portal-specific field names appear here.

Sections:
  1. Invoice record        (our side: what we want to bill)
  2. Billing record        (portal side: the PO / work order we bill against)
  3. Fill plan             (the exact values code is allowed to type)
  4. Results               (validation outcome, per-invoice task result)
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from joywork.money import money_equal

# ---------------------------------------------------------------------------
# 1. Invoice record (data/invoices/invoices.json)
# ---------------------------------------------------------------------------


class BillingRef(BaseModel):
    """What the invoice bills against: a PO number, a work order number, ..."""

    type: Literal["purchase_order", "work_order", "none"]
    value: str


class LineItem(BaseModel):
    line_id: int  # stable reference used by the fill plan and the form check
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


class Source(BaseModel):
    pdf_path: str
    pdf_sha256: str


class Review(BaseModel):
    """Human review state. Only ``approved`` + matching hash may be submitted."""

    status: Literal["pending", "needs_review", "approved"] = "pending"
    checks_failed: list[str] = Field(default_factory=list)
    approved_sha256: str | None = None  # PDF hash at the moment a human approved


class Invoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice_number: str
    account_id: str
    billing_ref: BillingRef
    invoice_date: str  # ISO YYYY-MM-DD
    due_date: str | None = None
    payment_terms: str | None = None
    currency: str = "USD"
    line_items: list[LineItem]
    subtotal: Decimal
    tax: Decimal = Decimal("0")
    total: Decimal
    notes: str = ""
    source: Source
    review: Review = Field(default_factory=Review)

    # -- arithmetic checks, run by code after LLM extraction ----------------
    def run_checks(self) -> list[str]:
        """Return the names of every failed consistency check (empty = clean)."""
        failed: list[str] = []
        for line in self.line_items:
            if not money_equal(line.quantity * line.unit_price, line.amount):
                failed.append(f"line {line.line_id}: quantity x unit_price != amount")
        if not money_equal(sum((l.amount for l in self.line_items), Decimal(0)), self.subtotal):
            failed.append("sum of line amounts != subtotal")
        if not money_equal(self.subtotal + self.tax, self.total):
            failed.append("subtotal + tax != total")
        if not self.billing_ref.value.strip():
            failed.append("billing reference is empty")
        if not self.invoice_number.strip():
            failed.append("invoice number is empty")
        if not Path(self.source.pdf_path).is_file():
            failed.append("pdf file not found")
        return failed

    def is_submittable(self) -> tuple[bool, str]:
        """Gate used by the submit flow: approved, PDF unchanged, numbers still add up."""
        if self.review.status != "approved":
            return False, f"review status is {self.review.status}"
        # The JSON may have been edited after approval: check the arithmetic again.
        failed = self.run_checks()
        if failed:
            return False, "checks failed after approval: " + "; ".join(failed)
        pdf = Path(self.source.pdf_path)
        if not pdf.is_file():
            return False, "pdf file not found"
        if sha256_file(pdf) != self.review.approved_sha256:
            return False, "pdf changed since it was approved"
        return True, ""


def sha256_file(path: str | Path) -> str:
    """Hash a file; used to tie approvals and proof screenshots to exact bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 2. Billing record (what we read from the portal)
# ---------------------------------------------------------------------------

RecordStatus = Literal["invoiceable", "not_invoiceable", "unknown"]
PortalInvoiceStatus = Literal["not_found", "submitted", "approved", "rejected", "paid", "unknown"]


class BillingLine(BaseModel):
    index: int  # 1-based position in the portal's lines table
    description: str
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    remaining: Decimal | None = None  # remaining amount, if the portal shows it


class BillingRecord(BaseModel):
    ref: str
    raw_status: str
    status: RecordStatus
    total: Decimal | None = None
    remaining_amount: Decimal | None = None
    lines: list[BillingLine] = Field(default_factory=list)

    def lines_sum_to_total(self) -> bool:
        """Sanity check that the lines table was read completely."""
        if self.total is None or not self.lines or any(l.amount is None for l in self.lines):
            return False
        return money_equal(sum((l.amount for l in self.lines), Decimal(0)), self.total)


class ExistingInvoice(BaseModel):
    """An invoice with our number already present in the portal's list."""

    invoice_number: str
    raw_status: str
    status: PortalInvoiceStatus
    amount: Decimal | None = None


# ---------------------------------------------------------------------------
# 3. Fill plan (the only values that may ever be typed into a form)
# ---------------------------------------------------------------------------

FieldType = Literal["text", "date", "decimal", "money", "integer"]


class PlanValue(BaseModel):
    value: str  # formatted for the portal's text fields (e.g. "12/01/2026", "1,295.00")
    type: FieldType
    # Canonical form (ISO date, plain decimal). Native <input type=date|number>
    # controls only accept this form, whatever the portal displays.
    raw: str


class FillPlan(BaseModel):
    """Flat map of plan keys to values, e.g. ``line[2].quantity``.

    The LLM sees the KEYS and chooses which page element receives which key.
    Code looks up the value and types it. ``files`` works the same way for uploads.
    """

    invoice_number: str
    billing_ref: str
    values: dict[str, PlanValue]
    files: dict[str, str] = Field(default_factory=dict)  # file key -> local path


# ---------------------------------------------------------------------------
# 4. Results
# ---------------------------------------------------------------------------


class ValidationOutcome(BaseModel):
    ok: bool
    reason: str = ""
    # "already_submitted" lets the caller record a portal-side duplicate as done.
    disposition: Literal["proceed", "skip", "already_submitted"] = "skip"
    fill_plan: FillPlan | None = None


class TaskResult(BaseModel):
    invoice_number: str
    state: Literal["skipped", "dry_run_ok", "submitted", "failed", "unconfirmed"]
    reason: str = ""
    portal_invoice_id: str | None = None
