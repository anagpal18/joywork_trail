"""Structured page inventory, used by discovery to build the portal profile.

Where this sits: during discovery the LLM only decides where to navigate. On
each page, THIS module records what the page actually contains, straight from
the DOM: headings, navigation, tables (headers + sample rows), form fields
(label, type, required, options) and buttons. The profile is then drafted from
these inventories, so it describes what is really there and not the LLM's
recollection of it.

Each inventory is saved with its redacted HTML and a screenshot, and those file
paths become the evidence attached to the profile values they support.

Sections:
  1. In-page collector (JavaScript)
  2. take_inventory() and save_inventory()
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from joywork.trace import SECRET_SELECTOR, Redactor

# ---------------------------------------------------------------------------
# 1. In-page collector
# ---------------------------------------------------------------------------

_INVENTORY_JS = r"""
() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    const box = el.getBoundingClientRect();
    return style.display !== 'none' && style.visibility !== 'hidden' &&
           box.width > 0 && box.height > 0;
  };
  const labelOf = (el) => {
    if (el.getAttribute('aria-label')) return clean(el.getAttribute('aria-label'));
    if (el.labels && el.labels.length) return clean(el.labels[0].innerText);
    return clean(el.getAttribute('placeholder') || el.getAttribute('name') || '');
  };

  // Headings give the page its identity ("Purchase Orders", "Create Invoice").
  const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
    .filter(visible).map(h => clean(h.innerText)).filter(Boolean).slice(0, 20);

  // Navigation links: how the site is organised.
  const nav = Array.from(document.querySelectorAll('nav a, header a, [role="navigation"] a'))
    .filter(visible).map(a => ({text: clean(a.innerText), href: a.getAttribute('href') || ''}))
    .filter(a => a.text).slice(0, 40);

  // Tables: header text and a few sample rows (enough to learn the columns).
  const tables = Array.from(document.querySelectorAll('table')).filter(visible).map(t => {
    const headerCells = t.querySelectorAll('thead th, tr:first-child th');
    const headers = Array.from(headerCells).map(c => clean(c.innerText));
    const bodyRows = Array.from(t.querySelectorAll('tbody tr')).filter(r => r.querySelector('td'));
    return {
      caption: clean(t.caption ? t.caption.innerText : ''),
      headers,
      row_count: bodyRows.length,
      sample_rows: bodyRows.slice(0, 3).map(r =>
        Array.from(r.querySelectorAll('td')).map(c => clean(c.innerText).slice(0, 80))),
    };
  });

  // Form fields: label, type, required, options. Values are deliberately omitted.
  const fields = Array.from(document.querySelectorAll('input, select, textarea'))
    .filter(el => el.type !== 'hidden' && (visible(el) || el.type === 'file'))
    .map(el => ({
      label: labelOf(el),
      tag: el.tagName.toLowerCase(),
      type: (el.getAttribute('type') || '').toLowerCase(),
      required: !!el.required || el.getAttribute('aria-required') === 'true',
      readonly: !!el.readOnly || !!el.disabled,
      prefilled: el.type !== 'password' && el.type !== 'file' && !!el.value,
      accept: el.getAttribute('accept') || '',
      options: el.tagName === 'SELECT'
        ? Array.from(el.options).slice(0, 40).map(o => clean(o.text)) : [],
      in_table: !!el.closest('table'),
    }));

  const buttons = Array.from(document.querySelectorAll(
      'button, input[type="submit"], input[type="button"], [role="button"]'))
    .filter(visible).map(b => clean(b.innerText || b.value || b.getAttribute('aria-label')))
    .filter(Boolean).slice(0, 60);

  // Short "label: value" pairs (definition lists, summary panels).
  const pairs = Array.from(document.querySelectorAll('dl')).filter(visible).flatMap(dl => {
    const out = [];
    dl.querySelectorAll('dt').forEach(dt => {
      const dd = dt.nextElementSibling;
      if (dd && dd.tagName === 'DD') out.push({label: clean(dt.innerText), value: clean(dd.innerText)});
    });
    return out;
  }).slice(0, 40);

  return {url: location.href, title: document.title, headings, nav, tables, fields, buttons, pairs};
}
"""

# ---------------------------------------------------------------------------
# 2. take_inventory / save_inventory
# ---------------------------------------------------------------------------


def take_inventory(page: Any) -> dict[str, Any]:
    """Return the structured inventory of the current page."""
    return page.evaluate(_INVENTORY_JS)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:50] or "page"


def save_inventory(page: Any, out_dir: str | Path, name: str,
                   redactor: Redactor | None = None) -> dict[str, str]:
    """Save inventory JSON, redacted HTML and a masked screenshot for one page.

    Returns the three file paths, which discovery stores as profile evidence.
    """
    redactor = redactor or Redactor()
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    stem = _slug(name)

    inventory = redactor.scrub(take_inventory(page))
    json_path = folder / f"{stem}.json"
    json_path.write_text(json.dumps(inventory, indent=2), encoding="utf-8")

    html_path = folder / f"{stem}.html"
    html_path.write_text(redactor.scrub(page.content()), encoding="utf-8")

    shot_path = folder / f"{stem}.png"
    page.screenshot(path=str(shot_path), full_page=True, mask=[page.locator(SECRET_SELECTOR)])

    return {"inventory": json_path.as_posix(), "page": html_path.as_posix(),
            "screenshot": shot_path.as_posix()}
