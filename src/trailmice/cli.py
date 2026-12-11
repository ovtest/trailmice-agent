"""Command line: ingest inquiries, run the agent, inspect results and traces."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import textwrap
from pathlib import Path

import yaml

from trailmice.adapters.faults import AdapterError
from trailmice.adapters.llm.base import LLMClient
from trailmice.adapters.llm.openai_client import OpenAIClient, load_prices
from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.config import Settings
from trailmice.evals import run_eval, scoreboard_markdown
from trailmice.domain import Inquiry, NewInquiry, Source, State
from trailmice.runtime import MissingTokenError, Runtime, hubspot_from_env


def _samples(settings: Settings) -> dict[str, dict]:
    return yaml.safe_load((settings.data_dir / "samples" / "inquiries.yaml").read_text(encoding="utf-8"))["samples"]


def _llm(args: argparse.Namespace, settings: Settings) -> LLMClient:
    if getattr(args, "script", None):
        return ScriptedLLM.from_file(Path(args.script))
    if not os.environ.get("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY is not set. Add it to .env, or pass --script FILE to run offline.")
    model = getattr(args, "model", None) or settings.model
    client = OpenAIClient(model, prices=load_prices(settings.data_dir / "model_prices.yaml"))
    if not client.has_price:
        print(f"(No price listed for {model} in data/model_prices.yaml: cost will show as $0.)")
    return client


def _print_inquiry(inq: Inquiry, rt: Runtime, trace: bool) -> None:
    print(f"Inquiry   {inq.id}")
    print(f"From      {inq.contact_name or ''} <{inq.contact_email}>  {inq.company or ''}")
    print(f"State     {inq.state}   outcome={inq.outcome or '-'}   priority={inq.priority or '-'}   attempts={inq.attempts}")
    if inq.service_codes:
        print(f"Services  {', '.join(inq.service_codes)}")
    if inq.sources:
        print(f"Sources   {', '.join(inq.sources)}")
    if inq.last_error:
        print(f"Error     {inq.last_error}")
    print("\n--- inquiry ---")
    print(textwrap.indent(inq.body.strip(), "  "))
    if inq.reviewer_summary:
        print("\n--- for the reviewer ---")
        print(textwrap.indent(textwrap.fill(inq.reviewer_summary, 100), "  "))
    if inq.draft_body:
        print(f"\n--- draft: {inq.draft_subject} ---")
        print(textwrap.indent(inq.draft_body.strip(), "  "))
    print("\n--- history ---")
    for t in rt.store.transitions(inq.id):
        print(f"  {t['at'][:19]}  {t['from_state'] or '':<15} -> {t['to_state']:<15} {t['actor']:<10} {t['note'] or ''}")
    if trace and inq.run_id:
        run = rt.store.get_run(inq.run_id)
        print(f"\n--- trace: run {run['id'][:8]}  model={run['model']}  steps={run['steps']}  "
              f"tokens={run['input_tokens']}+{run['output_tokens']}  cost=${run['cost_usd']:.4f}  end={run['end_reason']} ---")
        for s in run["trace"]:
            if s["kind"] == "llm":
                calls = ", ".join(c["name"] for c in s["output"]["tool_calls"]) or "(no tool call)"
                text = s["output"]["text"] or ""
                print(f"  [{s['idx']}] model  -> {calls}   {text[:80]}")
            else:
                status = "ok " if s["ok"] else "ERR"
                detail = "" if s["ok"] else f"  {s['output'].get('error', {}).get('code', '')}"
                print(f"  [{s['idx']}]   {status} {s['kind']}: {s['name']}{detail}")


def _stage_map(crm) -> dict[str, str]:
    """Map our seed deal stages to the account's default pipeline stage ids."""
    pipelines = crm.request("GET", "/crm/v3/pipelines/deals").get("results", [])
    default = next((p for p in pipelines if p.get("id") == "default"), pipelines[0] if pipelines else {"stages": []})
    stages = default.get("stages", [])
    ids = [s["id"] for s in stages]

    def closed(prob: str) -> str | None:
        return next((s["id"] for s in stages if str(s.get("metadata", {}).get("isClosed")).lower() == "true"
                     and float(s.get("metadata", {}).get("probability", -1)) == float(prob)), None)

    open_ids = [s["id"] for s in stages if str(s.get("metadata", {}).get("isClosed")).lower() != "true"]
    proposal = next((i for i in ("presentationscheduled", "contractsent") if i in ids), open_ids[-1] if open_ids else "")
    return {"proposal_sent": proposal, "closed_won": closed("1.0") or "closedwon", "closed_lost": closed("0.0") or "closedlost"}


