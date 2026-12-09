"""PDF invoices -> data/invoices/invoices.json (the stand-in for a database).

Where this sits: step zero. In production these records would come straight
from the client's accounting system; for the trial we read the PDFs we were given.

How it works:
  1. pdfplumber pulls the text out of each PDF.
  2. The LLM returns the invoice as JSON matching a fixed schema.
  3. CODE checks the arithmetic (quantity x price, line sum, subtotal + tax).
  4. Anything that fails is marked ``needs_review`` and can never be submitted.
  5. A HUMAN reads the result and approves each invoice. Approval is tied to the
     PDF's hash, so a changed PDF cancels it.

Commands:
  python extract_invoices.py extract data/invoices/pdf/ --account brightwater__larkspur
  python extract_invoices.py show
  python extract_invoices.py approve BPS-10231        # or: approve --all

Needs: ANTHROPIC_API_KEY (or `ant auth login`) for the ``extract`` command only.

Sections:
  1. Extraction schema and prompt
  2. PDF -> Invoice
  3. invoices.json read / write
  4. Commands
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from joywork.models import BillingRef, Invoice, LineItem, Review, Source, sha256_file
from joywork.money import parse_decimal

INVOICES_JSON = Path("data/invoices/invoices.json")

# ---------------------------------------------------------------------------
# 1. Extraction schema and prompt
# ---------------------------------------------------------------------------

# Amounts are strings on purpose: code parses them as exact decimals.
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["invoice_number", "billing_ref_type", "billing_ref_value", "invoice_date",
                 "due_date", "payment_terms", "currency", "line_items", "subtotal", "tax",
                 "total", "notes"],
    "properties": {
        "invoice_number": {"type": "string"},
        "billing_ref_type": {"type": "string", "enum": ["purchase_order", "work_order", "none"]},
        "billing_ref_value": {"type": "string",
                              "description": "The customer's PO or work order number, exactly as printed"},
        "invoice_date": {"type": "string", "description": "YYYY-MM-DD"},
        "due_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
        "payment_terms": {"type": ["string", "null"]},
        "currency": {"type": "string"},
        "line_items": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["description", "quantity", "unit_price", "amount"],
            "properties": {"description": {"type": "string"}, "quantity": {"type": "string"},
                           "unit_price": {"type": "string"}, "amount": {"type": "string"}}}},
        "subtotal": {"type": "string"},
        "tax": {"type": "string"},
        "total": {"type": "string"},
        "notes": {"type": "string"},
    },
}

EXTRACTION_SYSTEM = (
    "You transcribe a supplier invoice into structured data. Copy every value exactly "
    "as printed; do not compute, round or correct anything, because code checks the "
    "arithmetic afterwards and a 'fixed' number would hide a real problem. Give "
    "amounts as plain digits with a decimal point and no currency symbol. Use an "
    "empty string for text that is absent and null for an absent date or terms.")

# ---------------------------------------------------------------------------
# 2. PDF -> Invoice
# ---------------------------------------------------------------------------


def read_pdf_text(pdf_path: Path) -> str:
    import pdfplumber

    with pdfplumber.open(pdf_path) as pdf:
        return "\n\n".join(page.extract_text() or "" for page in pdf.pages)


def build_invoice(raw: dict[str, Any], pdf_path: Path, account_id: str) -> Invoice:
    """Convert the LLM's JSON into an Invoice and run the code checks."""
    digest = sha256_file(pdf_path)
    invoice = Invoice(
        invoice_number=raw["invoice_number"].strip(),
        account_id=account_id,
        billing_ref=BillingRef(type=raw["billing_ref_type"], value=raw["billing_ref_value"].strip()),
        invoice_date=raw["invoice_date"],
        due_date=raw["due_date"],
        payment_terms=raw["payment_terms"],
        currency=raw["currency"] or "USD",
        line_items=[LineItem(line_id=i, description=item["description"],
                             quantity=parse_decimal(item["quantity"]),
                             unit_price=parse_decimal(item["unit_price"]),
                             amount=parse_decimal(item["amount"]))
                    for i, item in enumerate(raw["line_items"], start=1)],
        subtotal=parse_decimal(raw["subtotal"]),
        tax=parse_decimal(raw["tax"] or "0"),
        total=parse_decimal(raw["total"]),
        notes=raw["notes"],
        source=Source(pdf_path=pdf_path.as_posix(), pdf_sha256=digest),
    )
    failed = invoice.run_checks()
    invoice.review = Review(status="needs_review" if failed else "pending", checks_failed=failed)
    return invoice


