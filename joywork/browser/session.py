"""Browser session: one visible Chromium window per account, with network policing.

Where this sits: opened once per CLI run. It owns the Playwright browser and
routes EVERY network request through the guardrails before it leaves.

Behaviour:
  * HEADED BY DEFAULT, with a short delay between actions, so a human can watch
    what the agent does. Pass ``headless=True`` (CLI: ``--headless``) for
    unattended runs and tests.
  * Persistent profile directory per account, so cookies survive between runs.
  * A lock file guarantees one session per account at a time (guardrail 9).
  * Every request is logged (method, URL, type, decision) for the trace; request
    bodies are never logged.

Sections:
  1. Account lock
  2. BrowserSession
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from joywork.browser.guardrails import Guardrails
from joywork.trace import Tracer

# ---------------------------------------------------------------------------
# 1. Account lock (released by the OS even if the process crashes)
# ---------------------------------------------------------------------------


class SessionLocked(Exception):
    """Another process already has a browser open for this account."""


class _AccountLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._handle.close()
            self._handle = None
            raise SessionLocked(f"another session is using {self.path.stem}") from exc

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._handle.close()
            self._handle = None


# ---------------------------------------------------------------------------
# 2. BrowserSession
# ---------------------------------------------------------------------------


class BrowserSession:
    """Context manager: ``with BrowserSession(...) as session: session.page...``"""

    def __init__(self, *, profile_dir: str | Path, guardrails: Guardrails,
                 tracer: Tracer | None = None, headless: bool = False,
                 slow_mo_ms: int = 250, account_id: str = "account",
                 prepare_context: Any = None) -> None:
        self.profile_dir = Path(profile_dir)
        self.guardrails = guardrails
        self.tracer = tracer
        self.headless = headless
        self.slow_mo_ms = slow_mo_ms
        # Optional hook run before the guardrail route is installed. Tests use it
        # to serve local fixture pages for a fake host, behind the guardrails.
        self._prepare_context = prepare_context
        self._lock = _AccountLock(self.profile_dir.parent / f"{account_id}.lock")
        self._playwright: Any = None
        self.context: Any = None
        self.page: Any = None
        # Every request seen this session: used by discovery to learn the
        # portal's traffic (e.g. does opening the invoice form POST anything?).
        self.requests: list[dict[str, Any]] = []

    # -- lifecycle ------------------------------------------------------------
    def __enter__(self) -> "BrowserSession":
        from playwright.sync_api import sync_playwright

        self._lock.acquire()
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._playwright = sync_playwright().start()
            self.context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=self.headless,
                slow_mo=0 if self.headless else self.slow_mo_ms,  # visible pacing
                viewport={"width": 1366, "height": 900},
                accept_downloads=False,
                # Requests handled by a service worker skip context.route(), which
                # would bypass the submit block and read-only block. Disallow them.
                service_workers="block",
            )
            if self._prepare_context:
                self._prepare_context(self.context)
            # Registered last, so it runs FIRST for every request.
            self.context.route("**/*", self._on_route)
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc_info: Any) -> None:
        try:
            if self.context is not None:
                self.context.close()
        finally:
            if self._playwright is not None:
                self._playwright.stop()
            self._lock.release()
            self.context = self.page = self._playwright = None

    # -- network policing -----------------------------------------------------
    def _on_route(self, route: Any) -> None:
        """Called by Playwright for every request before it is sent."""
        request = route.request
        is_navigation = request.is_navigation_request() and request.frame.parent_frame is None
        decision = self.guardrails.check_request(request.method, request.url, is_navigation)
        entry = {"method": request.method, "url": request.url,
                 "type": request.resource_type, "navigation": is_navigation,
                 "allowed": decision.allowed, "reason": decision.reason}
        self.requests.append(entry)
        if not decision.allowed:
            if self.tracer:
                self.tracer.step(event="request_blocked", **entry)
            route.abort("blockedbyclient")
            return
        # fallback() hands the request to any earlier handler, else to the network.
        route.fallback()

    def non_get_requests(self, since: int = 0) -> list[dict[str, Any]]:
        """State-changing requests seen since index ``since`` of ``self.requests``."""
        return [r for r in self.requests[since:] if r["method"] not in ("GET", "HEAD", "OPTIONS")]
