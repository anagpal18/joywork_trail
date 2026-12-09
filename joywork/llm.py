"""Thin wrapper around the Claude API. The only file that imports ``anthropic``.

Where this sits: the agent loop asks it "given this page, which ONE tool do you
call next?", and extraction / profile drafting ask it for JSON matching a schema.
Everything else in the engine depends on the small ``LLM`` interface below, so
tests swap in a scripted fake and never touch the network.

API choices (checked against the installed SDK and current Claude docs):
  * Default model ``claude-opus-5-5``; override with env ``JOYWORK_MODEL``.
  * Current models reject forced tool choice, so we use ``tool_choice: auto``
    with ``disable_parallel_tool_use`` (at most one call per step) and
    ``strict: true`` tools (arguments always match the schema).
  * Thinking is adaptive on these models; depth is set by ``effort`` only.
  * Server-side refusal fallback is on by default (``fallbacks="default"``).
  * No secrets are ever passed in: callers redact prompts before calling.

Sections:
  1. Interface (ToolCall, LLM protocol)
  2. ClaudeLLM
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Protocol

# ---------------------------------------------------------------------------
# 1. Interface
# ---------------------------------------------------------------------------

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    """The model refused, was cut off, or returned something unusable."""


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    rationale: str = ""  # any text the model wrote alongside the call


class LLM(Protocol):
    def next_action(self, system: str, user: str, tools: list[dict[str, Any]],
                    image_png: bytes | None = None) -> ToolCall | None:
        """Return the single tool call for this step, or None if none was made."""

    def structured(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        """Return JSON matching ``schema``."""


# ---------------------------------------------------------------------------
# 2. ClaudeLLM
# ---------------------------------------------------------------------------


class ClaudeLLM:
    def __init__(self, model: str | None = None, effort: str | None = None) -> None:
        import anthropic  # imported lazily so tests need no SDK configuration

        self._anthropic = anthropic
        # A blank ANTHROPIC_API_KEY= line in .env would otherwise be treated as a
        # (bad) key and hide a working `ant auth login` profile.
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            if os.environ.get(name, None) == "":
                del os.environ[name]
        # Zero-argument client: picks up ANTHROPIC_API_KEY or an `ant auth login` profile.
        self.client = anthropic.Anthropic()
        self.model = model or os.environ.get("JOYWORK_MODEL") or DEFAULT_MODEL
        self.effort = effort or os.environ.get("JOYWORK_EFFORT") or "medium"

    # -- one browser step: exactly one tool call ----------------------------
    def next_action(self, system: str, user: str, tools: list[dict[str, Any]],
                    image_png: bytes | None = None) -> ToolCall | None:
        content: list[dict[str, Any]] = []
        if image_png is not None:
            import base64

            content.append({"type": "image", "source": {
                "type": "base64", "media_type": "image/png",
                "data": base64.standard_b64encode(image_png).decode("ascii")}})
        content.append({"type": "text", "text": user})

        response = self._create(
            system=system,
            messages=[{"role": "user", "content": content}],
            tools=[{**tool, "strict": True} for tool in tools],
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            # Thinking is always on for current models and counts against this
            # ceiling, so it must be generous even though the reply is one call.
            max_tokens=16000,
        )
        rationale = " ".join(b.text for b in response.content if b.type == "text").strip()
        for block in response.content:
            if block.type == "tool_use":
                return ToolCall(name=block.name, input=dict(block.input), rationale=rationale)
        return None  # the loop re-prompts; `auto` does not guarantee a call

    # -- JSON matching a schema (extraction, profile drafting, line mapping) -
    def structured(self, system: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
        response = self._create(
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": self.effort,
                           "format": {"type": "json_schema", "schema": schema}},
            max_tokens=16000,
        )
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError("model did not return valid JSON") from exc

    # -- shared request path ------------------------------------------------
    def _create(self, **kwargs: Any) -> Any:
        kwargs.setdefault("output_config", {"effort": self.effort})
        try:
            response = self.client.beta.messages.create(
                model=self.model, betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        except self._anthropic.AuthenticationError as exc:
            raise LLMError("Claude credentials missing or invalid: set ANTHROPIC_API_KEY "
                           "in .env or run `ant auth login`") from exc
        except self._anthropic.RateLimitError as exc:
            raise LLMError("Claude rate limit reached; try again shortly") from exc
        except self._anthropic.APIStatusError as exc:
            raise LLMError(f"Claude API error {exc.status_code}: {exc.message}") from exc
        except self._anthropic.APIConnectionError as exc:
            raise LLMError("could not reach the Claude API") from exc
        # Always check why the model stopped before reading its content.
        if response.stop_reason == "refusal":
            raise LLMError("the model declined this request")
        if response.stop_reason == "max_tokens":
            raise LLMError("the model's reply was cut off (max_tokens)")
        return response
