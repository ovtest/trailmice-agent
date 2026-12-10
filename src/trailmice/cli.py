"""Command line: ingest inquiries, run the agent, inspect results and traces."""

from __future__ import annotations

import argparse
import shutil
import sys
import textwrap
from pathlib import Path

import yaml

from trailmice.adapters.llm.base import LLMClient
from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.config import Settings
from trailmice.domain import Inquiry, NewInquiry, Source, State
from trailmice.runtime import Runtime


def _samples(settings: Settings) -> dict[str, dict]:
    return yaml.safe_load((settings.data_dir / "samples" / "inquiries.yaml").read_text(encoding="utf-8"))["samples"]


def _llm(args: argparse.Namespace) -> LLMClient:
    if args.script:
        return ScriptedLLM.from_file(Path(args.script))
    sys.exit("No model configured yet: pass --script FILE. (The OpenAI client arrives in milestone M2.)")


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

    ls = sub.add_parser("list", help="list inquiries")
    ls.add_argument("--state", choices=[s.value for s in State])

    show = sub.add_parser("show", help="show an inquiry, its draft and the agent trace")
    show.add_argument("id", help="inquiry id or unique prefix")

    demo = sub.add_parser("demo", help="ingest the Greenfield sample and run the scripted agent on it")
    demo.add_argument("--script", default=None)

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

    rt = Runtime.build(settings)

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
        result = rt.runner(_llm(args)).run_next()
        if result is None:
            print("Queue is empty.")
            return 0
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
