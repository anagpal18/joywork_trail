# Joy Work: Portal Invoice Submission Agent, first profile: Larkspur (Work-Trial Build Spec v3)

> **Scope in one line:** today we build and test **one portal (Larkspur)** on a
> **generic, profile-driven engine**. We start with **only a URL and credentials**:
> no screenshots, no prior knowledge of the site. The agent explores the portal
> read-only, drafts the portal profile itself, a human approves it, and only then
> does the engine submit invoices.

> **For Claude Code:** this file is the full brief. Read all of it before writing code.
> It replaces v2. The main changes: the profile is **discovered, not hand-written**
> (§8); the LLM never types values, only chooses where they go (§10); PO numbers are
> read by code, not by the LLM (§9 B); the ledger records intent before submit (§5.3).
> Build in the order in §12. If something is ambiguous, inspect the live portal or
> ask; don't guess.

---

## 1. Goal

Build a **browser agent** that logs into the **Larkspur Supplier Portal** as our client
**Brightwater Pool & Spa Service** and, for each invoice we have:

1. Finds the invoice's **PO number** in the portal.
2. Checks the PO can be invoiced.
3. Starts an invoice against that PO (a "PO flip": the form is pre-filled from the PO).
4. **Fills the form** from our invoice data.
5. **Uploads the invoice PDF.**
6. **Submits** it, and records the portal's confirmation / invoice ID.

Before any of that, the agent must **learn the portal**: see §8.

## 2. Context (for understanding, not to build)

- Brightwater is a pool-service company. Its customers each have their own vendor
  portal. Larkspur is believed to be a **purchase-order (PO) portal** (Coupa/Ariba
  style): the customer issues POs, and the supplier invoices **against** a PO.
- In production, invoice data comes from the client's accounting system / ERP.
  **For this trial we're given invoice PDFs.** We turn them into JSON, which stands in
  for the database.
- Design rule: **code is the brain, the LLM is the hands.** Matching, validation and
  every money value are handled in code. The LLM navigates and decides which form
  element receives which value. Portal-specific knowledge lives in a **portal
  profile**, so a second portal is a new profile, not new engine code.

## 3. What we know about Larkspur

**Verified: nothing.** We have the portal URL and one set of credentials.

Unverified expectations from the trial brief, which discovery must confirm or
correct and which must **not** be hardcoded anywhere:

- It is a PO portal with PO numbers shaped like `PO-48227`.
- POs have statuses, and only some statuses can be invoiced.
- There is a list of submitted invoices somewhere.
- There may be a cookie banner, and an area holding company and banking details
  that the agent must never touch.

## 4. Tech stack

| Layer              | Choice                                                                                                                                                                 | Why                                                                                                                                |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| Language           | **Python 3.11+**                                                                                                                                                       | Best Playwright and PDF tooling; fast to build in a trial                                                                          |
| Browser automation | **Playwright (Chromium), sync API**, persistent context                                                                                                                | Role/label locators, network interception for guardrails, file upload, saved cookies. One session at a time, so async adds nothing |
| LLM                | **Anthropic API (Claude)** via the official `anthropic` SDK, using **tool use** (one tool call per step) and **structured output** for extraction and profile drafting | Default model `claude-opus-5-5`, override with env `JOYWORK_MODEL`; key from `ANTHROPIC_API_KEY`. Current models reject forced tool choice, so the loop uses `tool_choice: auto` with parallel calls disabled and `strict` tools                                       |
| Agent framework    | **None**: a small hand-written loop in `agent_loop.py`                                                                                                                 | The guardrails have to own every tool call. A framework (browser-use, LangChain) would hide the step where we refuse an action     |
| Data models        | **pydantic v2**                                                                                                                                                        | One definition for the invoice record, PO read result and fill plan; also produces the JSON schema for structured output           |
| Profile format     | **YAML** (PyYAML) validated with **jsonschema** against `profile_schema.json`                                                                                          | Profiles are data a human reviews; the schema is the contract                                                                      |
| Money              | stdlib **`decimal.Decimal`**, stored as strings                                                                                                                        | Floats make `subtotal + tax == total` checks unreliable                                                                            |
| PDF text           | **pdfplumber**                                                                                                                                                         | Good table and layout text for invoices                                                                                            |
| Ledger             | stdlib **`sqlite3`**                                                                                                                                                   | Unique index enforces no-double-submit; survives crashes mid-write                                                                 |
| Config and secrets | **python-dotenv**, `.env` (gitignored)                                                                                                                                 | `LARKSPUR_URL`, `LARKSPUR_USERNAME`, `LARKSPUR_PASSWORD`. Never committed, logged or put in prompts                                |
| CLI                | stdlib **`argparse`**                                                                                                                                                  | No extra dependency                                                                                                                |
| Tests              | **pytest**, with a fake LLM and local HTML fixtures                                                                                                                    | Guardrails and parsers are tested without the live portal                                                                          |
| Traces             | JSONL + PNG screenshots under `runs/<run_id>/`                                                                                                                         | Readable, diffable, no service needed                                                                                              |

