# Nightjar

**A nightly agent that cleans a messy CRM and triages sales replies. Every write it makes can be undone with one command.**

> 🎥 _2-minute walkthrough: coming soon_

RevOps teams don't fear a bot that does nothing. They fear a bot that quietly corrupts Salesforce at 3 a.m. So this agent never writes to the CRM directly. Each change goes through an audit layer that logs the old and new value of every field *before* the write. `nightjar rollback <run_id>` then restores the CRM exactly, and it refuses to overwrite anything a human has edited since the run.

## Results

Measured on 1,000 seeded records with a hidden ground-truth table, and on 45 hand-labeled replies. Full report: [`docs/eval_report.md`](docs/eval_report.md). To rerun it without an API key: `make eval`.

| Nightly hygiene | Before | After |
|---|---|---|
| Duplicate contacts (true rate) | 18.0% | **0.1%** |
| Persona-mapped contacts | 25% | **100%** (98.7% correct) |
| Orphaned contacts attached to their account | – | 227, **100%** correct |
| CRM health score | 44.3 | **97.9** |

| Safety | |
|---|---|
| Dedupe precision / recall | **100%** (0 wrong merges) / 99.4% |
| Gray-zone pairs left for a human | 1 |
| Rollback of a full nightly run (3,796 field changes) | 7.8 s, CRM **byte-identical** to before (table fingerprints match) |

| Reply intelligence | System-1 model | Keyword rules |
|---|---|---|
| 6-bucket accuracy | **97.8%** | 68.9% |
| OOO return date, exact day | **15/15** | 14/15 |
| Referral email + name, exact | **9/9** | 7/9 |
| Referred contact created at the right account, follow-up scheduled | **9/9** | – |
| Triage time, webhook to CRM writes (p50) | **0.53 s** | – |

The single reply miss: *"Wrong person, sorry. I'm in finance. Not sure who handles this."* came back `unclear` at 0.38 confidence. That is below the action floor, so it went to a human instead of being acted on, which is the intended behavior.

## What it does

**Nightly hygiene** (`nightjar nightly`), run in this order so each step sees cleaner data:

1. **Normalize**: e-mail case/whitespace, phones to E.164, names (`mcDONALD` → `McDonald`), states (`Calif.` → `CA`), countries, account domains. Phones are only rewritten when the reading is unambiguous. A US-format number on a German contact is left alone, not turned into `+49…`.
2. **Persona + seniority**: regex rules cover most titles. Titles they can't place (*"Revenue Wizard"*, *"Pipeline Plumber"*) go to the model in batches, with a `none` option for junk like `asdf`.
3. **Account dedupe** by root domain and normalized company name (`ACME, Inc.` = `Acme LLC`).
4. **Lead-to-Account in SQL** ([`sql/002_l2a_and_health.sql`](sql/002_l2a_and_health.sql)): `mail.eu.acme.com` → `acme.com` and `acme.co.uk` → `acme.com` (only when exactly one account has that brand). Free-mail domains are never attached.
5. **Contact dedupe**: blocking, then rapidfuzz scoring with a nickname table (Bob = Robert) and hard negatives (two Priya Sharmas at different companies are two people). Pairs ≥ 92 merge. Pairs from 70 to 92 go to the model as one batched request of yes/no questions. Pairs it is unsure about go to `merge_review_queue`. Merges are soft (`merged_into`): open tasks move to the survivor, and nothing is hard-deleted.

**Reply intelligence** (`POST /webhooks/reply/{smartlead|instantly|gmail|generic}`):

- Six buckets: `interested`, `meeting_requested`, `referral`, `not_now`, `ooo`, `unsubscribe`, plus `unclear`, which routes to a human.
- **OOO return date**: *"out until Dec 18"* → follow-up task on **Mon Dec 21**, the next business day.
- **Referral extraction**: *"contact Sarah Chen (sarah.chen@acme.com)"* → Sarah is created at the **same account**, linked with `referred_by`, and gets an outreach task. An OOO reply can do both at once. Shared inboxes (`support@`, `info@`) are noted on the task but never created as people.
- Hot replies go to Slack with a one-click undo hint. Unsubscribes set `do_not_contact` and cancel open tasks. Webhook retries are idempotent.

