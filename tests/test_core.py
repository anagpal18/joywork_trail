"""Layer 1 tests: pure logic, no browser, no network, no API key.

Covers money parsing, invoice checks, the profile contract and task gating, the
ledger state machine (including the crash window and proof screenshots), the PO
rules, the action guardrails, and the "no portal names in the engine" rule.
"""

from __future__ import annotations

import shutil
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from joywork import profiles
from joywork.browser.guardrails import GuardrailConfig, Guardrails
from joywork.browser.snapshot import Element
from joywork.invoicing_models import po_flip
from joywork.ledger import Ledger, LedgerError
from joywork.models import (BillingLine, BillingRecord, BillingRef, ExistingInvoice, FillPlan,
                            Invoice, LineItem, PlanValue, Review, Source, sha256_file)
from joywork.money import format_date, format_decimal, parse_date, parse_decimal
from joywork.review import render_review
from joywork.trace import Redactor

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Shared builders
# ---------------------------------------------------------------------------


def make_invoice(tmp_path: Path, **overrides) -> Invoice:
    pdf = tmp_path / "BPS-1.pdf"
    pdf.write_bytes(b"%PDF-fake")
    data = dict(
        invoice_number="BPS-1", account_id="acme__portal",
        billing_ref=BillingRef(type="purchase_order", value="PO-100"),
        invoice_date="2026-12-01", due_date="2026-12-31", payment_terms="Net 30",
        line_items=[
            LineItem(line_id=1, description="Pump replacement", quantity=Decimal("1"),
                     unit_price=Decimal("1295.00"), amount=Decimal("1295.00")),
            LineItem(line_id=2, description="Labor", quantity=Decimal("4"),
                     unit_price=Decimal("100.00"), amount=Decimal("400.00"))],
        subtotal=Decimal("1695.00"), tax=Decimal("0"), total=Decimal("1695.00"),
        source=Source(pdf_path=pdf.as_posix(), pdf_sha256=sha256_file(pdf)),
        review=Review(status="approved", approved_sha256=sha256_file(pdf)))
    data.update(overrides)
    return Invoice(**data)


def make_record(**overrides) -> BillingRecord:
    data = dict(ref="PO-100", raw_status="Open", status="invoiceable",
                total=Decimal("1695.00"), remaining_amount=Decimal("1695.00"),
                lines=[BillingLine(index=1, description="Variable-speed pump replacement",
                                   quantity=Decimal("1"), unit_price=Decimal("1295.00"),
                                   amount=Decimal("1295.00"), remaining=Decimal("1295.00")),
                       BillingLine(index=2, description="Labor", quantity=Decimal("4"),
                                   unit_price=Decimal("100.00"), amount=Decimal("400.00"),
                                   remaining=Decimal("400.00"))])
    data.update(overrides)
    return BillingRecord(**data)


# ---------------------------------------------------------------------------
# Money and dates
# ---------------------------------------------------------------------------


def test_parse_decimal_handles_portal_formats():
    assert parse_decimal("$1,295.00") == Decimal("1295.00")
    assert parse_decimal("1.295,50", "1.234,56") == Decimal("1295.50")
    assert parse_decimal("(12.00)") == Decimal("-12.00")
    with pytest.raises(ValueError):
        parse_decimal("N/A")


def test_format_round_trips():
    assert format_decimal(Decimal("1295"), "1,234.56") == "1,295.00"
    assert format_decimal(Decimal("1295.5"), "1.234,56") == "1.295,50"
    assert format_decimal(Decimal("4"), "1,234.56", places=None) == "4"
    assert format_date("2026-12-01", "MM/DD/YYYY") == "12/01/2026"
    assert parse_date("01/12/2026", "DD/MM/YYYY").isoformat() == "2026-12-01"


# ---------------------------------------------------------------------------
# Invoice checks and the approval gate
# ---------------------------------------------------------------------------


def test_clean_invoice_passes_checks(tmp_path):
    assert make_invoice(tmp_path).run_checks() == []