## 5. Inputs and data

### 5.1 Invoice PDFs

Given to us: `data/invoices/pdf/*.pdf`

### 5.2 Invoice JSON (stand-in for the database): `data/invoices/invoices.json`

One record per PDF, created by `extract_invoices.py` and then reviewed by a human.

```json
{
  "invoice_number": "BPS-10231",
  "account_id": "brightwater__larkspur",
  "billing_ref": { "type": "purchase_order", "value": "PO-48227" },
  "invoice_date": "2026-12-01",
  "due_date": "2026-12-31",
  "payment_terms": "Net 30",
  "currency": "USD",
  "line_items": [
    {
      "line_id": 1,
      "description": "Variable-speed pump replacement, Pentair 3HP",
      "quantity": "1",
      "unit_price": "1295.00",
      "amount": "1295.00"
    },
    {
      "line_id": 2,
      "description": "Labor",
      "quantity": "4",
      "unit_price": "100.00",
      "amount": "400.00"
    }
  ],
  "subtotal": "1695.00",
  "tax": "0.00",
  "total": "1695.00",
  "notes": "",
  "source": {
    "pdf_path": "data/invoices/pdf/BPS-10231.pdf",
    "pdf_sha256": "…"
  },
  "review": {
    "status": "approved",
    "checks_failed": [],
    "approved_sha256": "…"
  }
}
```

Design notes:

- **Money and quantities are decimal strings**, parsed with `Decimal`.
- **`billing_ref` is the only place the PO number lives**; `account_id` is the only
  place the customer lives. No duplicate convenience fields.
- **No LLM confidence score.** `checks_failed` from the code checks is the signal.
- **`approved_sha256` ties the human approval to the PDF.** If the PDF's hash no
  longer matches, the approval is void and the invoice is not submitted.
- **`line_id`** gives the fill plan and the pre-submit check a stable line reference.

**`extract_invoices.py` requirements:**

- Read the PDF text with pdfplumber. Use the LLM with structured output matching the
  pydantic model.
- Code checks after extraction: line amount = quantity × unit price; sum of lines =
  subtotal; subtotal + tax = total; `billing_ref.value` is present; the PDF exists.
- Any failed check sets `review.status: needs_review` and lists the check in
  `checks_failed`. Such records are never submitted.
- `review.status` values: `pending` (extracted, not yet reviewed), `needs_review`,
  `approved`. Only `approved` records with a matching hash are submitted.
- Never overwrite an `approved` record without `--force`.

### 5.3 Submission ledger: `data/ledger.sqlite`

```sql
CREATE TABLE attempts (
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
CREATE UNIQUE INDEX one_live_submit ON attempts(account_id, invoice_number)
  WHERE state IN ('submitting','submitted','unconfirmed');
```

