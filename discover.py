"""Discovery, stage 1: log into a portal we know nothing about, and look around.

Where this sits: the first command ever run against a new portal. It needs only
the account config (URL + credentials in .env). Nothing about the site is assumed.

What this stage does (READ-ONLY, nothing is submitted or saved in the portal):
  1. Opens a VISIBLE browser at the portal URL.
  2. The LLM finds the login form; code types the credentials (the LLM never
     sees them).
  3. Records the login steps that worked, for the profile's ``login.steps``.
  4. Saves an inventory, the HTML and a screenshot of the landing page to
     ``recon/<portal_id>/``.
  5. Prints every state-changing (non-GET) request the portal made, so we can
     choose the read-only network policy from real traffic.

Later stages (site mapping, probes, profile drafting, replay) build on the files
this stage saves; they are deliberately not written until real pages exist.

Commands:
  python discover.py --account brightwater__larkspur --check-llm   # API smoke test only
  python discover.py --account brightwater__larkspur               # headed login
  python discover.py --account brightwater__larkspur --pause       # keep the window open

Needs: ANTHROPIC_API_KEY (or `ant auth login`), and the portal URL / username /
password in .env.

Sections:
  1. LLM smoke test
  2. Login stage
  3. CLI
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from joywork import profiles
from joywork.browser.agent_loop import LOGIN_TOOLS, TOOLS, run_agent
from joywork.browser.guardrails import GuardrailConfig, Guardrails
from joywork.browser.inventory import save_inventory
from joywork.browser.session import BrowserSession
from joywork.llm import ClaudeLLM, LLMError
from joywork.trace import Redactor, Tracer

# ---------------------------------------------------------------------------
# 1. LLM smoke test: one cheap call of each kind, before any browser opens
# ---------------------------------------------------------------------------


def check_llm(llm: ClaudeLLM) -> bool:
    """Confirm credentials work and the API accepts our tool and JSON schemas."""
    print(f"Model: {llm.model} (effort {llm.effort})")
    try:
        answer = llm.structured(
            "Reply with the requested JSON.", "Set ok to true.",
            {"type": "object", "properties": {"ok": {"type": "boolean"}},
             "required": ["ok"], "additionalProperties": False})
        print(f"  structured output: {answer}")
        call = llm.next_action(
            "You operate a browser. Call exactly one tool.",
            'GOAL:\nClick the "Continue" button.\n\nCURRENT PAGE:\n'
            'INTERACTIVE ELEMENTS:\n[1] button "Continue"', TOOLS)
        print(f"  tool call: {call.name if call else None} {call.input if call else ''}")
        return call is not None and call.name == "click"
    except LLMError as exc:
        print(f"  FAILED: {exc}")
        return False


# ---------------------------------------------------------------------------
# 2. Login stage
# ---------------------------------------------------------------------------

LOGIN_GOAL = (
    "Log in to this portal. If a cookie or consent banner is in the way, dismiss it "
    "first. Enter the username and password with fill_secret, then use the sign-in "
    "control. You are finished when the page shows a logged-in view (for example "
    "navigation, an account name or a sign-out link): call done and say in one "
    "sentence what on the page shows you are logged in. If you are already logged "
    "in, call done straight away. If the portal asks for a verification code or "
    "anything else you were not given, call fail and describe what it asks for.")


def run_login_stage(account: profiles.Account, llm: ClaudeLLM, *, headless: bool,
                    slow_mo_ms: int, pause: bool) -> int:
    host = urlparse(account.base_url).hostname or ""
    recon_dir = Path("recon") / account.portal_id
    redactor = Redactor(account.secret_values())
    tracer = Tracer(redactor=redactor)
    # Read-only guardrails; non-GET requests are logged (not blocked) on this
    # first visit so we can see what the portal really sends.
    guardrails = Guardrails(GuardrailConfig(allowed_domains=[host], mode="read_only",
                                            non_get_policy="log", max_steps=15))
    print(f"Run {tracer.run_id}: opening {host} ({'headless' if headless else 'visible browser'})")

    with BrowserSession(profile_dir=account.browser_profile_dir, guardrails=guardrails,
                        tracer=tracer, headless=headless, slow_mo_ms=slow_mo_ms,
                        account_id=account.account_id) as session:
        page = session.page
        page.goto(account.base_url, wait_until="domcontentloaded")

        # --- LLM-driven login; the relaxed phase ends no matter what happens ---
        guardrails.phase = "login"
        try:
            result = run_agent(page, llm, guardrails, tracer, task="login", goal=LOGIN_GOAL,
                               tools=LOGIN_TOOLS, get_secret=account.secret)
        finally:
            guardrails.phase = "normal"

        print(f"\nLogin: {result.status.upper()} in {result.steps} steps")
        for line in result.history:
            print(f"  {line}")
        print(f"  -> {result.result or result.reason}")

        # --- report anything the guardrails stopped (e.g. an off-domain SSO page) ---
        blocked = [r for r in session.requests if not r["allowed"]]
        for request in blocked:
            print(f"  BLOCKED {request['method']} {request['url']}  ({request['reason']})")

        if result.status == "done":
            # --- record the steps that worked, as the future profile's login.steps ---
            steps = []
            for event in tracer.read_events():
                if event.get("task") != "login" or event.get("decision") != "allowed" \
                        or event.get("outcome") == "error":
                    continue
                if event["tool"] == "fill_secret":
                    steps.append({"fill_secret": {"label": event["target"],
                                                  "secret": event["args"]["name"]}})
                elif event["tool"] == "click":
                    steps.append({"click": {"role": "button", "name": event["target"]}})
            recon_dir.mkdir(parents=True, exist_ok=True)
            (recon_dir / "login_steps.json").write_text(json.dumps(steps, indent=2), encoding="utf-8")

            # --- inventory the landing page (first real evidence about the site) ---
            files = save_inventory(page, recon_dir, "landing", redactor)
            inventory = json.loads(Path(files["inventory"]).read_text(encoding="utf-8"))
            print(f"\nLanding page: {inventory['title']!r}")
            print(f"  headings: {inventory['headings']}")
            print(f"  navigation: {[item['text'] for item in inventory['nav']]}")
            print(f"  tables: {[table['headers'] for table in inventory['tables']]}")
            print(f"  buttons: {inventory['buttons']}")
            print(f"  open frames: {len(page.frames)}, open tabs: {len(session.context.pages)}")
            print(f"  saved: {files['screenshot']}, {files['page']}, {files['inventory']}")

        # --- the portal's state-changing traffic so far ---
        writes = session.non_get_requests()
        print(f"\nNon-GET requests seen: {len(writes)}")
        for request in writes:
            print(f"  {request['method']} {redactor.scrub(request['url'])} [{request['type']}]")

        print(f"\nTrace and step screenshots: {tracer.run_dir.as_posix()}")
        if pause and not headless:
            input("Browser left open so you can look around. Press Enter to close it... ")
    return 0 if result.status == "done" else 1


# ---------------------------------------------------------------------------
# 3. CLI
# ---------------------------------------------------------------------------


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Discover a portal (stage 1: login, read-only).")
    parser.add_argument("--account", required=True, help="account id, e.g. brightwater__larkspur")
    parser.add_argument("--check-llm", action="store_true", help="only test the Claude API, then exit")
    parser.add_argument("--headless", action="store_true", help="hide the browser (default: visible)")
    parser.add_argument("--slow-mo", type=int, default=400, help="ms between actions when visible")
    parser.add_argument("--pause", action="store_true", help="keep the browser open at the end")
    args = parser.parse_args()

    llm = ClaudeLLM()
    if args.check_llm:
        return 0 if check_llm(llm) else 1
    try:
        account = profiles.load_account(args.account)
        account.secret("username"), account.secret("password")  # fail early if unset
    except profiles.ProfileError as exc:
        print(f"Cannot start: {exc}")
        return 2
    return run_login_stage(account, llm, headless=args.headless,
                           slow_mo_ms=args.slow_mo, pause=args.pause)


if __name__ == "__main__":
    sys.exit(main())