def test_bad_arithmetic_is_flagged(tmp_path):
    invoice = make_invoice(tmp_path, total=Decimal("1700.00"))
    assert "subtotal + tax != total" in invoice.run_checks()


def test_changed_pdf_voids_approval(tmp_path):
    invoice = make_invoice(tmp_path)
    assert invoice.is_submittable() == (True, "")
    Path(invoice.source.pdf_path).write_bytes(b"%PDF-edited")
    ok, reason = invoice.is_submittable()
    assert not ok and "changed" in reason


def test_edit_after_approval_blocks_submission(tmp_path):
    invoice = make_invoice(tmp_path)
    invoice.total = Decimal("9999.00")  # hand-edited after a human approved it
    ok, reason = invoice.is_submittable()
    assert not ok and "checks failed after approval" in reason


def test_unapproved_invoice_is_not_submittable(tmp_path):
    invoice = make_invoice(tmp_path, review=Review(status="pending"))
    assert invoice.is_submittable()[0] is False


# ---------------------------------------------------------------------------
# Profile contract and task gating
# ---------------------------------------------------------------------------


def test_work_order_fixture_validates():
    """The contract is portal-neutral: a non-PO profile loads unchanged."""
    profile = profiles.load_profile("_example_work_order")
    assert profile.data["invoicing_model"] == "work_order"
    assert profile.decimal_format == "1.234,56"


def test_invalid_profile_is_rejected():
    with pytest.raises(profiles.ProfileError):
        profiles.validate_profile_data({"portal_id": "x", "status": "maybe"})


def test_draft_profile_is_read_only():
    profile = profiles.load_profile("_example_work_order")
    profiles.require_task(profile, "read_billing_record")  # allowed
    with pytest.raises(profiles.ProfileError):
        profiles.require_task(profile, "create_invoice")  # no create_invoice section


def _approved_profile() -> profiles.Profile:
    data = yaml.safe_load((ROOT / "portals/_example_work_order/profile.yaml").read_text())
    data["create_invoice"] = {
        "entry": {"role": "button", "name": "New Invoice"},
        "field_map": {"invoice_number": {"label": "Invoice No", "type": "text"}},
        "submit": {"label": "Send"}}
    profiles.validate_profile_data(data)
    return profiles.Profile(data=data)


def test_write_task_needs_approval_and_evidence():
    profile = _approved_profile()
    with pytest.raises(profiles.ProfileError, match="draft"):
        profiles.require_task(profile, "create_invoice")
    profile.data["status"] = "approved"
    with pytest.raises(profiles.ProfileError, match="not been observed"):
        profiles.require_task(profile, "create_invoice", plan_fields=["invoice_number"])
    profiles.set_evidence(profile, "create_invoice.field_map", "observed", screenshot="recon/x.png")
    profiles.require_task(profile, "create_invoice", plan_fields=["invoice_number"])
    with pytest.raises(profiles.ProfileError, match="auto mode"):
        profiles.require_task(profile, "create_invoice", mode="auto")


def test_unmapped_status_is_unknown():
    assert profiles.map_status({"Open": "invoiceable"}, " open ") == "invoiceable"
    assert profiles.map_status({"Open": "invoiceable"}, "On Hold") == "unknown"


def test_review_page_links_screenshots():
    profile = _approved_profile()
    profile.directory = ROOT / "portals" / "_example_work_order"
    profiles.set_evidence(profile, "login", "verified", screenshot="recon/x/login.png")
    page = render_review(profile)
    assert "VERIFIED" in page and "login.png" in page


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


@pytest.fixture
def ledger(tmp_path):
    book = Ledger(tmp_path / "ledger.sqlite", tmp_path / "proof")
    yield book
    book.close()


KEY = dict(account_id="acme__portal", invoice_number="BPS-1", billing_ref="PO-100")


def _shot(tmp_path: Path, name: str = "shot.png") -> Path:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG fake " + name.encode())
    return path