```sql
CREATE TABLE proofs (
  id INTEGER PRIMARY KEY,
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  kind TEXT NOT NULL CHECK (kind IN ('pre_submit','confirmation','invoice_list')),
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL
);
```

- One row per attempt, so history is kept. A live attempt changes state by an
  UPDATE of its own row (`submitting` → `submitted` / `unconfirmed` / `failed`);
  inserting a second live row would violate the unique index.
- **Proof screenshots.** Each attempt can carry screenshots of the filled form
  before submit, the confirmation page and the invoice list. The image files live
  in `data/proof/<account>/<invoice>/` (durable, unlike `runs/`); the `proofs` table
  stores each file's path and SHA-256. A row cannot become `submitted` until a
  confirmation screenshot has been saved for it, and `verify_proofs` detects a
  missing or altered file.
- **`submitting` is written before the submit click.** If the process dies, the next
  run finds that row and checks the portal's invoice list instead of submitting again.
- **`unconfirmed`** means "clicked, but no confirmation seen". It is never retried
  automatically; a human or the reconcile step resolves it.
- The unique index makes a second live submission for the same invoice impossible
  at the database level.

## 6. Repo layout

```
joywork-larkspur-agent/
  README.md
  requirements.txt
  .env.example
  extract_invoices.py            # PDF → invoices.json (LLM + code checks)
  discover.py                    # explore a portal read-only → draft profile (§8)
  submit_invoices.py             # main CLI: read → validate → fill → upload → submit
  accounts/
    brightwater__larkspur.yaml   # the only human-written portal input (§7.1)
  portals/
    larkspur/
      profile.yaml               # drafted by discovery, approved by a human
      evidence.json              # where each profile value came from (§7.3)
    _example_work_order/
      profile.yaml               # test fixture: proves the contract is portal-neutral
  recon/
    larkspur/                    # discovery output: page inventories, HTML, screenshots
  data/
    invoices/pdf/
    invoices/invoices.json
    ledger.sqlite
    proof/                       # success screenshots, hashed in the ledger
  joywork/
    llm.py                       # thin Anthropic wrapper
    models.py                    # pydantic: invoice, billing record, fill plan, results
    money.py                     # Decimal parsing/formatting per profile formats
    trace.py                     # runs/<run_id>/trace.jsonl + screenshots
    ledger.py
    profiles.py                  # load + validate profiles and accounts; task gating
    profile_schema.json          # the profile contract
    review.py                    # review.md: profile values beside their screenshots
    invoicing_models/
      po_flip.py                 # PO rules: status, remaining balance, line mapping, fill plan
    browser/
      session.py                 # persistent context, network rules
      snapshot.py                # page → numbered interactive elements + visible text
      inventory.py               # page → structured inventory (tables, forms, buttons)
      extract.py                 # deterministic table/field reader driven by the profile
      guardrails.py              # every tool call passes through here
      agent_loop.py              # generic LLM loop
      tasks.py                   # login, find_billing_record, read_billing_record,
                                 #   find_existing_invoice, create_invoice
      discovery.py               # site mapping, probes, profile drafting, replay
  tests/
  runs/                          # traces (gitignored)
```

`joywork/` is **portal-agnostic**: no Larkspur strings in it. A work-order rule set,
replayable learned scripts and MFA routing are **deferred**; they are named in the
schema where needed but not built.

## 7. The portal profile

### 7.1 What a human writes: the account config

```yaml
# accounts/brightwater__larkspur.yaml
account_id: brightwater__larkspur
portal_id: larkspur
base_url: "${LARKSPUR_URL}"
credentials_ref: LARKSPUR # → LARKSPUR_USERNAME / LARKSPUR_PASSWORD
browser_profile_dir: ".browser/brightwater__larkspur"
```

Nothing else about the site is assumed. One profile serves every client that uses
the same portal; account configs are per client × customer.

### 7.2 What discovery writes: `portals/larkspur/profile.yaml`