### Why the model can't hallucinate a date or an email

The model never writes values. Code finds every span that *could* be the answer (regexes tuned for recall), and the model only **chooses among those spans**, or `none`. Code then copies the chosen span verbatim and does the calendar math. The model is a System-1 decision model: it returns typed answers (`choice`, yes/no) with calibrated probabilities, not free text. One request carries the bucket question and the three pick questions, answered in parallel (~0.5 s).

```
"Out until Dec 18. Urgent: Sarah Chen (sarah.chen@acme.com)"
  code finds   dates=[Dec 18]   emails=[sarah.chen@acme.com]   names=[Sarah Chen]
  model picks  bucket=ooo (0.98)  return_date="Dec 18"  referral_email=…  referral_name="Sarah Chen"
  code does    Dec 18 2026 is a Friday → follow up Mon Dec 21; create Sarah at Tom's account
```

## Architecture

```mermaid
flowchart LR
    subgraph inbound["Reply webhooks"]
        SL[Smartlead] --> WH
        IN[Instantly] --> WH
        GM[Gmail / generic] --> WH
        WH["POST /webhooks/reply/{source}<br/>normalize + idempotency key"]
    end
    subgraph reply["Reply intelligence (~0.5 s)"]
        WH --> CAND["Code finds candidate spans<br/>dates · emails · names"]
        CAND --> M1["System-1 model, one request<br/>bucket + pick date / email / name"]
        M1 --> CAL["Code: calendar math<br/>return date → next business day"]
        CAL --> ROUTE["Router: status, tasks,<br/>referred contact at same account"]
    end
    subgraph nightly["Nightly hygiene (cron)"]
        N1[Normalize] --> N2[Persona map<br/>rules → model]
        N2 --> N3[Account dedupe]
        N3 --> N4["L2A SQL"]
        N4 --> N5["Contact dedupe<br/>blocking → rapidfuzz → model gray zone"]
        N5 --> REVQ[(merge_review_queue)]
    end
    ROUTE --> AUD
    N1 & N2 & N3 & N4 & N5 --> AUD
    AUD["AuditedCRM<br/>write-ahead, field-level"] --> LOG[(crm_audit_log)]
    AUD --> CRM{{"CRM adapter<br/>DuckDB sandbox · HubSpot"}}
    LOG --> RB["nightjar rollback &lt;run_id&gt;<br/>reverse order · conflict-safe"]
    RB --> CRM
    ROUTE -- hot reply --> SLACK[Slack alert]
    N5 --> DIG[Slack digest]
```

## The audit log and rollback

```
$ nightjar nightly --dry-run          # plan only; nothing is written
$ nightjar nightly                    # 3,796 field changes, run nightly-20261203T123734-61c8e3
$ nightjar audit nightly-…-61c8e3     # every change: object, field, old → new, reason
$ nightjar rollback nightly-…-61c8e3 --dry-run
would restore 3796 fields, would remove 0 created records, 0 already reverted, 0 conflicts
$ nightjar rollback nightly-…-61c8e3
restored 3796 fields, removed 0 created records, 0 already reverted, 0 conflicts
```

How it works ([`src/nightjar/audit.py`](src/nightjar/audit.py)):

- **Write-ahead**: the audit row (old value, new value, reason, and a full snapshot of the record the first time the run touches it) is written *before* the CRM call.
- **Reverse order**: if one run changed a field twice, the field returns to its original value, not the intermediate one.
- **Conflict-safe**: if a field's current value is no longer what the agent wrote, someone has edited it since. Rollback leaves it alone and reports it, unless you pass `--force`.
- **Records the agent created** (referred contacts, tasks) are removed.
- **A write that never landed** (CRM call failed after the log row) is detected as `already_reverted`.
- On the local sandbox, the whole nightly run is also one transaction, so a crash mid-run leaves the CRM untouched.

## Quickstart

```bash
uv sync
cp .env.example .env          # optional: model key, HubSpot, Slack. Everything runs without them.
make seed                     # 1,000 messy records into data/crm.duckdb
make dry-run                  # what would change
uv run nightjar nightly         # clean it
uv run nightjar reply --file examples/smartlead_ooo_referral.json
uv run nightjar runs
make test                     # 56 tests
make eval                     # evals from the replay cache, no key needed
make serve                    # webhook API on :8020
```

