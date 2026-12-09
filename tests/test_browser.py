"""Layer 2 tests: the real browser and agent loop, with a scripted fake LLM.

No live portal and no API key. A handful of static pages are served for the
fake host ``portal.test`` through Playwright request routing, so the domain
allowlist and request blocking are exercised for real. These pages are generic
test fixtures, not a model of any actual portal.

Each test scripts the "LLM" as a list of actions and asserts what the engine
allowed, refused, typed and recorded.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from joywork.browser.agent_loop import LOGIN_TOOLS, READ_TOOLS, WRITE_TOOLS, run_agent
from joywork.browser.guardrails import GuardrailConfig, Guardrails
from joywork.browser.inventory import save_inventory
from joywork.browser.session import BrowserSession, SessionLocked
from joywork.browser.snapshot import take_snapshot
from joywork.llm import ToolCall
from joywork.models import FillPlan, PlanValue
from joywork.trace import Redactor, Tracer

BASE = "http://portal.test"
USERNAME, PASSWORD = "supplier-user-77", "s3cret-Pa55-phrase"

# ---------------------------------------------------------------------------
# Fixture pages
# ---------------------------------------------------------------------------

PAGES = {
    "/login": """<title>Sign in</title><h1>Sign in</h1>
      <form onsubmit="event.preventDefault(); location.href='/home'">
        <label>Username <input name="u" type="text"></label>
        <label>Password <input name="p" type="password"></label>
        <button type="submit">Submit</button>
      </form>""",
    "/home": """<title>Home</title><nav><a href="/orders">Orders</a>
        <a href="/account">My Profile</a><a href="http://elsewhere.test/x">Partner site</a>
        <a href="/login">Sign out</a></nav><h1>Welcome</h1>""",
    "/orders": """<title>Orders</title><h1>Orders</h1>
      <label>Search orders <input id="q" type="text"></label>
      <button onclick="document.getElementById('r').innerText='Result: '+document.getElementById('q').value">Search</button>
      <p id="r"></p>
      <table><thead><tr><th>Order</th><th>Status</th><th>Total</th></tr></thead>
        <tbody><tr><td>ORD-1</td><td>Open</td><td>$100.00</td></tr>
               <tr><td>ORD-2</td><td>Closed</td><td>$250.00</td></tr></tbody></table>
      <button onclick="document.title='DELETED'">Delete</button>""",
    "/account": "<title>Account</title><h1>Bank details</h1>",
    "/form": """<title>New invoice</title><h1>New invoice</h1>
      <label>Invoice Number <input id="num" type="text" required></label>
      <label>Invoice Date <input id="date" type="date"></label>
      <label>Total <input id="total" type="number" step="0.01"></label>
      <label>Attachment <input id="file" type="file"></label>
      <button onclick="fetch('/api/submit',{method:'POST',body:'x'})
        .then(()=>document.title='SUBMITTED').catch(()=>document.title='BLOCKED')">Submit Invoice</button>""",
}


def serve_fixtures(context) -> None:
    """Answer requests for the fake host from PAGES; everything else is aborted."""

    def handler(route):
        url = route.request.url
        if not url.startswith(BASE):
            return route.abort()
        path = url[len(BASE):].split("?")[0] or "/"
        if path == "/api/submit":
            return route.fulfill(status=200, body="ok")
        if path in PAGES:
            return route.fulfill(status=200, content_type="text/html",
                                 body=f"<html><body>{PAGES[path]}</body></html>")
        return route.fulfill(status=404, body="not found")

    context.route("**/*", handler)


# ---------------------------------------------------------------------------
# Scripted fake LLM
# ---------------------------------------------------------------------------


class FakeLLM:
    """Plays back a script. Targets are given by element NAME and resolved to the
    numbered ref from the prompt, exactly as a real model would read it."""

    def __init__(self, script: list[tuple]) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

    def next_action(self, system, user, tools, image_png=None):
        self.prompts.append(user)
        if not self.script:
            return ToolCall("fail", {"reason": "script exhausted"})
        name, target, extra = (self.script.pop(0) + (None, None))[:3]
        args = dict(extra or {})
        if target is not None:
            match = re.search(rf'\[(\d+)\] \S+ "{re.escape(target)}"', user)
            args["ref"] = int(match.group(1)) if match else 999
        return ToolCall(name, args)

    def structured(self, system, user, schema):
        raise AssertionError("not used in these tests")


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    """Yields a function that opens a headless session with given guardrails."""
    opened = []

    def open_session(**config) -> tuple[BrowserSession, Guardrails, Tracer]:
        guardrails = Guardrails(GuardrailConfig(allowed_domains=["portal.test"], **config))
        tracer = Tracer(run_id="test", runs_dir=tmp_path / "runs",
                        redactor=Redactor([USERNAME, PASSWORD]))
        session = BrowserSession(profile_dir=tmp_path / "browser" / "acct", guardrails=guardrails,
                                 tracer=tracer, headless=True, account_id="acct",
                                 prepare_context=serve_fixtures).__enter__()
        opened.append(session)
        return session, guardrails, tracer

    yield open_session
    for session in opened:
        session.__exit__(None, None, None)