The shape below is the contract. Every `<…>` value is filled by discovery, not by hand.

```yaml
portal_id: larkspur
status: draft                      # draft | approved  (a human flips this)
discovered_at: "<date>"
display_name: "<from page title>"
allowed_domains: ["<host of base_url>"]
invoicing_model: po_flip           # po_flip | work_order | standalone (inferred, human-confirmed)
formats: { date: "<e.g. MM/DD/YYYY>", decimal: "<e.g. 1,234.56>" }

billing_ref: { type: purchase_order, pattern: "<regex>", label: "<column label>" }

login:
  steps:                           # recorded from the successful discovery login
    - fill_secret: { label: "<…>", secret: username }
    - fill_secret: { label: "<…>", secret: password }
    - click: { role: button, name: "<…>" }
  success_check: { text_visible: "<…>" }
  mfa: none

startup:                           # banners/popups to clear after login
  - dismiss: { role: button, name: "<…>", optional: true }

find_billing_record:
  path: ["<nav item>", "<sub item>"]
  search: { box_label: "<…>", button: "<…>" }
  match: exact_cell                # code confirms the row's ref equals ours
  pagination: "<none | numbered | next>"

read_billing_record:
  header: { status: "<label>", total: "<label>" }
  lines_table:
    columns: { description: "<header>", quantity: "<header>", unit_price: "<header>",
               amount: "<header>", remaining: "<header or null>" }
  status_map: { "<portal word>": invoiceable, "<portal word>": not_invoiceable }

create_invoice:
  entry: { role: button, name: "<…>" }
  creates_draft_on_entry: "<true | false | unknown>"
  field_map:
    invoice_number: { label: "<…>", type: text }
    invoice_date:   { label: "<…>", type: date }
    line.quantity:  { column: "<…>", type: decimal }
  upload: { label: "<…>", required: "<bool>", max_mb: null, types: [pdf] }
  submit: { label: "<…>", request: { method: "<…>", url_pattern: "<…>" } }
  confirmation: { text_pattern: "<…>", id_pattern: "<…>" }

invoice_list:
  path: ["<nav item>"]
  columns: { invoice_number: "<header>", status: "<header>", amount: "<header>" }
  status_map: { "<portal word>": submitted }   # → submitted|approved|rejected|paid|unknown

forbidden:
  labels: ["<…>"]                  # added to the engine's built-in defaults
  url_patterns: ["<…>"]

hints:                             # plain-language notes for the LLM, per task
  find_billing_record: ""
  create_invoice: ""
```

Design notes:

- **Status maps sit inside the task that uses them**, so the schema can express "no
  `create_invoice` section means read tasks only".
- **Login is declarative steps, not a Python file.** A profile is pure data the schema
  can validate, and adding a portal never means running new code.
- **`formats` is explicit**, so code converts dates and amounts into the portal's
  format. The LLM never reformats a value.
- **Submit and forbidden areas carry URL patterns as well as labels.** Labels can be
  renamed or be icons; a blocked request cannot be clicked around.
- **Elements are identified by role and accessible name**, not CSS selectors, so
  small markup changes don't break the profile.

### 7.3 Evidence: `portals/larkspur/evidence.json`

Every profile value has an entry saying how we know it:

```json
{
  "read_billing_record.lines_table.columns.quantity": {
    "state": "verified",
    "page": "recon/larkspur/po_detail.html",
    "screenshot": "…"
  },
  "create_invoice.submit.label": { "state": "observed", "screenshot": "…" },
  "create_invoice.confirmation": { "state": "unknown" }
}
```

| State      | Meaning                                               |
| ---------- | ----------------------------------------------------- |
| `verified` | Code replayed it from the profile alone and it worked |
| `observed` | Seen on a page during discovery                       |
| `inferred` | LLM guess with no direct observation                  |
| `unknown`  | Not yet seen                                          |

