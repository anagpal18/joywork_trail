"""Run tracing: one JSON line per agent step, plus screenshots, with secrets removed.

Where this sits: every browser step calls ``Tracer.step()``. The trace is how a
human audits a run afterwards (``submit_invoices.py trace <run_id>``) and how we
debug a failed step without re-running against the live portal.

Secret safety (three layers):
  * ``Redactor`` replaces every known secret string in anything written to disk
    or sent to the LLM;
  * screenshots mask password inputs and any field code filled with a secret;
  * saved HTML goes through the same redactor.

Sections:
  1. Redactor
  2. Tracer
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# CSS for elements that must be blacked out in every screenshot.
SECRET_SELECTOR = 'input[type="password"], [data-jw-secret]'

# ---------------------------------------------------------------------------
# 1. Redactor
# ---------------------------------------------------------------------------


class Redactor:
    """Replaces known secret values with a placeholder, anywhere in a structure."""

    PLACEHOLDER = "[REDACTED]"

    def __init__(self, secrets: list[str] | None = None) -> None:
        # Longest first so a secret containing another secret is fully removed.
        self._secrets = sorted({s for s in (secrets or []) if s}, key=len, reverse=True)

    def add(self, secret: str) -> None:
        if secret and secret not in self._secrets:
            self._secrets.append(secret)
            self._secrets.sort(key=len, reverse=True)

    def scrub(self, value: Any) -> Any:
        """Return a copy of ``value`` (str / list / dict / other) with secrets removed."""
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, self.PLACEHOLDER)
            return value
        if isinstance(value, dict):
            return {key: self.scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.scrub(item) for item in value]
        return value


# ---------------------------------------------------------------------------
# 2. Tracer
# ---------------------------------------------------------------------------


def new_run_id() -> str:
    """Sortable, unique run id, e.g. ``20261209-141502-3f9a``."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:4]}"


class Tracer:
    def __init__(self, run_id: str | None = None, runs_dir: str | Path = "runs",
                 redactor: Redactor | None = None) -> None:
        self.run_id = run_id or new_run_id()
        self.run_dir = Path(runs_dir) / self.run_id
        self.shots_dir = self.run_dir / "screenshots"
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or Redactor()
        self._trace_path = self.run_dir / "trace.jsonl"
        self._counter = 0

    def step(self, **fields: Any) -> None:
        """Append one event. Typical fields: task, step, url, tool, args,
        decision, reason, rationale, screenshot."""
        event = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}
        with open(self._trace_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(self.redactor.scrub(event), default=str) + "\n")

    def screenshot(self, page: Any, name: str, *, full_page: bool = True) -> Path:
        """Save a PNG with secret fields masked. Returns the file path."""
        self._counter += 1
        path = self.shots_dir / f"{self._counter:03d}_{name}.png"
        page.screenshot(path=str(path), full_page=full_page,
                        mask=[page.locator(SECRET_SELECTOR)])
        return path

    def save_text(self, name: str, text: str) -> Path:
        """Save redacted text (HTML, a report, a fill plan) into the run folder."""
        path = self.run_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.redactor.scrub(text), encoding="utf-8")
        return path

    def read_events(self) -> list[dict[str, Any]]:
        if not self._trace_path.is_file():
            return []
        return [json.loads(line) for line in self._trace_path.read_text(encoding="utf-8").splitlines()]
