"""Profile review page: each profile value next to the screenshot that proves it.

Where this sits: the last step of discovery. A human has to approve the drafted
profile before any invoice can be submitted; this module writes
``portals/<portal_id>/review.md`` so that approval is a matter of reading one
page instead of cross-referencing YAML against a folder of images.

The YAML itself stays free of images: screenshots are attached by path through
``evidence.json``, and this page simply renders that link.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from joywork.profiles import EVIDENCE_ORDER, Profile, evidence_state

_BADGE = {"verified": "VERIFIED", "observed": "observed", "inferred": "INFERRED (check this)",
          "unknown": "UNKNOWN (not seen yet)"}


def _leaves(node: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Flatten nested profile data into (dotted path, value) pairs."""
    if isinstance(node, dict) and node:
        out: list[tuple[str, Any]] = []
        for key, value in node.items():
            out += _leaves(value, f"{prefix}.{key}" if prefix else str(key))
        return out
    return [(prefix, node)]


def render_review(profile: Profile) -> str:
    """Build the Markdown review page for a profile."""
    directory = profile.directory or Path("portals") / profile.portal_id
    lines = [f"# Profile review: {profile.data.get('display_name', profile.portal_id)}", "",
             f"Status: **{profile.data['status']}**. Read each section against its screenshot. "
             f"When everything is right, set `status: approved` in `profile.yaml`.", ""]

    # Summary: how much of the profile rests on what kind of evidence.
    counts = {state: 0 for state in EVIDENCE_ORDER}
    for path, _ in _leaves(profile.data):
        counts[evidence_state(profile, path)] += 1
    lines += ["| Evidence | Values |", "|---|---|"]
    lines += [f"| {_BADGE[state]} | {counts[state]} |" for state in reversed(EVIDENCE_ORDER)]
    lines.append("")

    # One section per top-level profile key, with its screenshots shown once.
    for section, content in profile.data.items():
        lines += [f"## {section}", "", "| Value | Setting | Evidence |", "|---|---|---|"]
        shots: list[str] = []
        for path, value in _leaves(content, section):
            lines.append(f"| `{path}` | `{value}` | {_BADGE[evidence_state(profile, path)]} |")
            entry = profile.evidence.get(path) or profile.evidence.get(section) or {}
            shot = entry.get("screenshot")
            if shot and shot not in shots:
                shots.append(shot)
        lines.append("")
        for shot in shots:
            # Image paths are written relative to the review file so they render.
            relative = os.path.relpath(shot, directory).replace(os.sep, "/")
            lines += [f"![{section}]({relative})", ""]
    return "\n".join(lines)


def write_review(profile: Profile) -> Path:
    directory = profile.directory or Path("portals") / profile.portal_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "review.md"
    path.write_text(render_review(profile), encoding="utf-8")
    return path