Screenshots are attached to the profile **by path** through this file, never
embedded in the YAML. Discovery also writes `portals/<portal_id>/review.md`, which
shows each profile section beside its screenshot so a human can approve the
profile by reading one page.

### 7.4 Rules `profiles.py` enforces

- The profile must pass `profile_schema.json`.
- `status: draft` allows **read tasks only**. Write tasks refuse to run.
- Dry-run requires every `create_invoice` field used by the fill plan to be at least
  `observed`.
- A portal status with no entry in a status map becomes `unknown`, and validation
  skips that invoice rather than guessing.

## 8. Discovery: how the profile gets built

`python discover.py --account brightwater__larkspur`

The agent starts with the account config and the engine's built-in defaults:

- **Forbidden labels:** profile, bank, remit, payment details, settings, users.
- **Danger verbs:** submit, send, save, delete, pay, confirm, update.

Steps:

1. **Log in.** The LLM finds the login form and calls `fill_secret`; code types the
   credentials. On success, code records the steps that worked as `login.steps`.
2. **Map the site.** The agent walks the navigation within a budget of about 40
   steps. On every page, **code** (`inventory.py`) records the URL, headings, tables
   (headers plus a sample row), form fields (label, type, required, options) and
   buttons, and saves the HTML and a screenshot to `recon/larkspur/`. The LLM only
   chooses where to go next.
3. **Run targeted probes** using a real billing reference from `invoices.json`:
   - search for it and record how search behaves (exact or partial match, pagination);
   - open the record's detail page and inventory the lines table;
   - open the invoice list and collect the statuses that appear;
   - with `--probe-create-form` only: open the create-invoice form once, on one
     record, inventory every field, and leave without touching it.
4. **Draft the profile.** The LLM turns the inventories into `profile.yaml` using
   structured output. Code validates it against the schema and writes `evidence.json`.
5. **Replay to verify.** Code re-runs login, record search and table parsing using
   only the drafted profile, with no LLM. Values that survive are marked `verified`.
   A lines table whose amounts don't sum to the record total fails replay.
6. **Human review.** A person reads the draft beside the screenshots, fixes anything
   wrong, and sets `status: approved`.

**Read-only enforcement during discovery:**

- Clicks are filtered: navigation links, tabs, pagination and search are allowed;
  any control matching a danger verb or forbidden label is refused.
- There is no value-filling tool. The only things typed are the credentials and a
  billing reference in a search box.
- All network requests are logged. Non-GET requests are blocked, except the login
  request and the search request.
- Opening the create-invoice form may create a server-side draft, so it needs the
  explicit flag. Code watches the network during that click and sets
  `creates_draft_on_entry` from what it sees.

**What discovery cannot learn.** The submit request, the confirmation page and
validation errors only exist after a real submission. They stay `unknown` until the
first `confirm`-mode submit, which is treated as the last discovery step: a human
approves the click, code records the request and the confirmation, and writes them
back into the profile. Statuses that don't appear in current data (for example a
rejected invoice) stay unmapped until one shows up.

## 9. The flow per invoice (`submit_invoices.py`)

For each invoice in `invoices.json`:

**A. Pre-checks (code)**