Without a model key, the agent uses rules only: personas from regexes, gray-zone pairs go to the review queue, and replies use a keyword classifier that sends anything unsure to a human. `docker compose up` runs the API plus a 24-hour nightly loop. [`deploy/`](deploy) has a systemd timer.

| Command | |
|---|---|
| `nightjar seed` | seed the sandbox (faults: fuzzy dupes, nicknames, typos, personal vs work email, orphans on subdomains, odd titles, mixed phone/state formats) |
| `nightjar nightly [--dry-run] [--no-model] [--slack]` | run hygiene |
| `nightjar runs` / `nightjar audit <run_id>` | history and field-level trail |
| `nightjar rollback <run_id> [--dry-run] [--force]` | undo a run |
| `nightjar reply --file payload.json` | process one reply |
| `nightjar review` | gray-zone duplicate pairs waiting for a human |
| `nightjar hubspot check\|setup` | check access / create the `nightjar_*` properties |

API: `POST /webhooks/reply/{source}`, `GET /health`, `GET /runs`, `GET /runs/{id}/audit`, `POST /runs/{id}/rollback?dry_run=true`.

## Engineering trade-offs (what breaks in production, and what this does about it)

1. **The CRM's native merge can't be undone.** HubSpot's and Salesforce's merge endpoints are one-way. This agent never calls them. A merge is a set of field writes (`merged_into`, survivor fills, task re-pointing) that rollback can reverse. Cost: losers stay as soft-deleted records until a human purges them.
2. **The model is wrong sometimes.** The model never generates values, only picks among spans code found, so a wrong pick is a wrong *real* date, never an invented one. Gray-zone merges need P(same person) ≥ 0.85, and anything between 0.15 and 0.85 goes to a human. Replies below 0.55 confidence get a triage task, not an action. If the API is down, everything falls back to rules and routes unsure cases to a human.
3. **CRM API rate limits.** The HubSpot adapter paces itself (≤ 10 req/s) and backs off on 429 using `Retry-After`. A 1,000-record nightly run is about 3,800 field writes. Against a live portal that is minutes, not seconds; the batch endpoints are the v2 fix.
4. **Another writer edits a record mid-run.** Rollback compares the current value with what the agent wrote and never clobbers a newer human edit.
5. **Single-writer warehouse.** DuckDB allows one writing process per file. The API opens a short-lived connection per request, and while the nightly job holds the file it returns `503 + Retry-After`. Webhook senders retry, and reply event IDs make retries idempotent. At team scale, the warehouse moves to Postgres; the SQL is plain enough to port.
6. **Data that looks fixable but isn't.** Ambiguous phones, junk titles and free-mail orphans are left as they are and show up in the health score. Guessing would make the CRM look cleaner while making it less true.

## Honest limits

- The 1,000 records are synthetic, made by [`src/nightjar/seed.py`](src/nightjar/seed.py) with known faults. Real orgs have stranger ones.
- The 45 replies were hand-written for this repo. That is enough to catch regressions, but too few to claim 97.8% in the wild.
- The HubSpot adapter's read path has been run against a live developer portal. Its write path is covered by mocked tests only (the available key was read-only). A Salesforce adapter is not built yet; it plugs into the same 6-method `CRM` protocol in [`src/nightjar/crm/base.py`](src/nightjar/crm/base.py).

## Layout

```
src/nightjar/
  audit.py            write-ahead audit log + rollback
  crm/                CRM protocol, DuckDB sandbox, HubSpot adapter
  hygiene/            normalize, persona, dedupe, nightly orchestration
  replies/            webhook normalization, candidate spans + date math, classifier, router
  drex.py             System-1 model client (typed questions, replay cache)
  cli.py, api.py, slack.py, seed.py
sql/                  schema, L2A matching, health score view
evals/                labeled replies, eval runner, replayable model answers
tests/                56 tests: rollback, conflicts, dedupe edge cases, L2A SQL, replies, HubSpot mapping, API
docs/                 eval report, sample CLI sessions
```
