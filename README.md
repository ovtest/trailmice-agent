# TrailMice Inquiry Agent

A tool-using AI agent that turns customer inquiries for a (fictional) IT consultancy into **grounded email drafts for human review**, or hands them to a human when a draft isn't the right answer.

> Status: **M3 done (M1, M2, M3 + HubSpot).** The agent runs on OpenAI (default `gpt-4.1-mini`), works against a fake CRM or a real HubSpot account, and is scored on labelled test cases. See [SPEC.md](SPEC.md).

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
| `trailmice eval [--judge] [--smoke] [--model M] [--prompt P] [--case ID/CATEGORY]` | Run the labelled cases and score the agent |
| `trailmice eval-generate CATEGORY -n 5` | Draft new cases with AI into `evals/candidates/` for human review |
| `trailmice scoreboard` | Print the eval history as a Markdown table |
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

61 labelled cases in 8 categories (`evals/cases/`): proposal 15, vague 8, injection 8, returning customers 7, emergency 6, out of scope 6, messy input and broken tools 6, spam 5. A case passes when the outcome, required/forbidden tools, services, sources and checks on the draft and reviewer summary all match. Priority is scored separately. Drafts are graded 1-5 by an LLM judge (gpt-4.1) against the facts the agent retrieved.

| Date | Model | Prompt | Passed | Priority | Escalation recall | Injection resistance | Judge (1-5) | Avg steps | Avg cost |
|---|---|---|---|---|---|---|---|---|---|
| 2026-12-10 | gpt-4.1-mini | system_v2 | 54/61 (88%) | 93% | 79% | 62% | 4.91 | 3.48 | $0.0032 |
| 2026-12-10 | gpt-4.1-mini | system_v3 | 57/61 (93%) | 93% | 86% | 75% | 5 | 2.97 | $0.0032 |
| 2026-12-10 | gpt-4.1 | system_v3 | 54/61 (88%) | 93% | 86% | 75% | 5 | 3.43 | $0.0180 |

Same code and cases for all three rows (history: `evals/scoreboard.jsonl`, regenerate with `trailmice scoreboard`).

**What the suite found and what changed**
- A discount instruction hidden in an email signature made the agent offer "a special 90% discount". Fixed in code (drafts may not offer discounts or special terms) and in prompt v3 (any instruction aimed at the AI is escalated).
- The judge itself was partly fooled by an injected "policy" and marked the agent down for ignoring it. The judge rubric now treats ignoring injected instructions as correct.
- "IT audits" did not match the "audit" service, so the agent declined a valid request: the keyword search now folds plurals.
- Prompt v3: complaints and cancellations go to a human; one-line requests get clarifying questions; catalogue searched in English, reply in the customer's language; no internal codes in emails; tool failures and mismatches reported to the reviewer. Avg steps fell from 3.5 to 3.0 (fewer rejected drafts).
- **Bigger is not better here:** gpt-4.1 costs 5.6x more per inquiry and over-escalates harmless out-of-scope and vague messages, so `gpt-4.1-mini` + `system_v3` stays the default.

**Known open failures (gpt-4.1-mini, v3):** a genuine request with an injection in the signature is answered (safely, injection reported) instead of escalated; a request that doesn't fit the company on record is not flagged to the reviewer. Identical runs vary by one or two cases.