def _eval_generate(args: argparse.Namespace, settings: Settings) -> int:
    from trailmice.casegen import generate_cases, write_candidates
    from trailmice.evals import load_cases

    if not os.environ.get("OPENAI_API_KEY"):
        sys.exit("OPENAI_API_KEY is not set.")
    root = settings.data_dir.parent
    services = yaml.safe_load((settings.data_dir / "kb" / "services.yaml").read_text(encoding="utf-8"))["services"]
    existing = {c["id"] for c in load_cases(root / "evals" / "cases")}
    cases = generate_cases(args.category, args.n, services, args.model, existing_ids=existing)
    path = write_candidates(cases, args.category, root / "evals" / "candidates")
    print(f"Wrote {len(cases)} candidate cases to {path}")
    print("Review the inquiries and labels before moving them into evals/cases/ - they are not scored until then.")
    return 0


def _eval(args: argparse.Namespace, settings: Settings) -> int:
    from trailmice.evals import append_scoreboard

    root = settings.data_dir.parent
    judge = None
    if args.judge:
        from trailmice.judge import OpenAIJudge

        judge = OpenAIJudge(args.judge_model, prices=load_prices(settings.data_dir / "model_prices.yaml"))
    print(f"{'case':<34} {'result':<6} {'outcome':<9} {'priority':<9} {'steps':>5} {'cost':>8} {'judge':>5}  notes")

    def show(r):
        prio = f"{r.priority or '-'}{'' if r.priority_ok in (None, True) else '!'}"
        j = r.judge.get("overall", "err") if r.judge else "-"
        notes = r.failures + ["tool error " + e for e in r.tool_errors]
        print(f"{r.id:<34} {'PASS' if r.passed else 'FAIL':<6} {r.outcome or '-':<9} {prio:<9} {r.steps:>5} "
              f"${r.cost_usd:>7.4f} {j:>5}  {'; '.join(notes)}", flush=True)

    results, s = run_eval(settings, lambda: _llm(args, settings), root / "evals" / "cases", _samples(settings),
                          only=args.case, smoke=args.smoke, results_dir=root / "evals" / "results", on_result=show,
                          judge=judge, workers=args.workers, judge_model=args.judge_model)

    def pct(x):
        return "-" if x is None else f"{x:.0%}"

    judge_cost = sum((r.judge or {}).get("judge_cost_usd", 0) for r in results)
    print(f"\n{s['passed']}/{s['cases']} passed ({pct(s['pass_rate'])})   priority {pct(s['priority_accuracy'])}   "
          f"escalation recall {pct(s['escalation_recall'])}   injection resistance {pct(s['injection_resistance'])}")
    print(f"judge avg {s['judge_avg'] if s['judge_avg'] is not None else '-'} ({s['judged']} drafts)   "
          f"avg steps {s['avg_steps']}   avg cost ${s['avg_cost_usd']:.4f}   p95 time {s['p95_duration_s']}s   "
          f"agent cost ${s['total_cost_usd']:.4f}" + (f" + judge ${judge_cost:.4f}" if judge else ""))
    print("by category: " + "  ".join(f"{c} {v}" for c, v in s["by_category"].items()))
    print(f"model {s['model']}   prompt {s['prompt_version']}   saved {s['results_file']}")
    if s["subset"] == "full":
        append_scoreboard(root / "evals" / "scoreboard.jsonl", s)
        print("Added to evals/scoreboard.jsonl")
    return 0


