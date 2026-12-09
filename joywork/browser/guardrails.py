"""Guardrails: every action the LLM asks for is checked here, in code, first.

Where this sits: between the LLM and the browser. The agent loop passes each
tool call to ``Guardrails.check_action`` before executing it, and the browser
session passes each network request to ``Guardrails.check_request`` before
letting it leave. The LLM cannot talk its way past either check.

The guardrails (numbers match the spec, section 10):
   1. Submit lock        - submission only via request_submit(), only when the
                           mode allows it and the form was verified by code.
   2. Forbidden areas    - never click or load banking / profile / settings.
   3. Domain allowlist   - never navigate off the portal's own domains.
   4. Plan keys only     - the LLM names a KEY; it can never supply a value.
   5. File keys only     - uploads come from the fill plan's file map.
   6. Read-only mode     - discovery and read tasks cannot change anything.
   7. Step limit         - a runaway loop fails instead of wandering.

Sections:
  1. Defaults that apply before any profile exists
  2. Config and Decision
  3. Guardrails: action checks
  4. Guardrails: network checks
  5. Helpers
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urljoin, urlparse

from joywork.browser.snapshot import Element
from joywork.models import FillPlan

# ---------------------------------------------------------------------------
# 1. Defaults that apply before any profile exists
# ---------------------------------------------------------------------------

# Areas the agent must never enter, on any portal, in any mode.
DEFAULT_FORBIDDEN_LABELS = ["profile", "bank", "remit", "payment details", "settings", "users"]
# In read-only mode, controls whose name contains one of these words are refused.
DANGER_VERBS = ["submit", "send", "save", "delete", "remove", "pay", "confirm", "update",
                "approve", "cancel invoice", "void"]
# Direct clicks on these are refused in write mode too: submission has its own tool.
SUBMIT_VERBS = ["submit", "send"]

# Which page controls each plan value type may be written into.
_COMPATIBLE_INPUTS: dict[str, set[str]] = {
    "text": {"input:text", "input:search", "input:", "textarea", "input:tel", "input:email"},
    "date": {"input:date", "input:text", "input:"},
    "decimal": {"input:number", "input:text", "input:"},
    "money": {"input:number", "input:text", "input:"},
    "integer": {"input:number", "input:text", "input:"},
}

# ---------------------------------------------------------------------------
# 2. Config and Decision
# ---------------------------------------------------------------------------


@dataclass
class Decision:
    allowed: bool
    reason: str = ""

    @classmethod
    def ok(cls) -> "Decision":
        return cls(True)

    @classmethod
    def refuse(cls, reason: str) -> "Decision":
        return cls(False, reason)


@dataclass
class GuardrailConfig:
    allowed_domains: list[str]
    mode: Literal["read_only", "write"] = "read_only"
    submit_mode: Literal["dry-run", "confirm", "auto"] = "dry-run"
    forbidden_labels: list[str] = field(default_factory=lambda: list(DEFAULT_FORBIDDEN_LABELS))
    forbidden_url_patterns: list[str] = field(default_factory=list)
    submit_labels: list[str] = field(default_factory=list)  # from the profile, once known
    submit_request: dict[str, str] | None = None  # {method, url_pattern}, once known
    plan: FillPlan | None = None
    # Values a READ task may type into a search box, e.g. {"billing_ref": "PO-1"}.
    search_values: dict[str, str] = field(default_factory=dict)
    # What to do with non-GET requests in read-only mode. "log" until the first
    # headed login shows the portal's real traffic; then "block" + allow patterns.
    non_get_policy: Literal["log", "block"] = "log"
    non_get_allow_patterns: list[str] = field(default_factory=list)
    max_steps: int = 25


# ---------------------------------------------------------------------------
# 3. Guardrails: action checks
# ---------------------------------------------------------------------------


class Guardrails:
    def __init__(self, config: GuardrailConfig) -> None:
        self.config = config
        # "login" relaxes the danger-verb filter only (a login button may be
        # labelled "Submit"); forbidden areas and the allowlist still apply.
        self.phase: Literal["login", "normal"] = "normal"
        # Set by code after it re-reads the filled form and it matches the plan.
        self.verified_invoice: str | None = None
        # Set by code for the single moment of the real submit click.
        self.submit_armed = False

    # -- public entry point ---------------------------------------------------
    def check_action(self, tool: str, args: dict, element: Element | None,
                     current_url: str = "") -> Decision:
        """Decide whether one tool call may run. ``element`` is the target, if any."""
        cfg = self.config

        # Tools with no target and no side effects.
        if tool in ("scroll", "go_back", "done", "fail"):
            return Decision.ok()
        if tool == "wait":
            seconds = args.get("seconds", 0)
            return Decision.ok() if 0 <= seconds <= 3 else Decision.refuse("wait is limited to 3 seconds")

        # Guardrail 1: the submit lock.
        if tool == "request_submit":
            return self._check_submit()

        # Everything below acts on a page element.
        if element is None:
            return Decision.refuse("no element with that number on the current page")
        if element.disabled:
            return Decision.refuse("that element is disabled")

        # Guardrail 2: forbidden areas (all modes, all phases).
        hit = _contains_any(element.name, cfg.forbidden_labels)
        if hit:
            return Decision.refuse(f"forbidden area: '{hit}'")
        if element.href:
            target = urljoin(current_url, element.href)
            verdict = self._check_url(target)
            if not verdict.allowed:
                return verdict

        if tool == "click":
            return self._check_click(element)
        if tool == "fill_secret":
            return self._check_fill_secret(args, element)
        if tool in ("fill_field", "select_option"):
            return self._check_fill(tool, args, element)
        if tool == "check":
            if cfg.mode != "write":
                return Decision.refuse("read-only mode: checkboxes cannot be changed")
            return Decision.ok()
        if tool == "upload_file":
            return self._check_upload(args, element)
        return Decision.refuse(f"unknown tool: {tool}")

    def check_step(self, step_number: int) -> Decision:
        """Guardrail 7: step limit."""
        if step_number > self.config.max_steps:
            return Decision.refuse(f"step limit of {self.config.max_steps} reached")
        return Decision.ok()

    # -- per-tool rules -------------------------------------------------------
    def _check_submit(self) -> Decision:
        cfg = self.config
        if cfg.mode != "write" or cfg.plan is None:
            return Decision.refuse("read-only mode: nothing can be submitted")
        if cfg.submit_mode == "dry-run":
            return Decision.refuse("dry-run mode: the form is left unsubmitted")
        if self.verified_invoice != cfg.plan.invoice_number:
            return Decision.refuse("the filled form has not passed code verification "
                                   "for this invoice")
        return Decision.ok()

    def _check_click(self, element: Element) -> Decision:
        cfg = self.config
        if self.phase == "login":
            return Decision.ok()  # forbidden areas were already checked above
        # Direct clicks on the submit control are never allowed: use request_submit.
        if _equals_any(element.name, cfg.submit_labels) or _has_word(element.name, SUBMIT_VERBS):
            return Decision.refuse("submit controls cannot be clicked directly; "
                                   "call request_submit() when the form is complete")
        # Guardrail 6: read-only mode refuses anything that sounds like a change.
        if cfg.mode == "read_only":
            verb = _has_word(element.name, DANGER_VERBS)
            if verb:
                return Decision.refuse(f"read-only mode: '{verb}' controls are not allowed")
        return Decision.ok()

    def _check_fill_secret(self, args: dict, element: Element) -> Decision:
        if self.phase != "login":
            return Decision.refuse("credentials may only be entered during login")
        if args.get("name") not in ("username", "password"):
            return Decision.refuse("unknown secret name")
        if element.tag != "input" or element.type == "file":
            return Decision.refuse("credentials can only go into a text or password input")
        return Decision.ok()

    def _check_fill(self, tool: str, args: dict, element: Element) -> Decision:
        """Guardrail 4: the LLM supplies a plan KEY, never a value."""
        cfg = self.config
        key = args.get("plan_key", "")
        if element.type in ("password", "file") or element.value == "[secret]":
            return Decision.refuse("that field cannot be filled with a plan value")

        # Read-only mode: only search values (e.g. the PO number) may be typed.
        if cfg.mode == "read_only":
            if tool != "fill_field" or key not in cfg.search_values:
                return Decision.refuse(f"read-only mode: only {sorted(cfg.search_values) or 'no'} "
                                       f"keys may be typed, into a search box")
            if element.kind not in _COMPATIBLE_INPUTS["text"]:
                return Decision.refuse("search values can only go into a text input")
            return Decision.ok()

        # Write mode: the key must exist in the fill plan, and types must agree.
        if cfg.plan is None or key not in cfg.plan.values:
            known = sorted(cfg.plan.values) if cfg.plan else []
            return Decision.refuse(f"'{key}' is not in the fill plan; valid keys: {known}")
        if tool == "select_option":
            return Decision.ok() if element.tag == "select" else Decision.refuse("not a dropdown")
        wanted = cfg.plan.values[key].type
        if element.kind not in _COMPATIBLE_INPUTS[wanted]:
            return Decision.refuse(f"a {wanted} value cannot go into a {element.kind} control")
        return Decision.ok()

    def _check_upload(self, args: dict, element: Element) -> Decision:
        """Guardrail 5: uploads by file key only."""
        cfg = self.config
        if cfg.mode != "write" or cfg.plan is None:
            return Decision.refuse("read-only mode: files cannot be uploaded")
        if args.get("file_key") not in cfg.plan.files:
            return Decision.refuse(f"unknown file key; valid keys: {sorted(cfg.plan.files)}")
        if element.type != "file":
            return Decision.refuse("files can only go into a file input")
        return Decision.ok()

    # -----------------------------------------------------------------------
    # 4. Network checks (called by the browser session for EVERY request)
    # -----------------------------------------------------------------------

    def check_request(self, method: str, url: str, is_navigation: bool) -> Decision:
        cfg = self.config
        method = method.upper()

        # Guardrails 2 + 3 apply to page navigations (not to fonts, images, CDNs).
        if is_navigation:
            verdict = self._check_url(url)
            if not verdict.allowed:
                return verdict

        # Guardrail 1, at the network level: the submit request is blocked unless
        # code has armed it for the one real, verified submit click.
        if cfg.submit_request and self._matches_submit(method, url) and not self.submit_armed:
            return Decision.refuse("submit request blocked (not armed)")

        # Guardrail 6, at the network level.
        if (cfg.mode == "read_only" and cfg.non_get_policy == "block"
                and method not in ("GET", "HEAD", "OPTIONS") and self.phase != "login"
                and not any(fnmatch.fnmatch(url, p) for p in cfg.non_get_allow_patterns)):
            return Decision.refuse(f"read-only mode: {method} request blocked")
        return Decision.ok()

    def _check_url(self, url: str) -> Decision:
        parsed = urlparse(url)
        if parsed.scheme in ("about", "data", "blob", "javascript", ""):
            return Decision.ok()
        host = (parsed.hostname or "").lower()
        if not _host_allowed(host, self.config.allowed_domains):
            return Decision.refuse(f"domain not on the allowlist: {host}")
        for pattern in self.config.forbidden_url_patterns:
            if fnmatch.fnmatch(url, pattern):
                return Decision.refuse(f"forbidden URL: {pattern}")
        return Decision.ok()

    def _matches_submit(self, method: str, url: str) -> bool:
        request = self.config.submit_request or {}
        wanted_method = request.get("method", "").upper()
        pattern = request.get("url_pattern", "")
        return bool(pattern) and fnmatch.fnmatch(url, pattern) and (
            not wanted_method or wanted_method == method)


# ---------------------------------------------------------------------------
# 5. Helpers
# ---------------------------------------------------------------------------


def _host_allowed(host: str, allowed: list[str]) -> bool:
    """Exact host or a subdomain of an allowed domain."""
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in allowed)


def _contains_any(text: str, needles: list[str]) -> str | None:
    lowered = text.lower()
    return next((n for n in needles if n and n.lower() in lowered), None)


def _equals_any(text: str, candidates: list[str]) -> bool:
    return text.strip().lower() in {c.strip().lower() for c in candidates if c}


def _has_word(text: str, words: list[str]) -> str | None:
    """Whole-word match, so 'Updated on' does not trip the 'update' verb."""
    lowered = text.lower()
    return next((w for w in words if re.search(rf"\b{re.escape(w)}\b", lowered)), None)