def secret(name: str) -> str:
    return {"username": USERNAME, "password": PASSWORD}[name]


def make_plan(tmp_path: Path) -> FillPlan:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-fake")
    return FillPlan(invoice_number="BPS-1", billing_ref="ORD-1", files={"invoice_pdf": str(pdf)},
                    values={"invoice_number": PlanValue(value="BPS-1", raw="BPS-1", type="text"),
                            "invoice_date": PlanValue(value="12/01/2026", raw="2026-12-01", type="date"),
                            "total": PlanValue(value="1,695.00", raw="1695.00", type="money")})


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_login_never_exposes_credentials(env, tmp_path):
    """Secrets are typed by code and appear in no prompt, trace, HTML or snapshot."""
    session, guardrails, tracer = env()
    guardrails.phase = "login"
    session.page.goto(f"{BASE}/login")
    llm = FakeLLM([("fill_secret", "Username", {"name": "username"}),
                   ("fill_secret", "Password", {"name": "password"}),
                   ("scroll", None, {"direction": "down"}),  # extra step: snapshot WITH values
                   ("click", "Submit"),
                   ("done", None, {"result": "logged in"})])
    result = run_agent(session.page, llm, guardrails, tracer, task="login",
                       goal="Log in.", tools=LOGIN_TOOLS, get_secret=secret)

    assert result.status == "done" and session.page.url.endswith("/home")
    # The LLM saw a placeholder where the typed credential sits.
    assert any('value="[secret]"' in prompt for prompt in llm.prompts)
    everything = "\n".join(llm.prompts) + (tracer.run_dir / "trace.jsonl").read_text()
    assert USERNAME not in everything and PASSWORD not in everything


def test_saved_recon_files_are_redacted(env, tmp_path):
    session, guardrails, tracer = env()
    session.page.goto(f"{BASE}/login")
    session.page.get_by_label("Username").fill(USERNAME)
    session.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<p>%s</p>')" % USERNAME)
    files = save_inventory(session.page, tmp_path / "recon", "login page", tracer.redactor)
    assert USERNAME not in Path(files["page"]).read_text(encoding="utf-8")
    assert USERNAME not in Path(files["inventory"]).read_text(encoding="utf-8")
    assert Path(files["screenshot"]).stat().st_size > 0


def test_read_only_refusals_and_allowed_search(env):
    session, guardrails, tracer = env(search_values={"billing_ref": "ORD-1"})
    session.page.goto(f"{BASE}/home")
    llm = FakeLLM([("click", "My Profile"),         # forbidden area
                   ("click", "Partner site"),       # off the allowlist
                   ("click", "Orders"),             # fine
                   ("click", "Delete"),             # danger verb
                   ("fill_field", "Search orders", {"plan_key": "total"}),        # not a search key
                   ("fill_field", "Search orders", {"plan_key": "billing_ref"}),  # fine
                   ("click", "Search"),
                   ("done", None, {"result": "found"})])
    result = run_agent(session.page, llm, guardrails, tracer, task="find",
                       goal="Find ORD-1.", tools=READ_TOOLS)

    refused = [line for line in result.history if "REFUSED" in line]
    assert result.status == "done" and len(refused) == 4
    assert "forbidden area" in refused[0] and "allowlist" in refused[1]
    assert "read-only" in refused[2] and "read-only" in refused[3]
    assert session.page.title() == "Orders"  # the Delete click never ran
    assert "Result: ORD-1" in session.page.inner_text("#r")


def test_write_tools_are_not_offered_to_read_tasks(env):
    session, guardrails, tracer = env()
    session.page.goto(f"{BASE}/form")
    llm = FakeLLM([("upload_file", "Attachment", {"file_key": "invoice_pdf"}),
                   ("fail", None, {"reason": "stop"})])
    result = run_agent(session.page, llm, guardrails, tracer, task="read",
                       goal="x", tools=READ_TOOLS)
    assert "not available in this task" in result.history[0]


def test_network_blocks_navigation_off_domain_and_to_forbidden_urls(env):
    session, _, _ = env(forbidden_url_patterns=["*/account*"])
    session.page.goto(f"{BASE}/home")
    for url in ("http://elsewhere.test/x", f"{BASE}/account"):
        with pytest.raises(Exception):
            session.page.goto(url)
    blocked = [r for r in session.requests if not r["allowed"]]
    assert len(blocked) == 2
    assert "allowlist" in blocked[0]["reason"] and "forbidden URL" in blocked[1]["reason"]


