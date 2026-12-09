"""The generic agent loop: snapshot -> ask the LLM -> guardrail -> act -> trace.

Where this sits: every browser task (login fallback, finding a PO, filling the
invoice form, discovery) runs through ``run_agent``. Nothing in here knows about
any particular portal; task-specific knowledge arrives as the ``goal`` and
``hints`` strings and through the guardrail config.

Division of labour on each step:
  * the LLM picks ONE tool and names an element by number and, for fills, a KEY;
  * the guardrails decide whether that is allowed;
  * code performs the action and supplies every value (plan values, credentials,
    file paths), so the LLM never types anything itself.

Each step is stateless for the LLM: it gets the goal, a one-line history of
earlier steps and the current page. That keeps prompts small and means a stale
page from ten steps ago can never be acted on.

Sections:
  1. Tool definitions (what the LLM may call)
  2. Prompts
  3. AgentResult
  4. run_agent (the loop)
  5. Action executor
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from joywork.browser.guardrails import Guardrails
from joywork.browser.snapshot import Element, Snapshot, locator_for, take_snapshot
from joywork.llm import LLM, LLMError
from joywork.trace import Tracer

# ---------------------------------------------------------------------------
# 1. Tool definitions
# ---------------------------------------------------------------------------


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    """Build a strict tool schema (all properties required, no extras)."""
    return {"name": name, "description": description,
            "input_schema": {"type": "object", "properties": properties,
                             "required": list(properties), "additionalProperties": False}}


_REF = {"type": "integer", "description": "Element number from INTERACTIVE ELEMENTS"}

TOOLS: list[dict[str, Any]] = [
    _tool("click", "Click a link, button, tab or other control.", {"ref": _REF}),
    _tool("fill_field",
          "Put a plan value into an input. You choose the element and the plan key; "
          "code types the value. You cannot type free text.",
          {"ref": _REF, "plan_key": {"type": "string", "description": "A key from PLAN KEYS"}}),
    _tool("select_option", "Choose the dropdown option matching a plan value.",
          {"ref": _REF, "plan_key": {"type": "string"}}),
    _tool("check", "Tick a checkbox or radio button.", {"ref": _REF}),
    _tool("fill_secret", "Enter a login credential. Code types it; you never see it.",
          {"ref": _REF, "name": {"type": "string", "enum": ["username", "password"]}}),
    _tool("upload_file", "Attach a file to a file input, by file key.",
          {"ref": _REF, "file_key": {"type": "string", "description": "A key from FILE KEYS"}}),
    _tool("request_submit",
          "Ask code to verify the filled form and submit it. Call only when every "
          "field is filled and the file is attached.", {}),
    _tool("scroll", "Scroll the page.", {"direction": {"type": "string", "enum": ["up", "down"]}}),
    _tool("go_back", "Go back to the previous page.", {}),
    _tool("wait", "Wait for the page to update.",
          {"seconds": {"type": "integer", "enum": [1, 2, 3]}}),
    _tool("done", "The goal is achieved. Give the result requested in the goal.",
          {"result": {"type": "string"}}),
    _tool("fail", "The goal cannot be achieved. Explain why; never invent data.",
          {"reason": {"type": "string"}}),
]

# Tool subsets, so a read task is never even offered a write tool.
READ_TOOLS = {"click", "fill_field", "scroll", "go_back", "wait", "done", "fail"}
LOGIN_TOOLS = READ_TOOLS | {"fill_secret"}
WRITE_TOOLS = {t["name"] for t in TOOLS} - {"fill_secret"}

# ---------------------------------------------------------------------------
# 2. Prompts
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You operate a web browser to carry out one task on a vendor portal.

On every turn you receive the goal, a short history of your earlier steps and the
current page: a numbered list of interactive elements plus the visible text. Reply
by calling exactly one tool. A brief sentence of reasoning before the call is welcome.

How this system works:
- You never type values. To fill a field, name the element and a plan key; code
  supplies and types the value. Credentials and files work the same way.
- Code checks every action. If an action is refused you will see why in the
  history; choose a different action rather than repeating it.
- Stay within the task. Do not open account, banking, profile or settings areas.
- If the page needs information that is not available as a plan key, call fail
  and say what is missing. Do not guess or work around it.
- Call done as soon as the goal is met, with the result the goal asks for."""


