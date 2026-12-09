"""Load and police account configs, portal profiles and their evidence.

Where this sits: the first thing every CLI command calls. It answers three
questions before any browser opens:

  1. Which portal does this account use, and where are its credentials?
  2. Is the portal's profile valid against the contract (profile_schema.json)?
  3. Is the profile COMPLETE and TRUSTED enough for the task being requested?

Sections:
  1. Paths and constants
  2. Account configs and credentials
  3. Profiles (load, validate, save)
  4. Evidence (how we know each profile value) with attached screenshots
  5. Task gating (draft profiles are read-only, etc.)
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema
import yaml

# ---------------------------------------------------------------------------
# 1. Paths and constants
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
ACCOUNTS_DIR = ROOT / "accounts"
PORTALS_DIR = ROOT / "portals"
SCHEMA_PATH = Path(__file__).with_name("profile_schema.json")

# Evidence states, weakest to strongest.
EVIDENCE_ORDER = ["unknown", "inferred", "observed", "verified"]

# Which profile sections each task needs before it may run.
TASK_SECTIONS: dict[str, list[str]] = {
    "login": ["login"],
    "find_billing_record": ["login", "find_billing_record"],
    "read_billing_record": ["login", "find_billing_record", "read_billing_record"],
    "find_existing_invoice": ["login", "invoice_list"],
    "create_invoice": ["login", "find_billing_record", "read_billing_record",
                       "invoice_list", "create_invoice"],
}
# Tasks that change something in the portal.
WRITE_TASKS = {"create_invoice"}


class ProfileError(Exception):
    """The profile or account is missing, invalid, or not allowed to run a task."""


# ---------------------------------------------------------------------------
# 2. Account configs and credentials
# ---------------------------------------------------------------------------


@dataclass
class Account:
    account_id: str
    portal_id: str
    base_url: str
    credentials_ref: str
    browser_profile_dir: str

    def secret(self, name: str) -> str:
        """Fetch a credential from the environment. Never log the return value."""
        if name not in ("username", "password"):
            raise ProfileError(f"unknown secret name: {name!r}")
        key = f"{self.credentials_ref}_{name.upper()}"
        value = os.environ.get(key, "")
        if not value:
            raise ProfileError(f"missing environment variable {key} (set it in .env)")
        return value

    def secret_values(self) -> list[str]:
        """All secret strings, for the redactor. Missing ones are skipped."""
        out = []
        for name in ("username", "password"):
            value = os.environ.get(f"{self.credentials_ref}_{name.upper()}", "")
            if value:
                out.append(value)
        return out


def _expand_env(text: str) -> str:
    """Replace ``${VAR}`` with the environment value; fail loudly if unset."""

    def repl(match: re.Match[str]) -> str:
        value = os.environ.get(match.group(1), "")
        if not value:
            raise ProfileError(f"missing environment variable {match.group(1)} (set it in .env)")
        return value

    return re.sub(r"\$\{(\w+)\}", repl, text)


def load_account(account_id: str, accounts_dir: Path = ACCOUNTS_DIR) -> Account:
    path = accounts_dir / f"{account_id}.yaml"
    if not path.is_file():
        raise ProfileError(f"no account config at {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Account(
        account_id=raw["account_id"],
        portal_id=raw["portal_id"],
        base_url=_expand_env(raw["base_url"]),
        credentials_ref=raw["credentials_ref"],
        browser_profile_dir=raw.get("browser_profile_dir", f".browser/{account_id}"),
    )


# ---------------------------------------------------------------------------
# 3. Profiles
# ---------------------------------------------------------------------------


@dataclass
class Profile:
    """A validated profile plus its evidence sidecar."""

    data: dict[str, Any]
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    directory: Path | None = None

    @property
    def portal_id(self) -> str:
        return self.data["portal_id"]

    @property
    def approved(self) -> bool:
        return self.data["status"] == "approved"

    def get(self, dotted: str, default: Any = None) -> Any:
        """Read a nested value by dotted path, e.g. ``create_invoice.submit.label``."""
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # -- formats, with safe defaults ---------------------------------------
    @property
    def date_format(self) -> str:
        return self.get("formats.date", "YYYY-MM-DD")

    @property
    def decimal_format(self) -> str:
        return self.get("formats.decimal", "1,234.56")


def validate_profile_data(data: dict[str, Any]) -> None:
    """Raise ProfileError listing every schema violation."""
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        lines = [f"  {'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors]
        raise ProfileError("profile does not match the contract:\n" + "\n".join(lines))


def load_profile(portal_id: str, portals_dir: Path = PORTALS_DIR) -> Profile:
    directory = portals_dir / portal_id
    path = directory / "profile.yaml"
    if not path.is_file():
        raise ProfileError(f"no profile at {path}; run discover.py first")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    validate_profile_data(data)
    evidence_path = directory / "evidence.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else {}
    return Profile(data=data, evidence=evidence, directory=directory)


def save_profile(profile: Profile, portals_dir: Path = PORTALS_DIR) -> Path:
    """Validate, then write profile.yaml and evidence.json side by side."""
    validate_profile_data(profile.data)
    directory = portals_dir / profile.portal_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "profile.yaml").write_text(
        yaml.safe_dump(profile.data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    (directory / "evidence.json").write_text(
        json.dumps(profile.evidence, indent=2), encoding="utf-8")
    profile.directory = directory
    return directory


# ---------------------------------------------------------------------------
# 4. Evidence
# ---------------------------------------------------------------------------


def set_evidence(profile: Profile, dotted: str, state: str, *,
                 screenshot: str | None = None, page: str | None = None,
                 note: str | None = None) -> None:
    """Record how we know a profile value, with the screenshot that shows it.

    Screenshots are attached BY PATH (relative to the repo), never embedded, so
    the YAML stays small and readable while every value stays traceable.
    """
    if state not in EVIDENCE_ORDER:
        raise ProfileError(f"unknown evidence state: {state!r}")
    entry: dict[str, Any] = {"state": state}
    if screenshot:
        entry["screenshot"] = screenshot
    if page:
        entry["page"] = page
    if note:
        entry["note"] = note
    profile.evidence[dotted] = entry


def evidence_state(profile: Profile, dotted: str) -> str:
    """Evidence for a path, falling back to its parents, else ``unknown``."""
    parts = dotted.split(".")
    while parts:
        entry = profile.evidence.get(".".join(parts))
        if entry:
            return entry["state"]
        parts.pop()
    return "unknown"


def at_least(state: str, minimum: str) -> bool:
    return EVIDENCE_ORDER.index(state) >= EVIDENCE_ORDER.index(minimum)


# ---------------------------------------------------------------------------
# 5. Task gating
# ---------------------------------------------------------------------------


def require_task(profile: Profile, task: str, mode: str = "dry-run",
                 plan_fields: list[str] | None = None) -> None:
    """Refuse to run ``task`` unless the profile is complete and trusted enough.

    Rules (spec section 7.4):
      * every section the task needs must exist;
      * a draft profile runs read tasks only;
      * dry-run needs each create_invoice field in the plan to be >= observed;
      * auto mode also needs submit and confirmation to be >= observed.
    """
    if task not in TASK_SECTIONS:
        raise ProfileError(f"unknown task: {task!r}")
    missing = [s for s in TASK_SECTIONS[task] if s not in profile.data]
    if missing:
        raise ProfileError(f"profile '{profile.portal_id}' cannot run {task}: "
                           f"missing section(s) {', '.join(missing)}")
    if task not in WRITE_TASKS:
        return
    if not profile.approved:
        raise ProfileError(f"profile '{profile.portal_id}' is a draft; a human must "
                           f"set status: approved before {task} can run")
    for canonical in plan_fields or []:
        path = f"create_invoice.field_map.{canonical}"
        if profile.get(path) is None:
            continue  # the form has no such field; nothing will be typed there
        if not at_least(evidence_state(profile, path), "observed"):
            raise ProfileError(f"{path} has not been observed on the real form yet")
    if mode == "auto":
        for path in ("create_invoice.submit", "create_invoice.confirmation"):
            if not at_least(evidence_state(profile, path), "observed"):
                raise ProfileError(f"auto mode needs {path} to be observed; "
                                   f"run one confirm-mode submit first")


def map_status(status_map: dict[str, str], raw: str) -> str:
    """Translate a portal status word; anything unmapped is ``unknown``."""
    wanted = raw.strip().lower()
    for portal_word, canonical in status_map.items():
        if portal_word.strip().lower() == wanted:
            return canonical
    return "unknown"