- Skip unless `review.status` is `approved` and the PDF hash matches.
- Skip if the ledger has a `submitted` row. If it has a `submitting` or
  `unconfirmed` row, go to reconcile (check the portal's invoice list) instead.
- The PDF exists and fits the profile's upload limits.

**B. Find and read the billing record (read mode)**

- Log in by replaying `login.steps`; if that fails, the LLM loop takes over using
  `fill_secret`. Run the `startup` steps.
- `find_billing_record(billing_ref)`: follow the profile's path and search. Code
  confirms the opened record's reference equals ours exactly.
- `read_billing_record()`: **code** parses the header fields and the lines table
  from the DOM using the profile's column headers (`extract.py`). The LLM navigates
  to the page but does not transcribe numbers. An LLM read is a fallback only, and
  is accepted only if the lines sum to the record total.
- `find_existing_invoice(invoice_number)`: look in the portal's invoice list and
  return its status and amount if present.

**C. Match and validate (code, `invoicing_models/po_flip.py`)**

- The record exists, else **skip** "PO not found".
- Record status maps to `invoiceable`, else **skip** with the raw status.
- An invoice with this number already in the portal:
  - same amount and status `submitted`/`approved`/`paid` → record as `submitted`
    with the note "already in portal";
  - `rejected`, or a different amount → **skip** "needs human", never auto-resolve.
- Invoice total ≤ remaining amount, else **skip** "Exceeds PO balance". If the portal
  shows no remaining amount, compare against the PO total and say so in the reason.
- **Line mapping:** the LLM proposes which invoice line maps to which PO line
  (descriptions differ in wording); code verifies quantities and amounts fit within
  each line. Unmapped or over-limit lines → skip with the reason.
- Output: a **fill plan**: a flat map of plan keys to values, e.g.
  `invoice_number`, `invoice_date`, `line[1].quantity`, `line[2].unit_price`.

**D. Create and fill the invoice (write mode)**

- Start the invoice with the profile's `create_invoice.entry`.
- The LLM fills the form by calling `fill_field(ref, plan_key)`. Code looks up the
  value, formats it per `formats`, and types it. If the form requires something with
  no plan key, the agent calls `fail()`; it does not invent a value.
- Upload the PDF with `upload_file(ref, "invoice_pdf")`.
- **Pre-submit verification (code):** re-read the filled form from the DOM and
  compare it with the fill plan (invoice number, dates, each line, totals). Any
  mismatch means no submit.
- Take a pre-submit screenshot.

**E. Submit**

- Modes (`--mode`):
  - `dry-run` (default): stop before submit, save the screenshot, leave the form
    unsubmitted. The submit request is blocked at the network level. If
    `creates_draft_on_entry` is `true`, dry-run warns and requires `--allow-drafts`.
  - `confirm`: show a summary and the screenshot path, then ask
    `Submit BPS-10231 to PO-48227 for $1,695.00? [y/N]`.
  - `auto`: submit without asking. Requires an approved profile with `submit` and
    `confirmation` at least `observed`.
- The agent calls `request_submit()`. Code checks the mode and the verification
  result, writes the `submitting` ledger row, then clicks.
- After submitting: read the confirmation and the portal invoice ID, then confirm
  the invoice appears in the invoice list. Confirmation seen → `submitted`. No
  confirmation and not in the list → `unconfirmed`.

**F. Report**
Print and save `runs/<run_id>/report.md`: each invoice with its outcome, reason,
portal ID and trace path.

## 10. Browser agent design

**Who does what at run time:**

| Job                                                            | Done by                     |
| -------------------------------------------------------------- | --------------------------- |
| Login, record search, table parsing, form re-read              | Code, driven by the profile |
| Deciding what to click next; which element gets which plan key | LLM                         |
| Typing values, secrets, file paths                             | Code                        |
| Deciding whether an invoice may be submitted                   | Code                        |

Steps that code can do from the profile alone run without the LLM. The LLM takes
over when those fail or when the page needs judgment, such as the invoice form.

**What the LLM sees:** a text snapshot: numbered visible interactive elements with
role, label, type, current value and required flag; visible page text (truncated);
and the URL. A screenshot is saved to the trace every step and is sent to the LLM
only when the text snapshot isn't enough (a step fails twice, or the profile hints
say the layout needs it).

**Loop:** goal + task hints + fill-plan keys (not required to include values) +
latest snapshot + one-line history. Exactly one tool call per step. Limits: about
25 steps for form filling, 15 for reads, 40 for discovery.

**Tools:**

```
click(ref)            select_option(ref, plan_key)    check(ref)
fill_field(ref, plan_key)       # code looks up and formats the value
fill_secret(ref, name)          # code types the credential
upload_file(ref, file_key)      # key → this invoice's PDF only
request_submit()                # code verifies, records intent, then clicks
scroll(dir)   go_back()   wait(s≤3)   done(result)   fail(reason)
```