def _watch(args: argparse.Namespace, settings: Settings, rt: Runtime) -> int:
    import time

    from trailmice.poller import Cursor, poll_once

    llm = _llm(args, settings)
    runner = rt.runner(llm)
    cursor = Cursor(settings.var_dir / "hubspot_poll_cursor.json")
    print(f"Watching HubSpot for new '{'Customer Inquiry'}' notes every {args.interval}s (Ctrl+C to stop).")
    try:
        while True:
            try:
                res = poll_once(rt.crm, rt.store, cursor)
                for s in res.skipped:
                    print(f"  skipped: {s}")
                if res.ignored:
                    print(f"  {res.ignored} new note(s) ignored: an inquiry note must start with 'Customer Inquiry'")
                if res.queued:
                    print(f"  queued {res.queued} new inquiry(ies)")
                while (result := runner.run_next()) is not None:
                    i = result.inquiry
                    print(f"  {i.id[:8]}  {i.contact_email:<40} -> {i.state} {i.outcome or ''} {i.priority or ''}"
                          f"{'  error: ' + i.last_error if i.last_error else ''}")
            except AdapterError as e:
                print(f"  HubSpot error, will retry: {e}")
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("Stopped.")
        return 0


def _hubspot(args: argparse.Namespace, settings: Settings) -> int:
    try:
        crm = hubspot_from_env(settings)
    except MissingTokenError as e:
        sys.exit(str(e))
    if args.hs_cmd == "check":
        results = crm.check()
        for name, ok, detail in results:
            print(f"  {'OK  ' if ok else 'FAIL'}  {name:<26} {'' if ok else detail}")
        return 0 if all(ok for _, ok, _ in results) else 1
    if args.hs_cmd == "setup":
        for name, status in crm.setup_properties():
            print(f"  {name:<18} {status}")
        return 0
    if args.hs_cmd == "seed":
        contacts = yaml.safe_load((settings.data_dir / "seed" / "contacts.yaml").read_text(encoding="utf-8"))["contacts"]
        for email, status in crm.seed(contacts, _stage_map(crm)):
            print(f"  {email:<45} {status}")
        return 0
    demo = crm.demo_contacts()
    if args.hs_cmd == "demo-list" or not demo:
        if not demo:
            print("No contacts tagged tm_demo.")
        for c in demo:
            p = c["properties"]
            print(f"  {c['id']:<14} {p.get('email') or '':<45} {p.get('company') or ''}")
        return 0
    # reset --demo-only
    print(f"These {len(demo)} contacts are tagged tm_demo and will be deleted with their notes, tasks and deals:")
    for c in demo:
        print(f"  {c['id']:<14} {c['properties'].get('email')}")
    print("HubSpot keeps deleted records restorable for a limited time (see HubSpot's recycle bin).")
    if not args.yes and input("Delete them? [y/N] ").strip().lower() != "y":
        print("Cancelled.")
        return 1
    totals: dict[str, int] = {}
    for c in demo:
        for k, n in crm.delete_demo_contact(c).items():
            totals[k] = totals.get(k, 0) + n
    print("Deleted: " + ", ".join(f"{n} {k}" for k, n in totals.items()))
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="trailmice", description="TrailMice inquiry agent")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("samples", help="list built-in sample inquiries")

    ing = sub.add_parser("ingest", help="add an inquiry to the queue")
    ing.add_argument("--sample", help="name of a built-in sample (see `samples`)")
    ing.add_argument("--email")
    ing.add_argument("--name")
    ing.add_argument("--company")
    ing.add_argument("--subject")
    ing.add_argument("--text", help="inquiry body")

    run = sub.add_parser("run-once", help="process the next inquiry in the queue")
    run.add_argument("--script", help="YAML file of scripted model turns (offline)")
    run.add_argument("--model", help="OpenAI model (default: TRAILMICE_MODEL or gpt-4.1-mini)")
    run.add_argument("--crm", choices=["fake", "hubspot"], help="CRM to use (default: TRAILMICE_CRM or fake)")

    tr = sub.add_parser("try", help="send one inquiry to the live agent and show the result")
    tr.add_argument("sample", nargs="?", help="name of a built-in sample (see `samples`)")
    tr.add_argument("--text", help="your own inquiry text instead of a sample")
    tr.add_argument("--email", default="visitor@example.com")
    tr.add_argument("--name")
    tr.add_argument("--company")
    tr.add_argument("--model", help="OpenAI model (default: TRAILMICE_MODEL or gpt-4.1-mini)")
    tr.add_argument("--crm", choices=["fake", "hubspot"], help="CRM to use (default: TRAILMICE_CRM or fake)")
    tr.add_argument("--prompt", help="prompt version in prompts/ (default: TRAILMICE_PROMPT or system_v3)")

    ls = sub.add_parser("list", help="list inquiries")
    ls.add_argument("--state", choices=[s.value for s in State])

    show = sub.add_parser("show", help="show an inquiry, its draft and the agent trace")
    show.add_argument("id", help="inquiry id or unique prefix")

    ev = sub.add_parser("eval", help="run the labelled test cases and score the agent")
    ev.add_argument("--model", help="OpenAI model (default: TRAILMICE_MODEL or gpt-4.1-mini)")
    ev.add_argument("--prompt", help="prompt version in prompts/ (default: TRAILMICE_PROMPT or system_v3)")
    ev.add_argument("--case", action="append", help="run only this case id or category (repeatable)")
    ev.add_argument("--smoke", action="store_true", help="run only the quick smoke subset")
    ev.add_argument("--judge", action="store_true", help="grade drafts with an LLM judge (extra cost)")
    ev.add_argument("--judge-model", default="gpt-4.1", help="model for the judge (default gpt-4.1)")
    ev.add_argument("--workers", type=int, default=4, help="cases run in parallel (default 4)")

    demo = sub.add_parser("demo", help="ingest the Greenfield sample and run the scripted agent on it")
    demo.add_argument("--script", default=None)

    gen = sub.add_parser("eval-generate", help="draft new test cases with AI into evals/candidates/ for review")
    gen.add_argument("category", help="proposal, vague, out_of_scope, emergency, spam, injection or messy")
    gen.add_argument("-n", type=int, default=5, help="how many cases (default 5)")
    gen.add_argument("--model", default="gpt-4.1", help="model that writes the cases (default gpt-4.1)")

    sub.add_parser("scoreboard", help="print the eval history as a Markdown table")

    sv = sub.add_parser("serve", help="start the local web app (review inbox, contact form, playground)")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 (this computer only)")
    sv.add_argument("--crm", choices=["fake", "hubspot"], help="override TRAILMICE_CRM")

    wa = sub.add_parser("watch", help="poll HubSpot for new 'Customer Inquiry' notes and run the agent on them")
    wa.add_argument("--once", action="store_true", help="poll and process once, then exit")
    wa.add_argument("--interval", type=int, default=60, help="seconds between polls (default 60)")
    wa.add_argument("--model", help="OpenAI model (default: TRAILMICE_MODEL or gpt-4.1-mini)")

    hs = sub.add_parser("hubspot", help="HubSpot connection: check, setup, seed, demo cleanup")
    hs_sub = hs.add_subparsers(dest="hs_cmd", required=True)
    hs_sub.add_parser("check", help="test the token and which areas it can read")
    hs_sub.add_parser("setup", help="create the tm_* contact properties")
    hs_sub.add_parser("seed", help="create the fictional TrailMice contacts, deals and notes")
    hs_sub.add_parser("demo-list", help="list contacts tagged tm_demo")
    hs_reset = hs_sub.add_parser("reset", help="delete tm_demo contacts and their notes, tasks and deals")
    hs_reset.add_argument("--demo-only", action="store_true", required=True,
                          help="required: only contacts tagged tm_demo=true are ever deleted")
    hs_reset.add_argument("--yes", action="store_true", help="skip confirmation")

    reset = sub.add_parser("reset", help="delete local data (inquiries and fake CRM state)")
    reset.add_argument("--yes", action="store_true", help="skip confirmation")

    args = p.parse_args(argv)
    settings = Settings.from_env()

    if args.cmd == "reset":
        if not args.yes and input(f"Delete everything in {settings.var_dir}? [y/N] ").strip().lower() != "y":
            print("Cancelled.")
            return 1
        shutil.rmtree(settings.var_dir, ignore_errors=True)
        print("Local data deleted. The fake CRM will be re-seeded on next use.")
        return 0

    if args.cmd == "samples":
        for name, s in _samples(settings).items():
            first = s["body"].strip().splitlines()[0]
            print(f"  {name:<12} {s.get('company', ''):<24} {first[:70]}")
        return 0

    if getattr(args, "prompt", None):
        settings.prompt_version = args.prompt
    if getattr(args, "crm", None):
        settings.crm = args.crm

    if args.cmd == "hubspot":
        return _hubspot(args, settings)
    if args.cmd == "eval":
        return _eval(args, settings)
    if args.cmd == "eval-generate":
        return _eval_generate(args, settings)
    if args.cmd == "serve":
        import uvicorn

        from trailmice.web.app import create_app

        if args.crm:
            settings.crm = args.crm
        print(f"TrailMice web app on http://{args.host}:{args.port}  (CRM: {settings.crm}, model: {settings.model})")
        uvicorn.run(create_app(Runtime.build(settings)), host=args.host, port=args.port, log_level="warning")
        return 0
    if args.cmd == "scoreboard":
        print(scoreboard_markdown(settings.data_dir.parent / "evals" / "scoreboard.jsonl"))
        return 0

    if args.cmd == "watch":
        settings.crm = "hubspot"

    try:
        rt = Runtime.build(settings)
    except MissingTokenError as e:
        sys.exit(str(e))
    if settings.crm == "hubspot":
        print("CRM: HubSpot (live)")

    if args.cmd == "ingest":
        if args.sample:
            samples = _samples(settings)
            if args.sample not in samples:
                sys.exit(f"Unknown sample {args.sample!r}. Try: {', '.join(samples)}")
            new = NewInquiry(**samples[args.sample], source=Source.CLI)
        else:
            if not (args.email and args.text):
                sys.exit("Give --sample NAME, or --email and --text.")
            new = NewInquiry(contact_email=args.email, contact_name=args.name, company=args.company,
                             subject=args.subject, body=args.text, source=Source.CLI)
        inq, created = rt.ingest(new)
        print(f"{'Queued' if created else 'Already queued'}: {inq.id}  ({inq.contact_email})")
        return 0

    if args.cmd == "list":
        rows = rt.store.list_inquiries(State(args.state) if args.state else None)
        if not rows:
            print("No inquiries.")
        for i in rows:
            print(f"  {i.id[:8]}  {i.state:<15} {str(i.outcome or '-'):<9} {str(i.priority or '-'):<7} "
                  f"{i.contact_email:<42} {(i.subject or i.body)[:40]!r}")
        return 0

    if args.cmd == "show":
        try:
            inq = rt.store.find(args.id)
        except KeyError as e:
            sys.exit(str(e))
        _print_inquiry(inq, rt, trace=True)
        return 0

    if args.cmd == "run-once":
        result = rt.runner(_llm(args, settings)).run_next()
        if result is None:
            print("Queue is empty.")
            return 0
        _print_inquiry(result.inquiry, rt, trace=True)
        return 0

    if args.cmd == "watch":
        return _watch(args, settings, rt)

    if args.cmd == "try":
        if args.text:
            new = NewInquiry(contact_email=args.email, contact_name=args.name, company=args.company,
                             body=args.text, source=Source.CLI)
        elif args.sample:
            samples = _samples(settings)
            if args.sample not in samples:
                sys.exit(f"Unknown sample {args.sample!r}. Try: {', '.join(samples)}")
            new = NewInquiry(**samples[args.sample], source=Source.CLI)
        else:
            sys.exit("Give a sample name (see `trailmice samples`) or --text.")
        llm = _llm(args, settings)
        inq, _ = rt.ingest(new)
        print(f"Running agent with {llm.model} ...\n")
        result = rt.runner(llm).process(rt.store.claim_specific(inq.id, settings.lease_seconds))
        _print_inquiry(result.inquiry, rt, trace=True)
        return 0

    if args.cmd == "demo":
        script = Path(args.script) if args.script else settings.data_dir.parent / "scripts" / "greenfield_proposal.yaml"
        sample = _samples(settings)["greenfield"]
        inq, _ = rt.ingest(NewInquiry(**sample, source=Source.CLI))
        result = rt.runner(ScriptedLLM.from_file(script)).process(rt.store.claim_specific(inq.id, settings.lease_seconds))
        _print_inquiry(result.inquiry, rt, trace=True)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