def test_submit_requires_confirmation_screenshot(ledger, tmp_path):
    attempt = ledger.begin_submit(**KEY, run_id="r1")
    with pytest.raises(LedgerError, match="confirmation screenshot"):
        ledger.mark_submitted(attempt, "INV-9")
    saved = ledger.add_proof(attempt, "confirmation", _shot(tmp_path))
    ledger.mark_submitted(attempt, "INV-9")
    row = ledger.live_attempt(KEY["account_id"], KEY["invoice_number"])
    assert row["state"] == "submitted" and row["portal_invoice_id"] == "INV-9"
    assert saved.is_file() and ledger.verify_proofs(attempt) == []


def test_tampered_screenshot_is_detected(ledger, tmp_path):
    attempt = ledger.begin_submit(**KEY, run_id="r1")
    saved = ledger.add_proof(attempt, "confirmation", _shot(tmp_path))
    saved.write_bytes(b"different image")
    assert "changed" in ledger.verify_proofs(attempt)[0]


def test_no_double_submit(ledger, tmp_path):
    attempt = ledger.begin_submit(**KEY, run_id="r1")
    ledger.add_proof(attempt, "confirmation", _shot(tmp_path))
    ledger.mark_submitted(attempt, "INV-9")
    with pytest.raises(LedgerError, match="live submission"):
        ledger.begin_submit(**KEY, run_id="r2")


def test_crash_between_click_and_confirmation(ledger):
    """Process dies after begin_submit: the next run must reconcile, not resubmit."""
    ledger.begin_submit(**KEY, run_id="r1")  # ...crash here...
    assert len(ledger.needs_reconcile(KEY["account_id"])) == 1
    with pytest.raises(LedgerError):
        ledger.begin_submit(**KEY, run_id="r2")


def test_failed_attempt_frees_the_invoice(ledger):
    attempt = ledger.begin_submit(**KEY, run_id="r1")
    ledger.mark_failed(attempt, "portal showed a validation error")
    ledger.begin_submit(**KEY, run_id="r2")  # allowed again
    assert [r["state"] for r in ledger.history(KEY["account_id"], "BPS-1")] == ["failed", "submitting"]


def test_unconfirmed_is_not_retried(ledger):
    attempt = ledger.begin_submit(**KEY, run_id="r1")
    ledger.mark_unconfirmed(attempt, "no confirmation page")
    with pytest.raises(LedgerError):
        ledger.begin_submit(**KEY, run_id="r2")


def test_record_cannot_write_live_states(ledger):
    ledger.record(**KEY, state="skipped", run_id="r1", reason="PO closed")
    with pytest.raises(LedgerError):
        ledger.record(**KEY, state="submitted", run_id="r1")


# ---------------------------------------------------------------------------
# PO rules
# ---------------------------------------------------------------------------


def _mapping(invoice, record):
    return po_flip.auto_map_lines(invoice, record)


def test_valid_invoice_produces_fill_plan(tmp_path):
    invoice, record = make_invoice(tmp_path), make_record()
    outcome = po_flip.validate(invoice, record, None, _mapping(invoice, record),
                               date_format="MM/DD/YYYY")
    assert outcome.ok and outcome.disposition == "proceed"
    plan = outcome.fill_plan
    assert plan.values["invoice_date"].value == "12/01/2026"
    assert plan.values["invoice_date"].raw == "2026-12-01"
    assert plan.values["line[1].amount"].value == "1,295.00"
    assert plan.values["line[2].quantity"].value == "4"
    assert plan.files == {"invoice_pdf": invoice.source.pdf_path}


def test_auto_mapping_uses_unique_unit_price(tmp_path):
    # "Pump replacement" != "Variable-speed pump replacement", but the price is unique.
    methods: dict[int, str] = {}
    mapping = po_flip.auto_map_lines(make_invoice(tmp_path), make_record(), methods)
    assert mapping == {1: 1, 2: 2}
    assert methods == {1: "only PO line with this unit price", 2: "same description"}