There is no free-text tool. The search box is filled with
`fill_field(ref, "billing_ref")`.

**Guardrails (all in `guardrails.py`, enforced in code):**

1. **Submit lock.** Submission happens only through `request_submit()`, only when
   the mode allows it and pre-submit verification passed for this exact invoice.
   Direct clicks on the submit control are refused, and in dry-run the submit
   request is blocked at the network level.
2. **Forbidden areas.** Clicks on forbidden labels and navigation to forbidden URL
   patterns are refused in all modes.
3. **Domain allowlist.**
4. **Plan keys only.** `fill_field` and `select_option` accept only keys present in
   the fill plan; each key may be written only to a field whose type matches.
5. **File keys only** for uploads.
6. **Read-only mode** for discovery and read tasks: no fill tools, non-GET blocked
   except login and search.
7. **Step limit.** Exceeding it means `failed`, with the trace saved.
8. **Schema-validated `done()` output.**
9. **One browser session at a time per account** (lock file).
10. **No double submit:** ledger unique index plus the portal's invoice list.

**Tracing:** every step goes to `runs/<run_id>/trace.jsonl` (URL, snapshot excerpt,
screenshot path, tool call, guardrail decision, LLM rationale). Secrets never enter
the trace, the prompt or the logs:

- the snapshot reports the value of any password input, or any field code filled
  with a secret, as `[secret]`;
- a redactor replaces known secret strings in every prompt, trace line and saved
  HTML file;
- screenshots black out password inputs and secret-filled fields.

**Login phase.** The read-only danger-verb filter is relaxed during login only,
because a login button may be labelled "Submit". Forbidden areas and the domain
allowlist still apply.

**Non-GET requests in read-only mode** are logged by default. The blocking policy
(`block` plus allow patterns for login and search) is switched on after the first
headed login shows the portal's real traffic, since a portal that loads data over
POST would otherwise break.

## 11. CLI

```bash
python extract_invoices.py extract data/invoices/pdf/ --account brightwater__larkspur
python extract_invoices.py show                          # list invoices and review status
python discover.py --account brightwater__larkspur --check-llm   # one-call API smoke test
python discover.py --account brightwater__larkspur       # read-only → draft profile
python discover.py --account brightwater__larkspur --probe-create-form
python submit_invoices.py --mode dry-run                 # all pending invoices, no submit
python submit_invoices.py --mode confirm --invoice BPS-10231
python submit_invoices.py --mode auto                    # after dry runs look right
python submit_invoices.py reconcile                      # resolve submitting/unconfirmed rows
python submit_invoices.py report                         # latest run report
python submit_invoices.py trace <run_id>
python extract_invoices.py approve BPS-10231             # human sign-off on one invoice
```

**The browser is visible by default** (headed, with a short delay between actions)
so a person can watch what the agent does. Add `--headless` for unattended runs and
`--slow-mo <ms>` to change the pacing. Tests always run headless.

## 12. Build order (stop and verify after each)

1. **Foundations:** `models.py`, `money.py`, `profile_schema.json`, `profiles.py`,
   and the fake work-order fixture profile passing validation.
2. **Browser core:** `session.py`, `snapshot.py`, `inventory.py`, `guardrails.py`,
   `agent_loop.py`. Unit-test every guardrail with a fake LLM and local HTML.
3. **Discovery, read-only:** login, site map, search and record probes, invoice
   list. Draft the profile, replay it, **show it for human review**.
   _(In parallel with 1–3: `extract_invoices.py` → `invoices.json`, shown for review.)_
