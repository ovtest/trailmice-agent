# TrailMice Inquiry Agent

A tool-using AI agent that turns customer inquiries for a (fictional) IT consultancy into **grounded email drafts for human review**, or hands them to a human when a draft isn't the right answer.

> Status: **M1 — skeleton.** The agent loop, tools, guardrails, state machine and traces run end-to-end offline using a scripted model. The OpenAI model arrives in M2. See [SPEC.md](SPEC.md).

## Quick start (Windows PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\trailmice demo
```

`demo` queues the Greenfield Construction sample and runs the agent with a scripted model, then prints the draft, the reviewer summary, the state history and the step-by-step trace.

## Commands

| Command | What it does |
|---|---|
| `trailmice samples` | List built-in sample inquiries |
| `trailmice ingest --sample NAME` | Queue a sample (or `--email … --text …` for your own) |
| `trailmice run-once --script FILE` | Process the next queued inquiry with scripted model turns |
| `trailmice list [--state STATE]` | List inquiries |
| `trailmice show ID` | Inquiry, draft, history and agent trace (ID prefix is enough) |
| `trailmice reset --yes` | Delete local data in `var/` |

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
