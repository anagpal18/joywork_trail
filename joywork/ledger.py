"""Submission ledger (SQLite): what was attempted, what was submitted, and proof.

Where this sits: consulted before any browser work (never double-submit) and
written at the two critical moments of a submission:

    begin_submit()    -> row state 'submitting'   BEFORE the submit click
    mark_submitted()  -> same row -> 'submitted'  AFTER confirmation is captured

If the process dies between those two calls, the next run finds the 'submitting'
row and reconciles against the portal instead of clicking submit again.

Proof screenshots: every attempt can carry screenshots (pre-submit form,
confirmation page, invoice list). The image files live in ``data/proof/``; the
database stores each file's path and SHA-256, so a screenshot cannot be swapped
later without the mismatch showing. A row cannot become 'submitted' until a
confirmation screenshot has been saved for it.

Sections:
  1. Schema
  2. Ledger class: reads
  3. Ledger class: non-submitting outcomes
  4. Ledger class: the submit state machine
  5. Ledger class: proof screenshots
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from joywork.models import sha256_file

# ---------------------------------------------------------------------------
# 1. Schema
# ---------------------------------------------------------------------------

# States that mean "an invoice is, or may be, in the portal". The partial unique
# index allows at most ONE such row per invoice, enforced by the database itself.
LIVE_STATES = ("submitting", "submitted", "unconfirmed")
PROOF_KINDS = ("pre_submit", "confirmation", "invoice_list")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY,
  account_id TEXT NOT NULL,
  invoice_number TEXT NOT NULL,
  billing_ref TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN
    ('skipped','dry_run_ok','submitting','submitted','failed','unconfirmed')),
  portal_invoice_id TEXT,
  reason TEXT,
  run_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_submit
  ON attempts(account_id, invoice_number)
  WHERE state IN ('submitting','submitted','unconfirmed');

CREATE TABLE IF NOT EXISTS proofs (
  id INTEGER PRIMARY KEY,
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  kind TEXT NOT NULL CHECK (kind IN ('pre_submit','confirmation','invoice_list')),
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""


class LedgerError(Exception):
    """An illegal ledger transition (double submit, missing proof, ...)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, db_path: str | Path = "data/ledger.sqlite",
                 proof_dir: str | Path = "data/proof") -> None:
        self.db_path = Path(db_path)
        self.proof_dir = Path(proof_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -----------------------------------------------------------------------
    # 2. Reads
    # -----------------------------------------------------------------------

    def live_attempt(self, account_id: str, invoice_number: str) -> sqlite3.Row | None:
        """The one row (if any) saying this invoice is or may be in the portal."""
        return self.conn.execute(
            "SELECT * FROM attempts WHERE account_id=? AND invoice_number=? "
            "AND state IN ('submitting','submitted','unconfirmed')",
            (account_id, invoice_number)).fetchone()

    def history(self, account_id: str, invoice_number: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM attempts WHERE account_id=? AND invoice_number=? ORDER BY id",
            (account_id, invoice_number)).fetchall()

    def needs_reconcile(self, account_id: str) -> list[sqlite3.Row]:
        """Rows left half-finished by a crash or a missing confirmation."""
        return self.conn.execute(
            "SELECT * FROM attempts WHERE account_id=? AND state IN ('submitting','unconfirmed')",
            (account_id,)).fetchall()

    def proofs(self, attempt_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM proofs WHERE attempt_id=? ORDER BY id", (attempt_id,)).fetchall()

    # -----------------------------------------------------------------------
    # 3. Non-submitting outcomes (append-only history)
    # -----------------------------------------------------------------------

    def record(self, *, account_id: str, invoice_number: str, billing_ref: str,
               state: str, run_id: str, reason: str = "") -> int:
        """Append a skipped / dry_run_ok / failed row. Never used for live states."""
        if state not in ("skipped", "dry_run_ok", "failed"):
            raise LedgerError(f"record() cannot write state {state!r}; use the submit methods")
        return self._insert(account_id, invoice_number, billing_ref, state, run_id, reason)

    def record_already_in_portal(self, *, account_id: str, invoice_number: str,
                                 billing_ref: str, run_id: str,
                                 portal_invoice_id: str | None, reason: str) -> int:
        """The portal already holds this invoice (matching amount): mark it done.

        No confirmation screenshot exists because we did not submit it in this
        run, so the reason must say where the knowledge came from.
        """
        attempt_id = self._insert(account_id, invoice_number, billing_ref,
                                  "submitted", run_id, reason)
        self.conn.execute("UPDATE attempts SET portal_invoice_id=? WHERE id=?",
                          (portal_invoice_id, attempt_id))
        self.conn.commit()
        return attempt_id

    # -----------------------------------------------------------------------
    # 4. The submit state machine
    #    submitting -> submitted | unconfirmed | failed      (UPDATE in place)
    #    unconfirmed -> submitted | failed                   (via reconcile)
    # -----------------------------------------------------------------------

    def begin_submit(self, *, account_id: str, invoice_number: str,
                     billing_ref: str, run_id: str) -> int:
        """Write the intent row. Call this immediately BEFORE the submit click."""
        try:
            return self._insert(account_id, invoice_number, billing_ref,
                                "submitting", run_id, "")
        except sqlite3.IntegrityError as exc:
            raise LedgerError(f"{invoice_number} already has a live submission; "
                              f"run reconcile instead of submitting again") from exc

    def mark_submitted(self, attempt_id: int, portal_invoice_id: str | None,
                       *, require_proof: bool = True) -> None:
        """Confirmation captured. Requires a saved confirmation screenshot."""
        if require_proof and not any(p["kind"] == "confirmation" for p in self.proofs(attempt_id)):
            raise LedgerError("cannot mark submitted without a confirmation screenshot; "
                              "call add_proof(attempt_id, 'confirmation', ...) first")
        self._transition(attempt_id, ("submitting", "unconfirmed"), "submitted",
                         portal_invoice_id=portal_invoice_id)

    def mark_unconfirmed(self, attempt_id: int, reason: str) -> None:
        """Clicked submit but saw no confirmation. Never retried automatically."""
        self._transition(attempt_id, ("submitting",), "unconfirmed", reason=reason)

    def mark_failed(self, attempt_id: int, reason: str) -> None:
        """Known NOT to be in the portal. Frees the invoice for a new attempt."""
        self._transition(attempt_id, ("submitting", "unconfirmed"), "failed", reason=reason)

    # -----------------------------------------------------------------------
    # 5. Proof screenshots
    # -----------------------------------------------------------------------

    def add_proof(self, attempt_id: int, kind: str, source_path: str | Path) -> Path:
        """Copy a screenshot into data/proof/ and record its path and hash."""
        if kind not in PROOF_KINDS:
            raise LedgerError(f"unknown proof kind: {kind!r}")
        row = self.conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise LedgerError(f"no attempt {attempt_id}")
        source = Path(source_path)
        if not source.is_file():
            raise LedgerError(f"screenshot not found: {source}")
        folder = self.proof_dir / row["account_id"] / _safe(row["invoice_number"])
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"attempt{attempt_id}_{kind}{source.suffix}"
        shutil.copyfile(source, target)
        self.conn.execute(
            "INSERT INTO proofs(attempt_id, kind, path, sha256, created_at) VALUES (?,?,?,?,?)",
            (attempt_id, kind, target.as_posix(), sha256_file(target), _now()))
        self.conn.commit()
        return target

    def verify_proofs(self, attempt_id: int) -> list[str]:
        """Return problems found (missing file, changed hash). Empty = intact."""
        problems = []
        for proof in self.proofs(attempt_id):
            path = Path(proof["path"])
            if not path.is_file():
                problems.append(f"{proof['kind']}: file missing ({path})")
            elif sha256_file(path) != proof["sha256"]:
                problems.append(f"{proof['kind']}: file changed since it was recorded")
        return problems

    # -- internals ----------------------------------------------------------

    def _insert(self, account_id: str, invoice_number: str, billing_ref: str,
                state: str, run_id: str, reason: str) -> int:
        now = _now()
        cursor = self.conn.execute(
            "INSERT INTO attempts(account_id, invoice_number, billing_ref, state, reason, "
            "run_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (account_id, invoice_number, billing_ref, state, reason, run_id, now, now))
        self.conn.commit()
        return int(cursor.lastrowid)

    def _transition(self, attempt_id: int, allowed_from: tuple[str, ...], to_state: str,
                    *, reason: str | None = None, portal_invoice_id: str | None = None) -> None:
        row = self.conn.execute("SELECT state FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if row is None:
            raise LedgerError(f"no attempt {attempt_id}")
        if row["state"] not in allowed_from:
            raise LedgerError(f"attempt {attempt_id} is {row['state']}; cannot move to {to_state}")
        self.conn.execute(
            "UPDATE attempts SET state=?, reason=COALESCE(?, reason), "
            "portal_invoice_id=COALESCE(?, portal_invoice_id), updated_at=? WHERE id=?",
            (to_state, reason, portal_invoice_id, _now(), attempt_id))
        self.conn.commit()


def _safe(name: str) -> str:
    """Make an invoice number safe to use as a folder name."""
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