4. **Read tasks from the approved profile** on every billing reference in the JSON.
5. **`po_flip.py`:** validation, line mapping, fill plans. Print fill plans for review.
6. **Create-form probe** (`--probe-create-form`), then update and re-approve the profile.
7. **`create_invoice` in dry-run:** fill, verify, screenshot, don't submit.
8. **`confirm` on one invoice.** Record the submit request and confirmation into the
   profile; check the invoice list.
9. The remaining invoices, `reconcile`, the report and the README.

## 13. Acceptance criteria

- Starting from only the account config and credentials, `discover.py` produces a
  schema-valid draft profile with evidence, without submitting or saving anything
  in the portal.
- Replay marks login, record search and record reading as `verified`.
- A draft profile cannot run write tasks.
- Dry run on all invoices produces a fill plan plus a pre-submit screenshot for each
  valid invoice, and a clear skip reason for each invalid one.
- Each submitted invoice: the correct PO, form values equal to the JSON, the PDF
  attached, a confirmation captured, present in the invoice list, ledger updated.
- Rerunning never double-submits, including after a kill between the submit click
  and the ledger update (tested by simulating the crash).
- Each guardrail has a test: submit lock, forbidden areas, plan keys only, file keys
  only, read-only mode, step limit, domain allowlist.
- Credentials never appear in traces, prompts or logs (test greps a run directory).
- No Larkspur-specific strings anywhere in `joywork/` (grep test).
- The fake work-order profile loads and validates, proving the contract is
  portal-neutral.
- The README explains how to run it and how to add another portal (§14).

## 14. Onboarding a new portal (document in the README)

1. Write the account config; put credentials in `.env` (later: a vault).
2. Run `discover.py`; review the draft profile against the screenshots.
3. Confirm the `invoicing_model`. Write a new rule set only if the portal type is new.
4. Run read tasks on real records.
5. Run `--probe-create-form`, re-approve the profile, then dry-run.
6. `confirm` on one invoice, which completes the submit and confirmation sections.
7. Turn on `auto` when dry runs and the first confirms are clean.

## 15. Demo talking points (README section, not code)

- The agent was given a URL and a login, and wrote its own map of the portal.
- PDF to JSON, with extraction checked by code (in production this comes from the ERP).
- Code does the matching, validation and typing; the LLM only decides where to click
  and which field gets which value. Why money never passes through a prompt.
- Watch the headed browser create and submit an invoice; show the trace and report.
- Show skip cases (closed PO, over balance, duplicate) caught before any typing.
- Next steps: run from ERP data; a scheduled status check for rejections with a
  resubmit flow; replayable scripts for the form; a work-order portal; a credential
  vault and MFA; a queue and workers.

## 16. Testing

| Layer | What it covers | Needs |
|---|---|---|
| 1. Pure unit tests (`tests/test_core.py`) | Money parsing, invoice checks, profile contract and task gating, ledger state machine and proof screenshots, PO rules, action guardrails, no portal names in `joywork/` | Nothing |
| 2. Browser tests with a scripted fake LLM (`tests/test_browser.py`) | The real agent loop, snapshot, secret redaction, network blocking, form filling, submit lock, step limit. A few static pages are served for a fake host through Playwright routing; they are generic fixtures, not a mock of any portal | Chromium |
| 3. Live read-only | Discovery, then replay of login, record search and record reading from the drafted profile with no LLM | API key, portal login |
| 4. Live write | Dry-run on every invoice (form filled and verified, nothing submitted), then `confirm` on one invoice, checked against the invoice list | Approved profile |

Run layers 1 and 2 with `python -m pytest`. Real saved pages from discovery
(`recon/<portal_id>/*.html`) become fixtures for the table parser, so it is tested
against the portal's actual markup and not against HTML we invented.

## 17. Open questions

- Is Larkspur a sandbox, and can a submitted invoice be voided? This decides how
  careful step 8 has to be.
- Does opening the create-invoice form create a draft or reserve PO balance?
  (Answered by the create-form probe.)
- Does the portal show a per-line remaining balance, and how does it treat tax and
  invoice lines that aren't on the PO?