def extract_one(llm: Any, pdf_path: Path, account_id: str) -> Invoice:
    text = read_pdf_text(pdf_path)
    if not text.strip():
        raise ValueError("no text layer in this PDF (scanned image?)")
    raw = llm.structured(EXTRACTION_SYSTEM, f"INVOICE TEXT:\n{text}", EXTRACTION_SCHEMA)
    return build_invoice(raw, pdf_path, account_id)


# ---------------------------------------------------------------------------
# 3. invoices.json read / write
# ---------------------------------------------------------------------------


def load_invoices(path: Path = INVOICES_JSON) -> list[Invoice]:
    if not path.is_file():
        return []
    return [Invoice.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def save_invoices(invoices: list[Invoice], path: Path = INVOICES_JSON) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # mode="json" writes Decimals as strings, keeping amounts exact on disk.
    payload = [invoice.model_dump(mode="json") for invoice in invoices]
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 4. Commands
# ---------------------------------------------------------------------------


def cmd_extract(args: argparse.Namespace) -> int:
    from joywork.llm import ClaudeLLM

    pdfs = sorted(Path(args.pdf_dir).glob("*.pdf"))
    if not pdfs:
        print(f"No PDFs found in {args.pdf_dir}")
        return 1
    llm = ClaudeLLM()
    by_pdf = {inv.source.pdf_path: inv for inv in load_invoices()}
    for pdf in pdfs:
        current = by_pdf.get(pdf.as_posix())
        # Never overwrite a human-approved record unless explicitly forced.
        if current and current.review.status == "approved" and not args.force:
            print(f"keep     {pdf.name}: already approved (use --force to re-extract)")
            continue
        try:
            invoice = extract_one(llm, pdf, args.account)
        except Exception as exc:
            print(f"ERROR    {pdf.name}: {exc}")
            continue
        by_pdf[pdf.as_posix()] = invoice
        flag = "REVIEW  " if invoice.review.checks_failed else "ok      "
        print(f"{flag} {pdf.name}: {invoice.invoice_number} -> {invoice.billing_ref.value} "
              f"total {invoice.total}" + (f"  !! {invoice.review.checks_failed}"
                                          if invoice.review.checks_failed else ""))
    save_invoices(list(by_pdf.values()))
    print(f"\nWrote {INVOICES_JSON}. Review it, then run: python extract_invoices.py approve <number>")
    return 0


def cmd_show(_: argparse.Namespace) -> int:
    for inv in load_invoices():
        print(f"{inv.invoice_number:<14} {inv.billing_ref.value:<12} {inv.total:>10} "
              f"{inv.review.status:<13} {'; '.join(inv.review.checks_failed)}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    invoices = load_invoices()
    wanted = set(args.invoice_numbers)
    for inv in invoices:
        if not (args.all or inv.invoice_number in wanted):
            continue
        failed = inv.run_checks()  # re-check: the JSON may have been hand-edited
        if failed:
            inv.review = Review(status="needs_review", checks_failed=failed)
            print(f"NOT approved {inv.invoice_number}: {failed}")
            continue
        inv.review = Review(status="approved", approved_sha256=sha256_file(inv.source.pdf_path))
        print(f"approved     {inv.invoice_number}")
    save_invoices(invoices)
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Extract and review invoices from PDFs.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_extract = sub.add_parser("extract", help="read PDFs with the LLM and run the code checks")
    p_extract.add_argument("pdf_dir")
    p_extract.add_argument("--account", required=True, help="account id, e.g. brightwater__larkspur")
    p_extract.add_argument("--force", action="store_true", help="re-extract approved records too")
    p_extract.set_defaults(func=cmd_extract)

    sub.add_parser("show", help="list extracted invoices and their review status").set_defaults(func=cmd_show)

    p_approve = sub.add_parser("approve", help="mark invoices as human-reviewed")
    p_approve.add_argument("invoice_numbers", nargs="*")
    p_approve.add_argument("--all", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