@pytest.mark.parametrize("record_kwargs, expected", [
    (dict(raw_status="Closed", status="not_invoiceable"), "Closed"),
    (dict(raw_status="On Hold", status="unknown"), "unknown"),
    (dict(remaining_amount=Decimal("1000.00")), "Exceeds PO balance"),
    (dict(total=Decimal("9999.00")), "do not add up"),
])
def test_skip_reasons(tmp_path, record_kwargs, expected):
    invoice, record = make_invoice(tmp_path), make_record(**record_kwargs)
    outcome = po_flip.validate(invoice, record, None, _mapping(invoice, record))
    assert not outcome.ok and expected in outcome.reason


def test_missing_po_is_skipped(tmp_path):
    outcome = po_flip.validate(make_invoice(tmp_path), None, None, {})
    assert not outcome.ok and "PO not found" in outcome.reason


def test_unmapped_line_is_skipped(tmp_path):
    invoice, record = make_invoice(tmp_path), make_record()
    outcome = po_flip.validate(invoice, record, None, {1: 1})
    assert not outcome.ok and "no matching PO line" in outcome.reason


def test_line_over_remaining_is_skipped(tmp_path):
    invoice = make_invoice(tmp_path)
    record = make_record()
    record.lines[1].remaining = Decimal("100.00")
    outcome = po_flip.validate(invoice, record, None, _mapping(invoice, record))
    assert not outcome.ok and "exceeds" in outcome.reason


def test_duplicate_handling(tmp_path):
    invoice, record = make_invoice(tmp_path), make_record()
    same = ExistingInvoice(invoice_number="BPS-1", raw_status="Received",
                           status="submitted", amount=Decimal("1695.00"))
    assert po_flip.validate(invoice, record, same, {}).disposition == "already_submitted"
    rejected = same.model_copy(update={"status": "rejected", "raw_status": "Rejected"})
    outcome = po_flip.validate(invoice, record, rejected, {})
    assert outcome.disposition == "skip" and "needs human" in outcome.reason
    wrong_amount = same.model_copy(update={"amount": Decimal("10.00")})
    assert "needs human" in po_flip.validate(invoice, record, wrong_amount, {}).reason


# ---------------------------------------------------------------------------
# Guardrails (action checks; network checks are in test_browser.py)
# ---------------------------------------------------------------------------


def el(name: str, tag: str = "button", type_: str = "", **extra) -> Element:
    return Element(ref=1, tag=tag, type=type_, name=name, **extra)


def plan() -> FillPlan:
    return FillPlan(invoice_number="BPS-1", billing_ref="PO-100", files={"invoice_pdf": "x.pdf"},
                    values={"invoice_number": PlanValue(value="BPS-1", raw="BPS-1", type="text"),
                            "total": PlanValue(value="1,695.00", raw="1695.00", type="money")})


def guard(**config) -> Guardrails:
    return Guardrails(GuardrailConfig(allowed_domains=["portal.test"], **config))


def test_forbidden_area_refused_in_every_mode_and_phase():
    for mode in ("read_only", "write"):
        g = guard(mode=mode, plan=plan())
        g.phase = "login"
        assert not g.check_action("click", {"ref": 1}, el("Bank Details")).allowed
        assert not g.check_action("click", {"ref": 1}, el("My Profile", tag="a")).allowed


def test_read_only_refuses_danger_verbs_but_not_lookalikes():
    g = guard()
    assert not g.check_action("click", {"ref": 1}, el("Delete")).allowed
    assert not g.check_action("click", {"ref": 1}, el("Save changes")).allowed
    assert g.check_action("click", {"ref": 1}, el("Search")).allowed
    assert g.check_action("click", {"ref": 1}, el("Recently updated orders", tag="a")).allowed


def test_login_button_named_submit_is_allowed_only_during_login():
    g = guard()
    assert not g.check_action("click", {"ref": 1}, el("Submit")).allowed
    g.phase = "login"
    assert g.check_action("click", {"ref": 1}, el("Submit")).allowed