def build_user_prompt(*, goal: str, hints: str, plan_keys: dict[str, str],
                      file_keys: list[str], history: list[str], snapshot: Snapshot) -> str:
    parts = [f"GOAL:\n{goal}"]
    if hints:
        parts.append(f"HINTS ABOUT THIS PORTAL:\n{hints}")
    if plan_keys:
        parts.append("PLAN KEYS (key = value code will type):\n" +
                     "\n".join(f"  {key} = {value}" for key, value in plan_keys.items()))
    if file_keys:
        parts.append("FILE KEYS:\n" + "\n".join(f"  {key}" for key in file_keys))
    parts.append("HISTORY:\n" + ("\n".join(history[-15:]) if history else "  (first step)"))
    parts.append("CURRENT PAGE:\n" + snapshot.to_prompt())
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# 3. AgentResult
# ---------------------------------------------------------------------------


@dataclass
class AgentResult:
    # done: goal met | failed: gave up or hit a limit | submitted: submit handler ran
    status: str
    result: str = ""
    reason: str = ""
    steps: int = 0
    history: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 4. run_agent
# ---------------------------------------------------------------------------


def run_agent(
    page: Any,
    llm: LLM,
    guardrails: Guardrails,
    tracer: Tracer,
    *,
    task: str,
    goal: str,
    hints: str = "",
    tools: set[str] = READ_TOOLS,
    get_secret: Callable[[str], str] | None = None,
    submit_handler: Callable[[], tuple[bool, str]] | None = None,
    validate_done: Callable[[str], str | None] | None = None,
    on_snapshot: Callable[[Snapshot], None] | None = None,
) -> AgentResult:
    """Run one task to completion.

    ``submit_handler``  code that verifies the form, records intent and clicks
                        submit; returns (ok, message).
    ``validate_done``   returns an error message if the LLM's result is not in
                        the shape the task needs (guardrail 8), else None.
    ``on_snapshot``     called with each new page (discovery inventories pages here).
    """
    cfg = guardrails.config
    offered = [t for t in TOOLS if t["name"] in tools]
    history: list[str] = []
    failures_in_a_row = 0
    step = 0

    while True:
        step += 1
        # Guardrail 7: step limit.
        limit = guardrails.check_step(step)
        if not limit.allowed:
            tracer.step(task=task, step=step, event="step_limit", reason=limit.reason)
            return AgentResult("failed", reason=limit.reason, steps=step - 1, history=history)

        # --- observe ---------------------------------------------------------
        snapshot = take_snapshot(page)
        if on_snapshot:
            on_snapshot(snapshot)
        shot = tracer.screenshot(page, f"{task}_step{step}", full_page=False)

        # --- ask the LLM (prompt is scrubbed of secrets before it leaves) ------
        plan_keys = {k: v.value for k, v in cfg.plan.values.items()} if cfg.plan else {}
        plan_keys.update(cfg.search_values)
        prompt = tracer.redactor.scrub(build_user_prompt(
            goal=goal, hints=hints, plan_keys=plan_keys,
            file_keys=sorted(cfg.plan.files) if cfg.plan else [],
            history=history, snapshot=snapshot))
        # Send the screenshot only when the text view has not been enough.
        image = shot.read_bytes() if failures_in_a_row >= 2 else None
        try:
            call = llm.next_action(SYSTEM_PROMPT, prompt, offered, image)
        except LLMError as exc:
            tracer.step(task=task, step=step, event="llm_error", reason=str(exc))
            return AgentResult("failed", reason=f"LLM error: {exc}", steps=step, history=history)

        if call is None:
            failures_in_a_row += 1
            history.append(f"{step}. (no tool called) -> you must call exactly one tool")
            tracer.step(task=task, step=step, url=snapshot.url, event="no_tool_call")
            continue

        # --- guardrails ------------------------------------------------------
        element = snapshot.element(call.input["ref"]) if "ref" in call.input else None
        if call.name not in tools:
            decision_allowed, decision_reason = False, f"tool '{call.name}' is not available in this task"
        else:
            decision = guardrails.check_action(call.name, call.input, element, snapshot.url)
            decision_allowed, decision_reason = decision.allowed, decision.reason

        label = _describe_call(call.name, call.input, element)
        base_event = dict(task=task, step=step, url=snapshot.url, tool=call.name,
                          args=call.input, target=element.name if element else None,
                          rationale=call.rationale, screenshot=shot.as_posix())

        if not decision_allowed:
            failures_in_a_row += 1
            history.append(f"{step}. {label} -> REFUSED: {decision_reason}")
            tracer.step(**base_event, decision="refused", reason=decision_reason)
            continue

        # --- terminal tools --------------------------------------------------
        if call.name == "fail":
            tracer.step(**base_event, decision="allowed")
            return AgentResult("failed", reason=call.input["reason"], steps=step, history=history)

        if call.name == "done":
            problem = validate_done(call.input["result"]) if validate_done else None
            if problem:
                failures_in_a_row += 1
                history.append(f"{step}. done -> REJECTED: {problem}")
                tracer.step(**base_event, decision="refused", reason=problem)
                continue
            tracer.step(**base_event, decision="allowed")
            return AgentResult("done", result=call.input["result"], steps=step, history=history)

        if call.name == "request_submit":
            if submit_handler is None:
                history.append(f"{step}. request_submit -> REFUSED: no submit handler for this task")
                tracer.step(**base_event, decision="refused", reason="no submit handler")
                failures_in_a_row += 1
                continue
            ok, message = submit_handler()
            tracer.step(**base_event, decision="allowed", outcome=message, submitted=ok)
            if ok:
                return AgentResult("submitted", result=message, steps=step, history=history)
            failures_in_a_row += 1
            history.append(f"{step}. request_submit -> NOT SUBMITTED: {message}")
            continue

        # --- act -------------------------------------------------------------
        try:
            outcome = _execute(page, call.name, call.input, element, guardrails, get_secret, tracer)
            failures_in_a_row = 0
            history.append(f"{step}. {label} -> ok{': ' + outcome if outcome else ''}")
            tracer.step(**base_event, decision="allowed", outcome=outcome or "ok")
        except Exception as exc:  # a failed click is information, not a crash
            failures_in_a_row += 1
            message = tracer.redactor.scrub(str(exc)).splitlines()[0][:200]
            history.append(f"{step}. {label} -> ERROR: {message}")
            tracer.step(**base_event, decision="allowed", outcome="error", reason=message)


