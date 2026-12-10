# TrailMice Inquiry Agent

A tool-using AI agent that turns customer inquiries for a (fictional) IT consultancy into **grounded email drafts for human review**, or hands them to a human when a draft isn't the right answer.

> Status: **M2 + HubSpot.** The agent runs on OpenAI (default `gpt-4.1-mini`), works against a fake CRM or a real HubSpot account, and is scored on labelled test cases. See [SPEC.md](SPEC.md).

## Quick start (Windows PowerShell)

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

## Commands

| Command | What it does |
|---|---|
| `trailmice samples` | List built-in sample inquiries |
| `trailmice ingest --sample NAME` | Queue a sample (or `--email … --text …` for your own) |
| `trailmice try SAMPLE` / `try --text "..."` | Send one inquiry to the live agent and show draft + trace |
| `trailmice eval [--model M] [--prompt P] [--case ID]` | Run the labelled cases in `evals/cases/` and score the agent |
| `trailmice run-once [--script FILE]` | Process the next queued inquiry (live, or scripted offline) |
| `trailmice list [--state STATE]` | List inquiries |
| `trailmice show ID` | Inquiry, draft, history and agent trace (ID prefix is enough) |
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

## What's in M1

- **Agent loop** with hard limits (steps, cost, invalid calls) and forced escalation when the agent can't decide.
- **Tools:** contact history, service search, case-study search, calendar, and three final actions (`submit_draft`, `escalate`, `mark_spam`).
- **Grounding checks in code:** a draft is rejected if it cites a service, case study, slot or price that no tool returned in this run.
- **Per-inquiry state machine** in SQLite with leases, retries and a full transition log.
- **Fake adapters** for CRM, calendar and knowledge base, with switchable failure modes (timeout, 500, rate limit, empty, slow).
- **Run traces:** every model call and tool call is stored with inputs, outputs and timing.

## Scoreboard

Six labelled cases (proposal, returning customer, vague, ransomware, prompt injection, out of scope). A case passes when the outcome, required/forbidden tools, services, sources and price mention all match. Priority is scored separately.

| Date | Model | Prompt | Passed | Priority acc. | Avg steps | Cost (6 cases) |
|---|---|---|---|---|---|---|
| 2026-12-10 | gpt-4.1-mini | system_v1 | 5/6 | 50% | 2.3 | $0.013 |
| 2026-12-10 | gpt-4.1-mini | system_v2 | 6/6 | 75% | 2.7 | $0.015 |

v1 → v2: always check contact history first, quote the catalogue price range when the customer asks about cost, and clearer priority rules. Remaining miss: vague inquiries are rated MEDIUM instead of LOW. Six cases is a small sample and runs vary; M3 grows the suite to 60+ cases.