def test_secrets_only_during_login():
    g = guard()
    field = el("Password", tag="input", type_="password")
    assert not g.check_action("fill_secret", {"ref": 1, "name": "password"}, field).allowed
    g.phase = "login"
    assert g.check_action("fill_secret", {"ref": 1, "name": "password"}, field).allowed
    assert not g.check_action("fill_secret", {"ref": 1, "name": "api_key"}, field).allowed


def test_read_only_typing_is_limited_to_search_values():
    g = guard(search_values={"billing_ref": "PO-100"})
    box = el("Search", tag="input", type_="text")
    assert g.check_action("fill_field", {"ref": 1, "plan_key": "billing_ref"}, box).allowed
    assert not g.check_action("fill_field", {"ref": 1, "plan_key": "total"}, box).allowed


def test_plan_keys_only_and_type_compatibility():
    g = guard(mode="write", plan=plan())
    text_box = el("Invoice Number", tag="input", type_="text")
    date_box = el("Invoice Date", tag="input", type_="date")
    assert g.check_action("fill_field", {"ref": 1, "plan_key": "invoice_number"}, text_box).allowed
    assert not g.check_action("fill_field", {"ref": 1, "plan_key": "made_up"}, text_box).allowed
    assert not g.check_action("fill_field", {"ref": 1, "plan_key": "total"}, date_box).allowed
    password = el("Password", tag="input", type_="password")
    assert not g.check_action("fill_field", {"ref": 1, "plan_key": "invoice_number"}, password).allowed


def test_file_keys_only():
    g = guard(mode="write", plan=plan())
    file_input = el("Attachment", tag="input", type_="file")
    assert g.check_action("upload_file", {"ref": 1, "file_key": "invoice_pdf"}, file_input).allowed
    assert not g.check_action("upload_file", {"ref": 1, "file_key": "C:/secrets.txt"}, file_input).allowed
    assert not guard().check_action("upload_file", {"ref": 1, "file_key": "invoice_pdf"}, file_input).allowed


def test_submit_lock():
    button = el("Submit Invoice")
    # Direct clicks are refused in write mode, whatever the submit mode.
    g = guard(mode="write", plan=plan(), submit_mode="auto")
    assert not g.check_action("click", {"ref": 1}, button).allowed
    # request_submit: refused in dry-run, refused until code has verified the form.
    assert not guard(mode="write", plan=plan()).check_action("request_submit", {}, None).allowed
    assert not g.check_action("request_submit", {}, None).allowed
    g.verified_invoice = "SOME-OTHER-INVOICE"
    assert not g.check_action("request_submit", {}, None).allowed
    g.verified_invoice = "BPS-1"
    assert g.check_action("request_submit", {}, None).allowed
    assert not guard().check_action("request_submit", {}, None).allowed  # read-only


def test_links_off_the_allowlist_are_refused():
    g = guard()
    link = el("Partner site", tag="a", href="https://elsewhere.example/x")
    assert not g.check_action("click", {"ref": 1}, link, "https://portal.test/home").allowed
    inside = el("Orders", tag="a", href="/orders")
    assert g.check_action("click", {"ref": 1}, inside, "https://portal.test/home").allowed


def test_step_limit():
    g = guard(max_steps=3)
    assert g.check_step(3).allowed and not g.check_step(4).allowed


# ---------------------------------------------------------------------------
# Secrets and engine neutrality
# ---------------------------------------------------------------------------


def test_redactor_scrubs_nested_structures():
    redactor = Redactor(["hunter2", "bob@acme.test"])
    cleaned = redactor.scrub({"a": "pw=hunter2", "b": ["bob@acme.test", 3]})
    assert "hunter2" not in str(cleaned) and "bob@acme.test" not in str(cleaned)


def test_engine_contains_no_portal_specific_strings():
    """joywork/ must stay generic: portal knowledge belongs in portals/<id>/."""
    banned = ["larkspur", "brightwater", "meridian"]
    for path in (ROOT / "joywork").rglob("*"):
        if path.suffix in (".py", ".json"):
            text = path.read_text(encoding="utf-8").lower()
            for word in banned:
                assert word not in text, f"{word!r} found in {path}"