def _describe_call(name: str, args: dict[str, Any], element: Element | None) -> str:
    """One history line, e.g. ``click [7] button "Search"``."""
    target = f" [{element.ref}] {element.kind} \"{element.name}\"" if element else (
        f" [{args['ref']}]" if "ref" in args else "")
    extra = " ".join(f"{k}={v}" for k, v in args.items() if k not in ("ref", "result", "reason"))
    return f"{name}{target}{' ' + extra if extra else ''}"


# ---------------------------------------------------------------------------
# 5. Action executor (the only place that touches the page on the LLM's behalf)
# ---------------------------------------------------------------------------

_ACTION_TIMEOUT_MS = 8000


def _settle(page: Any) -> None:
    """Give the page a moment to finish reacting to an action."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=_ACTION_TIMEOUT_MS)
    except Exception:
        pass  # pages that never settle are handled by the next snapshot


def _execute(page: Any, name: str, args: dict[str, Any], element: Element | None,
             guardrails: Guardrails, get_secret: Callable[[str], str] | None,
             tracer: Tracer) -> str:
    cfg = guardrails.config
    target = locator_for(page, args["ref"]) if "ref" in args else None

    if name == "click":
        target.click(timeout=_ACTION_TIMEOUT_MS)
        _settle(page)
        return ""

    if name == "fill_field":
        key = args["plan_key"]
        if cfg.plan and key in cfg.plan.values:
            plan_value = cfg.plan.values[key]
            # Native date/number controls only accept the canonical form.
            native = element is not None and element.type in ("date", "number")
            value = plan_value.raw if native else plan_value.value
        else:
            value = cfg.search_values[key]
        target.fill(value, timeout=_ACTION_TIMEOUT_MS)
        return f"typed {key}"

    if name == "select_option":
        value = cfg.plan.values[args["plan_key"]].value
        target.select_option(label=value, timeout=_ACTION_TIMEOUT_MS)
        return f"selected {args['plan_key']}"

    if name == "check":
        target.check(timeout=_ACTION_TIMEOUT_MS)
        return ""

    if name == "fill_secret":
        if get_secret is None:
            raise RuntimeError("no credentials are available for this task")
        secret = get_secret(args["name"])
        tracer.redactor.add(secret)
        # Mark the field BEFORE typing so no snapshot or screenshot can show it.
        target.evaluate("el => el.setAttribute('data-jw-secret', '1')")
        target.fill(secret, timeout=_ACTION_TIMEOUT_MS)
        return f"entered {args['name']}"

    if name == "upload_file":
        target.set_input_files(cfg.plan.files[args["file_key"]], timeout=_ACTION_TIMEOUT_MS)
        return f"attached {args['file_key']}"

    if name == "scroll":
        page.mouse.wheel(0, 800 if args["direction"] == "down" else -800)
        return ""

    if name == "go_back":
        page.go_back(timeout=_ACTION_TIMEOUT_MS)
        _settle(page)
        return ""

    if name == "wait":
        page.wait_for_timeout(int(args["seconds"]) * 1000)
        return ""

    raise RuntimeError(f"no executor for tool {name}")