def test_form_fill_uses_plan_values_and_native_formats(env, tmp_path):
    plan = make_plan(tmp_path)
    session, guardrails, tracer = env(mode="write", plan=plan)
    session.page.goto(f"{BASE}/form")
    llm = FakeLLM([("fill_field", "Invoice Number", {"plan_key": "invoice_number"}),
                   ("fill_field", "Invoice Date", {"plan_key": "invoice_date"}),
                   ("fill_field", "Total", {"plan_key": "total"}),
                   ("fill_field", "Total", {"plan_key": "invented_key"}),
                   ("upload_file", "Attachment", {"file_key": "invoice_pdf"}),
                   ("click", "Submit Invoice"),     # direct click: refused
                   ("request_submit", None),        # dry-run: refused
                   ("done", None, {"result": "filled"})])
    result = run_agent(session.page, llm, guardrails, tracer, task="fill",
                       goal="Fill the invoice.", tools=WRITE_TOOLS)

    page = session.page
    assert page.input_value("#num") == "BPS-1"
    assert page.input_value("#date") == "2026-12-01"   # native date control gets ISO
    assert page.input_value("#total") == "1695.00"     # native number control gets plain decimal
    assert page.evaluate("document.getElementById('file').files.length") == 1
    refused = [line for line in result.history if "REFUSED" in line]
    assert len(refused) == 3 and page.title() == "New invoice"  # nothing was submitted


def test_submit_runs_only_through_the_handler_when_verified(env, tmp_path):
    plan = make_plan(tmp_path)
    session, guardrails, tracer = env(mode="write", plan=plan, submit_mode="confirm")
    session.page.goto(f"{BASE}/form")
    calls = []

    def handler():
        calls.append("submit")
        return True, "submitted INV-1"

    llm = FakeLLM([("request_submit", None), ("request_submit", None)])
    guardrails_result = run_agent(session.page, FakeLLM([("request_submit", None),
                                                         ("fail", None, {"reason": "x"})]),
                                  guardrails, tracer, task="s1", goal="x",
                                  tools=WRITE_TOOLS, submit_handler=handler)
    assert calls == [] and "not passed code verification" in guardrails_result.history[0]

    guardrails.verified_invoice = "BPS-1"  # code verified the form
    result = run_agent(session.page, llm, guardrails, tracer, task="s2", goal="x",
                       tools=WRITE_TOOLS, submit_handler=handler)
    assert calls == ["submit"] and result.status == "submitted"


def test_submit_request_is_blocked_at_the_network_until_armed(env):
    session, guardrails, _ = env(mode="write", submit_mode="dry-run",
                                 submit_request={"method": "POST", "url_pattern": "*/api/submit"})
    page = session.page
    page.goto(f"{BASE}/form")
    page.get_by_role("button", name="Submit Invoice").click()  # bypassing the loop on purpose
    page.wait_for_function("document.title !== 'New invoice'")
    assert page.title() == "BLOCKED"

    guardrails.submit_armed = True
    page.get_by_role("button", name="Submit Invoice").click()
    page.wait_for_function("document.title === 'SUBMITTED'")


def test_read_only_block_policy_stops_non_get_requests(env):
    session, _, _ = env(non_get_policy="block")
    page = session.page
    page.goto(f"{BASE}/form")
    page.get_by_role("button", name="Submit Invoice").click()
    page.wait_for_function("document.title !== 'New invoice'")
    assert page.title() == "BLOCKED"
    assert session.non_get_requests()[0]["allowed"] is False


def test_step_limit_fails_the_task(env):
    session, guardrails, tracer = env(max_steps=3)
    session.page.goto(f"{BASE}/home")
    llm = FakeLLM([("scroll", None, {"direction": "down"})] * 10)
    result = run_agent(session.page, llm, guardrails, tracer, task="loop", goal="x")
    assert result.status == "failed" and "step limit" in result.reason and result.steps == 3


def test_done_output_is_validated(env):
    session, guardrails, tracer = env()
    session.page.goto(f"{BASE}/home")
    llm = FakeLLM([("done", None, {"result": "not json"}),
                   ("done", None, {"result": json.dumps({"found": True})})])

    def must_be_json(text: str):
        try:
            json.loads(text)
        except ValueError:
            return "result must be JSON"

    result = run_agent(session.page, llm, guardrails, tracer, task="v", goal="x",
                       validate_done=must_be_json)
    assert result.status == "done" and "REJECTED" in result.history[0]


def test_one_session_per_account(env, tmp_path):
    session, guardrails, _ = env()
    with pytest.raises(SessionLocked):
        BrowserSession(profile_dir=session.profile_dir, guardrails=guardrails,
                       headless=True, account_id="acct").__enter__()


def test_inventory_reads_tables_and_fields(env, tmp_path):
    session, _, tracer = env()
    session.page.goto(f"{BASE}/orders")
    files = save_inventory(session.page, tmp_path / "recon", "Orders", tracer.redactor)
    data = json.loads(Path(files["inventory"]).read_text())
    assert data["tables"][0]["headers"] == ["Order", "Status", "Total"]
    assert data["tables"][0]["row_count"] == 2
    assert data["tables"][0]["sample_rows"][0] == ["ORD-1", "Open", "$100.00"]
    assert "Search orders" in [f["label"] for f in data["fields"]]
    assert {"Search", "Delete"} <= set(data["buttons"])


def test_snapshot_gives_row_context_and_marks_required(env):
    session, _, _ = env()
    session.page.goto(f"{BASE}/form")
    snap = take_snapshot(session.page)
    number = next(e for e in snap.elements if e.name == "Invoice Number")
    assert number.required and number.kind == "input:text"
    assert any(e.type == "file" for e in snap.elements)
