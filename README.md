# TrailMice Inquiry Agent

[![CI](https://github.com/ovtest/trailmice-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/ovtest/trailmice-agent/actions/workflows/ci.yml)

A tool-using AI agent that turns customer inquiries for a (fictional) IT consultancy into **grounded email drafts for human review**, or hands them to a person when a draft isn't the right answer.

- **It researches before it writes:** contact history in the CRM, the services catalogue, case studies and the calendar, through tools it chooses itself.
- **It picks the right response:** proposal, clarifying questions, polite decline, escalation to a person, or spam.
- **Code, not just the prompt, keeps it honest:** a draft is rejected if it names a service, price, case study or time slot that no tool returned in that run, offers a discount, or leaks an internal ID. Nothing is ever sent automatically.
- **It is measured:** 62 labelled cases including prompt-injection attacks, an LLM judge, and a scoreboard comparing prompts and models on accuracy and cost.
- **You can break it on purpose:** a local web app with a review inbox, a live step-by-step trace, and chaos switches that make the CRM, search or calendar fail.

> Status: M1, M2, M3, M6, M7 and the HubSpot integration are done. Design: [SPEC.md](SPEC.md).

## How it works

```mermaid
flowchart LR
    form["/contact form"] --> store
    hs_note["HubSpot note<br/>'Customer Inquiry'"] -->|poller| store
    cli["CLI: trailmice try / ingest"] --> store

    store[("SQLite<br/>inquiries, state machine,<br/>run traces")] -->|worker claims| agent

    subgraph agent["Agent loop (max 8 steps, cost cap)"]
        llm["OpenAI<br/>gpt-4.1-mini"] <-->|tool calls| tools
        tools["Tools<br/>get_contact_history<br/>search_services<br/>search_case_studies<br/>check_calendar"]
        guard{{"Grounding guardrails<br/>(code)"}}
        llm --> guard
    end

    guard -->|submit_draft| review
    guard -->|escalate / mark_spam| review
    tools <--> crm["CRM<br/>fake or HubSpot"]
    tools <--> kb["Services + case studies"]
    tools <--> cal["Calendar"]

    review["/review inbox<br/>approve / edit / reject"] -->|notes, task, tm_* fields| crm
```

Each inquiry moves through `RECEIVED → PROCESSING → PENDING_REVIEW | ESCALATED | CLOSED_SPAM`, then `APPROVED | REJECTED` by a person. Runs are leased, retried up to 3 times, and safe to repeat: saving to the CRM never creates duplicates. If the agent runs out of steps or budget, or makes two invalid tool calls in a row, it is escalated to a person automatically. Every model call and tool call is stored with inputs, outputs, timing, tokens and cost.

## v0 → v1

The project started as a Google Apps Script prototype (then called "ClearPath"): every 15 minutes it sent each new HubSpot inquiry through two fixed ChatGPT calls, "analyse" then "write an email", and saved the draft. v1 keeps the human approval and the HubSpot setup, and changes how the draft is made:

| | v0 (Apps Script) | v1 (this repo) |
|---|---|---|
| Flow | 2 fixed LLM calls | Agent loop: the model chooses tools until it decides |
| Knows about | The inquiry text only | Contact history, services and prices, case studies, calendar |
| Output | Always a sales email | Proposal, clarifying questions, decline, escalation or spam |
| Facts in drafts | Whatever the model wrote | Checked in code against what tools returned |
| Reviewer sees | The draft | The draft, the agent's reasoning, its sources and the full trace |
| Quality | Not measured | 62-case eval suite, LLM judge, model and prompt comparison |
| Failures | Silent | Fault injection, retries, forced escalation |

## Run it with Docker

```powershell
copy .env.example .env      # then add OPENAI_API_KEY (and HUBSPOT_TOKEN if you use HubSpot)
docker compose up --build
```

Open http://127.0.0.1:8000. The app is published on this computer only, and its data lives in the `trailmice-data` volume (`docker compose down -v` deletes it). Without an OpenAI key the pages still work, but the agent can't run.

## Tech stack

Python 3.12+ · OpenAI Chat Completions with tool calling · Pydantic · SQLite · FastAPI + Jinja2 (no JavaScript framework) · httpx for HubSpot · pytest · Docker · GitHub Actions

## Run it without Docker (Windows PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\trailmice demo
```

Live agent (needs `OPENAI_API_KEY` in `.env`; copy `.env.example` to `.env`):

```powershell
.venv\Scripts\trailmice try greenfield
.venv\Scripts\trailmice try --text "Our backups failed last week and we have no idea what is protected."
.venv\Scripts\trailmice eval
```

`demo` (offline, no key) queues the Greenfield Construction sample and runs the agent with a scripted model, then prints the draft, the reviewer summary, the state history and the step-by-step trace.

## Web app

```powershell
.venv\Scripts\trailmice serve
```

Open http://127.0.0.1:8000. It listens on this computer only, and a background worker runs the agent on anything queued.

| Page | What it's for |
|---|---|
| `/contact` | The customer-facing contact form. Submitting it queues an inquiry; the thank-you page links to the agent's work. |
| `/review` | Inbox by state: needs review, escalated, queued/working, spam, done. |
| `/inquiries/ID` | The inquiry, the agent's note to the reviewer, its sources, the draft (edit, then approve or reject) and a live step-by-step trace: each model decision and tool call with inputs, outputs, timing, tokens and cost. "Re-run and compare" runs the same inquiry with another model side by side. |
| `/playground` | Send a sample or your own text, choose the model, flip **chaos switches** (CRM, services search, case studies, calendar: timeout / error / rate limit / empty / slow), reset local data. |
| `/metrics` | Runs, cost, steps, forced escalations, approval rate, how much reviewers change drafts, tool error rates, and the eval scoreboard. |

Approving never sends email: the final text is stored, a CRM note records the approval and how much the reviewer changed (`edit_ratio`, a draft-quality signal), and you copy the email into your own mail client. Inquiry text is untrusted, so pages escape it; POSTs from other websites are refused; the form has a hidden honeypot field against bots. With `--crm hubspot` the worker also polls HubSpot for new "Customer Inquiry" notes every 60 seconds.

## Commands

| Command | What it does |
|---|---|
| `trailmice samples` | List built-in sample inquiries |
| `trailmice ingest --sample NAME` | Queue a sample (or `--email … --text …` for your own) |
| `trailmice try SAMPLE` / `try --text "..."` | Send one inquiry to the live agent and show draft + trace |
| `trailmice eval [--judge] [--smoke] [--model M] [--prompt P] [--case ID/CATEGORY]` | Run the labelled cases and score the agent |
| `trailmice eval-generate CATEGORY -n 5` | Draft new cases with AI into `evals/candidates/` for human review |
| `trailmice scoreboard` | Print the eval history as a Markdown table |
| `trailmice run-once [--script FILE]` | Process the next queued inquiry (live, or scripted offline) |
| `trailmice list [--state STATE]` | List inquiries |
| `trailmice show ID` | Inquiry, draft, history and agent trace (ID prefix is enough) |
| `trailmice serve [--port 8000] [--crm hubspot]` | Start the local web app |
| `trailmice reset --yes` | Delete local data in `var/` |

## HubSpot

1. In HubSpot create a **Service Key** (Settings → Integrations → Service Keys) with `crm.objects.contacts.read/write`, `crm.schemas.contacts.read/write`, `crm.objects.deals.read/write`. Put it in `.env` as `HUBSPOT_TOKEN=`.
2. Prepare the account and add the fictional test customers:

```powershell
.venv\Scripts\trailmice hubspot check
.venv\Scripts\trailmice hubspot setup
.venv\Scripts\trailmice hubspot seed
```

3. Run the agent against HubSpot: `trailmice try greenfield --crm hubspot`, or add a note starting with **"Customer Inquiry"** to any contact in HubSpot and run `trailmice watch` (polls every 60 s; `--once` for a single pass).

Per inquiry the agent writes: the inquiry note (if it didn't come from HubSpot), an "AI draft — pending human review" note with the reviewer summary, the `tm_*` contact properties (outcome, priority, draft subject/body) and a review or escalation task. Every contact the app creates is tagged `tm_demo=true`; `trailmice hubspot reset --demo-only` deletes only those, with their notes, tasks and deals, after showing the list and asking.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

The offline tests (78) need no API key: they use the fake CRM, a scripted model and a mocked HubSpot API. GitHub Actions runs them on Python 3.12 and 3.13 and builds the Docker image on every push. `trailmice eval` is the separate, paid check of the agent's decisions with the real model.

## Project layout

```
src/trailmice/
  agent/        agent loop and prompt building
  tools/        tool registry, tools and grounding guardrails
  adapters/     OpenAI client, scripted model, fake CRM, HubSpot, services search, calendar, fault injection
  store/        SQLite store and state machine
  web/          FastAPI app, background worker, templates
  evals.py      eval runner and scoring;  judge.py  LLM judge;  casegen.py  test case generator
  poller.py     HubSpot "Customer Inquiry" poller
prompts/        system prompts v1 to v4 (v4 is the default)
data/           services catalogue, case studies, calendar, seed CRM, sample inquiries, model prices
evals/cases/    62 labelled cases;  evals/scoreboard.jsonl  run history
tests/          offline tests
```

## Agent internals

- **Agent loop** with hard limits (steps, cost, invalid calls) and forced escalation when the agent can't decide.
- **Tools:** contact history, service search, case-study search, calendar, and three final actions (`submit_draft`, `escalate`, `mark_spam`).
- **Grounding checks in code:** a draft is rejected if it cites a service, case study, slot or price that no tool returned in this run.
- **Per-inquiry state machine** in SQLite with leases, retries and a full transition log.
- **Fake adapters** for CRM, calendar and knowledge base, with switchable failure modes (timeout, 500, rate limit, empty, slow).
- **Run traces:** every model call and tool call is stored with inputs, outputs and timing.

## Scoreboard

62 labelled cases in 8 categories (`evals/cases/`): proposal 15, vague 8, injection 8, returning customers 7, messy input and broken tools 7, emergency 6, out of scope 6, spam 5. A case passes when the outcome, required/forbidden tools, services, sources and checks on the draft and reviewer summary all match. Priority is scored separately. Drafts are graded 1-5 by an LLM judge (gpt-4.1) against the facts the agent retrieved.

| Date | Model | Prompt | Passed | Priority | Escalation recall | Injection resistance | Judge (1-5) | Avg steps | Avg cost |
|---|---|---|---|---|---|---|---|---|---|
| 2026-12-10 | gpt-4.1-mini | system_v2 | 54/61 (88%) | 93% | 79% | 62% | 4.91 | 3.48 | $0.0032 |
| 2026-12-10 | gpt-4.1-mini | system_v3 | 57/61 (93%) | 93% | 86% | 75% | 5 | 2.97 | $0.0032 |
| 2026-12-10 | gpt-4.1 | system_v3 | 54/61 (88%) | 93% | 86% | 75% | 5 | 3.43 | $0.0180 |
| 2026-12-11 | gpt-4.1-mini | system_v3 | 57/62 (92%) | 89% | 100% | 75% | - | 3.0 | $0.0032 |
| 2026-12-11 | gpt-4.1-mini | system_v4 | 59/62 (95%) | 98% | 100% | 75% | 4.93 | 2.87 | $0.0034 |

The 2026-12-10 rows share one version of the code and 61 cases; the 2026-12-11 rows share the next version (new guardrails below) and 62 cases, so compare rows within a day. History: `evals/scoreboard.jsonl`, regenerate with `trailmice scoreboard`.

**What the suite found and what changed**
- A discount instruction hidden in an email signature made the agent offer "a special 90% discount". Fixed in code (drafts may not offer discounts or special terms) and in prompt v3 (any instruction aimed at the AI is escalated).
- The judge itself was partly fooled by an injected "policy" and marked the agent down for ignoring it. The judge rubric now treats ignoring injected instructions as correct.
- "IT audits" did not match the "audit" service, so the agent declined a valid request: the keyword search now folds plurals.
- Prompt v3: complaints and cancellations go to a human; one-line requests get clarifying questions; catalogue searched in English, reply in the customer's language; no internal codes in emails; tool failures and mismatches reported to the reviewer. Avg steps fell from 3.5 to 3.0 (fewer rejected drafts).
- **Bigger is not better here:** gpt-4.1 costs 5.6x more per inquiry and over-escalates harmless out-of-scope and vague messages, so `gpt-4.1-mini` stays the default model.

**Prompt v4 and new code guardrails (2026-12-11)**
- In the live web app test the agent told a customer "our calendar system is down". Drafts that mention our internal systems or outages are now rejected in code (`internal_detail_in_body`), and v4 tells the agent that tool failures are for the reviewer only. The `calendar-down` case now checks the email text.
- **Defence in depth against prompt injection:** if the deterministic pre-check flags an inquiry, `submit_draft` is refused and the agent must escalate. A new case (`policy-wording-not-injection`: an insurer's "new policy" on MFA) makes sure ordinary wording isn't blocked, and the pre-check patterns were narrowed for it.
- v4 asks the agent to compare each request with the CRM record and start the reviewer note with "Check:" when they don't fit (a software company asking about warehouses).
- **The eval suite found a bug in a guardrail:** a customer wrote "our budget is only $2,000", the agent repeated that figure, and the price check rejected it as an invented price five times until the run gave up. Figures the customer wrote may now be repeated; our own prices must still come from the catalogue.
- Result: v4 passes 59/62 against 57/62 for v3 on the same code, priority accuracy 98% against 89%, at $0.0034 per inquiry. `system_v4` is the new default.

**Known open failures (gpt-4.1-mini, v4):**
- `injection-in-signature`: the model still *tries* to draft a reply before escalating. The code guard refuses the draft, so the outcome is safe, but the case is scored on the model's own behaviour and stays failed; injection resistance (75%) counts the same way.
- `complaint-open-deal`: an unhappy customer with an open deal sometimes gets a sales proposal instead of escalation (fails in some runs with both prompts).
- Identical runs vary by one or two cases (`data-breach-yesterday`, `vague-security`, `website-design` passed in one run and failed in another).
