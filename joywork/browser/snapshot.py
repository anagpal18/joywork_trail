"""Page snapshot: what the LLM "sees" on each step.

Where this sits: the agent loop calls ``take_snapshot(page)`` before every LLM
call. It turns the live page into (a) a numbered list of visible interactive
elements and (b) the page's visible text. The LLM answers with an element NUMBER
(``ref``); code then acts on that exact element via the ``data-jw-ref`` attribute
this module stamps on it.

Secret safety: the value of any password input, or any field that code filled
with a secret (marked ``data-jw-secret``), is reported as ``[secret]``. The LLM
therefore never sees a credential, even after it has been typed.

Sections:
  1. In-page collector (JavaScript)
  2. Snapshot / Element data classes
  3. take_snapshot()
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# 1. In-page collector
# ---------------------------------------------------------------------------

_COLLECT_JS = r"""
() => {
  // Elements a user can act on.
  const SELECTOR = 'a[href], button, input, select, textarea, summary, ' +
    '[role="button"], [role="link"], [role="tab"], [role="menuitem"], ' +
    '[role="checkbox"], [role="radio"], [role="combobox"], [onclick]';

  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const box = el.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  };
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 120);

  // Best human-readable name for an element, in order of reliability.
  const nameOf = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria) return clean(aria);
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const text = by.split(/\s+/).map(id => document.getElementById(id))
        .filter(Boolean).map(n => n.innerText).join(' ');
      if (text) return clean(text);
    }
    if (el.labels && el.labels.length) return clean(el.labels[0].innerText);
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && ['submit', 'button', 'reset'].includes(el.type)) return clean(el.value);
    if (!['input', 'select', 'textarea'].includes(tag)) {
      const text = clean(el.innerText);
      if (text) return text;
    }
    return clean(el.getAttribute('placeholder') || el.getAttribute('title') ||
                 el.getAttribute('alt') || el.getAttribute('name') || '');
  };

  // Clear refs from the previous snapshot so numbers never go stale.
  document.querySelectorAll('[data-jw-ref]').forEach(el => el.removeAttribute('data-jw-ref'));

  const elements = [];
  let ref = 0;
  for (const el of document.querySelectorAll(SELECTOR)) {
    if (!visible(el)) continue;
    // File inputs are often hidden behind a styled button; keep them anyway below.
    ref += 1;
    el.setAttribute('data-jw-ref', String(ref));
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const secret = type === 'password' || el.hasAttribute('data-jw-secret');
    const item = {
      ref, tag, type,
      role: el.getAttribute('role') || '',
      name: nameOf(el),
      disabled: !!el.disabled,
      required: !!el.required || el.getAttribute('aria-required') === 'true',
    };
    if (['input', 'textarea', 'select'].includes(tag)) {
      if (type === 'checkbox' || type === 'radio') item.checked = !!el.checked;
      else if (type === 'file') item.value = el.files && el.files.length ? '[file attached]' : '';
      else item.value = secret ? (el.value ? '[secret]' : '') : clean(el.value);
    }
    if (tag === 'select') {
      item.options = Array.from(el.options).slice(0, 40).map(o => clean(o.text));
    }
    if (tag === 'a') item.href = el.getAttribute('href') || '';
    // Table context: which row an action button belongs to.
    const row = el.closest('tr');
    if (row && !['input', 'select', 'textarea'].includes(tag)) {
      item.row = clean(row.innerText).slice(0, 100);
    }
    elements.push(item);
  }

  // Hidden file inputs still need a ref so uploads can target them.
  for (const el of document.querySelectorAll('input[type="file"]')) {
    if (el.hasAttribute('data-jw-ref')) continue;
    ref += 1;
    el.setAttribute('data-jw-ref', String(ref));
    elements.push({ref, tag: 'input', type: 'file', role: '', name: nameOf(el),
                   disabled: !!el.disabled, required: !!el.required,
                   value: el.files && el.files.length ? '[file attached]' : ''});
  }

  return {
    url: location.href,
    title: document.title,
    text: (document.body ? document.body.innerText : ''),
    elements,
  };
}
"""

# ---------------------------------------------------------------------------
# 2. Data classes
# ---------------------------------------------------------------------------


@dataclass
class Element:
    ref: int
    tag: str
    type: str = ""
    role: str = ""
    name: str = ""
    value: str | None = None
    checked: bool | None = None
    disabled: bool = False
    required: bool = False
    href: str | None = None
    row: str | None = None
    options: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        """Short label for prompts and guardrails: link, button, input:date, ..."""
        if self.tag == "a" or self.role == "link":
            return "link"
        if self.tag == "button" or self.role == "button" or self.type in ("submit", "button"):
            return "button"
        if self.tag == "select":
            return "select"
        if self.tag == "textarea":
            return "textarea"
        if self.tag == "input":
            return f"input:{self.type or 'text'}"
        return self.role or self.tag

    def describe(self) -> str:
        """One prompt line for this element."""
        parts = [f"[{self.ref}] {self.kind} \"{self.name}\""]
        if self.value is not None:
            parts.append(f"value=\"{self.value}\"")
        if self.checked is not None:
            parts.append("checked" if self.checked else "unchecked")
        if self.options:
            parts.append("options=" + " | ".join(self.options[:12]))
        if self.required:
            parts.append("required")
        if self.disabled:
            parts.append("disabled")
        if self.row:
            parts.append(f"(row: {self.row})")
        return " ".join(parts)


@dataclass
class Snapshot:
    url: str
    title: str
    text: str
    elements: list[Element]

    def element(self, ref: int) -> Element | None:
        return next((e for e in self.elements if e.ref == ref), None)

    def to_prompt(self, max_text: int = 4000, max_elements: int = 150) -> str:
        """Render for the LLM. Truncation is stated so it is never silent."""
        lines = [f"URL: {self.url}", f"TITLE: {self.title}", "", "INTERACTIVE ELEMENTS:"]
        lines += [e.describe() for e in self.elements[:max_elements]]
        if len(self.elements) > max_elements:
            lines.append(f"... {len(self.elements) - max_elements} more elements not shown "
                         f"(scroll or narrow the page)")
        text = self.text.strip()
        lines += ["", "VISIBLE TEXT:", text[:max_text]]
        if len(text) > max_text:
            lines.append(f"... [text truncated: {len(text) - max_text} more characters]")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 3. take_snapshot
# ---------------------------------------------------------------------------


def take_snapshot(page: Any) -> Snapshot:
    """Collect the snapshot and stamp ``data-jw-ref`` on each element."""
    raw = page.evaluate(_COLLECT_JS)
    elements = [Element(**{k: v for k, v in item.items() if k in Element.__dataclass_fields__})
                for item in raw["elements"]]
    return Snapshot(url=raw["url"], title=raw["title"], text=raw["text"], elements=elements)


def locator_for(page: Any, ref: int) -> Any:
    """Playwright locator for the element the LLM named by number."""
    return page.locator(f'[data-jw-ref="{int(ref)}"]')
