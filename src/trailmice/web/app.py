"""Local web app (SPEC §10): review inbox, contact form, playground and metrics. Runs on 127.0.0.1 only.

Nothing here sends email: an approved draft is marked ready for a person to send.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from trailmice.adapters.crm import FakeCRM
from trailmice.adapters.faults import AdapterError, FaultMode
from trailmice.config import Settings
from trailmice.domain import NewInquiry, Source, State
from trailmice.runtime import Runtime
from trailmice.store.state_machine import InvalidTransition
from trailmice.web.worker import LLMFactory, Worker

HERE = Path(__file__).parent

# Operations the playground can break, with a plain label.
FAULT_OPS = {
    "crm.get_history": "CRM: customer history",
    "crm.find_or_create_contact": "CRM: find/create contact",
    "crm.save_draft": "CRM: save draft",
    "kb.search_services": "Services search",
    "kb.search_case_studies": "Case study search",
    "calendar.free_slots": "Calendar",
}
FAULT_MODES = [m.value for m in FaultMode]
MODELS = ["gpt-4.1-mini", "gpt-4.1", "gpt-4o-mini"]

TABS = {
    "review": ("Needs review", [State.PENDING_REVIEW]),
    "escalated": ("Escalated", [State.ESCALATED]),
    "active": ("Queued / working", [State.RECEIVED, State.PROCESSING, State.FAILED]),
    "spam": ("Spam", [State.CLOSED_SPAM]),
    "done": ("Done", [State.APPROVED, State.REJECTED, State.HANDED_OFF]),
    "all": ("All", list(State)),
}
ACTIVE = {State.RECEIVED, State.PROCESSING, State.FAILED}


def default_llm_factory(settings: Settings) -> LLMFactory:
    from trailmice.adapters.llm.openai_client import OpenAIClient, load_prices

    prices = load_prices(settings.data_dir / "model_prices.yaml")

    def make(model: str):
        import os

        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("OPENAI_API_KEY is not set: add it to .env and restart.")
        return OpenAIClient(model, prices=prices)

    return make


def create_app(rt: Runtime | None = None, llm_factory: LLMFactory | None = None, start_worker: bool = True) -> FastAPI:
    settings = rt.settings if rt else Settings.from_env()
    rt = rt or Runtime.build(settings)
    worker = Worker(rt, llm_factory or default_llm_factory(settings))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="TrailMice agent", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.rt, app.state.worker = rt, worker
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")  # autoescape on: inquiry text is untrusted
    templates.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, default=str)
    samples: dict[str, dict] = yaml.safe_load(
        (settings.data_dir / "samples" / "inquiries.yaml").read_text(encoding="utf-8"))["samples"]

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        """Block other websites from posting to this local app (approve/reset buttons)."""
        if request.method == "POST":
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return Response("Cross-site request blocked.", status_code=403)
        return await call_next(request)

    def page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        counts = {key: sum(1 for i in rt.store.list_inquiries() if i.state in states)
                  for key, (_, states) in TABS.items() if key in ("review", "escalated", "active")}
        return templates.TemplateResponse(request, name, {
            "worker": worker.status(), "crm": settings.crm, "counts": counts, "faults": rt.faults.modes,
            "fault_labels": FAULT_OPS, **ctx})

    def get_or_404(inquiry_id: str):
        try:
            return rt.store.get(inquiry_id)
        except KeyError:
            raise HTTPException(404, "No such inquiry") from None

    def trace_for(inq) -> tuple[dict | None, list[dict]]:
        runs = rt.store.latest_runs(inq.id)
        if not runs:
            return None, []
        run = rt.store.get_run(runs[-1]["id"])
        return run, run["trace"]

    # ---- review --------------------------------------------------------

    @app.get("/")
    def home():
        return RedirectResponse("/review", status_code=303)

    @app.get("/review", response_class=HTMLResponse)
    def review(request: Request, tab: str = "review"):
        if tab not in TABS:
            tab = "review"
        label, states = TABS[tab]
        items = [i for i in rt.store.list_inquiries() if i.state in states]
        items.sort(key=lambda i: i.received_at, reverse=True)
        refresh = any(i.state in ACTIVE for i in rt.store.list_inquiries())
        return page(request, "review.html", tabs=TABS, tab=tab, items=items, refresh=refresh)

    @app.get("/inquiries/{inquiry_id}", response_class=HTMLResponse)
    def detail(request: Request, inquiry_id: str, msg: str | None = None):
        inq = get_or_404(inquiry_id)
        run, trace = trace_for(inq)
        return page(request, "detail.html", inq=inq, run=run, trace=trace, transitions=rt.store.transitions(inq.id),
                    active=inq.state in ACTIVE, models=MODELS, msg=msg)

    @app.get("/inquiries/{inquiry_id}/trace", response_class=HTMLResponse)
    def trace_fragment(request: Request, inquiry_id: str):
        inq = get_or_404(inquiry_id)
        run, trace = trace_for(inq)
        return templates.TemplateResponse(request, "_trace.html", {"inq": inq, "run": run, "trace": trace})

    @app.get("/api/inquiries/{inquiry_id}")
    def inquiry_json(inquiry_id: str):
        inq = get_or_404(inquiry_id)
        run, trace = trace_for(inq)
        return JSONResponse({"inquiry": inq.model_dump(mode="json"), "active": inq.state in ACTIVE,
                             "run": {k: v for k, v in (run or {}).items() if k != "trace"} or None,
                             "steps": len(trace)})

    @app.post("/inquiries/{inquiry_id}/approve")
    def approve(inquiry_id: str, subject: str = Form(...), body: str = Form(...), note: str = Form("")):
        inq = get_or_404(inquiry_id)
        try:
            inq = rt.store.review(inq.id, State.APPROVED, "local", note or None, final_subject=subject.strip(),
                                  final_body=body.replace("\r\n", "\n").strip())
        except InvalidTransition as e:
            return RedirectResponse(f"/inquiries/{inquiry_id}?msg={e}", status_code=303)
        msg = "Approved. Nothing was sent: copy the email into your mail client."
        if inq.contact_id:
            try:
                rt.crm.add_note(inq.contact_id, f"Reviewer approved the AI draft (changed {inq.edit_ratio:.0%}).\n\n"
                                f"Subject: {inq.final_subject}\n\n{inq.final_body}", f"{inq.id}:approved")
            except (AdapterError, KeyError) as e:
                msg += f" (CRM note failed: {e})"
        return RedirectResponse(f"/inquiries/{inquiry_id}?msg={msg}", status_code=303)

    @app.post("/inquiries/{inquiry_id}/reject")
    def reject(inquiry_id: str, note: str = Form("")):
        inq = get_or_404(inquiry_id)
        try:
            rt.store.review(inq.id, State.REJECTED, "local", note or "rejected")
        except InvalidTransition as e:
            return RedirectResponse(f"/inquiries/{inquiry_id}?msg={e}", status_code=303)
        return RedirectResponse(f"/inquiries/{inquiry_id}?msg=Rejected.", status_code=303)

    @app.post("/inquiries/{inquiry_id}/rerun")
    def rerun(inquiry_id: str, model: str = Form(...)):
        """Run the same inquiry again (new id) with another model; compare the two side by side."""
        inq = get_or_404(inquiry_id)
        if model not in MODELS:
            raise HTTPException(400, "unknown model")
        new, _ = rt.store.add(NewInquiry(contact_email=inq.contact_email, contact_name=inq.contact_name,
                                         company=inq.company, subject=inq.subject, body=inq.body, source=Source.CLI))
        worker.model_overrides[new.id] = model
        worker.wake()
        return RedirectResponse(f"/compare?a={inq.id}&b={new.id}", status_code=303)

    @app.get("/compare", response_class=HTMLResponse)
    def compare(request: Request, a: str, b: str):
        pair = []
        for iid in (a, b):
            inq = get_or_404(iid)
            run, trace = trace_for(inq)
            pair.append({"inq": inq, "run": run, "trace": trace})
        return page(request, "compare.html", pair=pair, active=any(p["inq"].state in ACTIVE for p in pair))

    # ---- contact form ---------------------------------------------------

    @app.get("/contact", response_class=HTMLResponse)
    def contact(request: Request):
        return page(request, "contact.html", error=None, form={})

    @app.post("/contact", response_class=HTMLResponse)
    def contact_post(request: Request, name: str = Form(""), email: str = Form(""), company: str = Form(""),
                     subject: str = Form(""), message: str = Form(""), website: str = Form("")):
        form = {"name": name, "email": email, "company": company, "subject": subject, "message": message}
        if website:  # honeypot field, invisible to people
            return page(request, "thanks.html", inq=None)
        if "@" not in email or len(email) > 200 or not message.strip() or len(message) > 5000:
            return page(request, "contact.html", error="Please give a valid email and a message (max 5000 characters).",
                        form=form)
        inq, _ = rt.store.add(NewInquiry(contact_email=email.strip(), contact_name=name.strip() or None,
                                         company=company.strip() or None, subject=subject.strip() or None,
                                         body=message.strip(), source=Source.FORM))
        worker.wake()
        return page(request, "thanks.html", inq=inq)

    # ---- playground ------------------------------------------------------

    @app.get("/playground", response_class=HTMLResponse)
    def playground(request: Request, msg: str | None = None):
        recent = sorted(rt.store.list_inquiries(), key=lambda i: i.received_at, reverse=True)[:8]
        return page(request, "playground.html", samples=samples, models=MODELS, fault_ops=FAULT_OPS,
                    fault_modes=FAULT_MODES, recent=recent, msg=msg, fake_crm=isinstance(rt.crm, FakeCRM))

    @app.post("/playground/run")
    def playground_run(sample: str = Form(""), text: str = Form(""), model: str = Form("")):
        if text.strip():
            new = NewInquiry(contact_email="playground@example.com", contact_name="Playground", body=text.strip())
        elif sample in samples:
            new = NewInquiry(**samples[sample])
        else:
            return RedirectResponse("/playground?msg=Pick a sample or type an inquiry.", status_code=303)
        new.source = Source.CLI
        inq, _ = rt.store.add(new)
        if model in MODELS:
            worker.model_overrides[inq.id] = model
        worker.wake()
        return RedirectResponse(f"/inquiries/{inq.id}", status_code=303)

    @app.post("/playground/faults")
    async def playground_faults(request: Request):
        form = await request.form()
        rt.faults.clear()
        for op in FAULT_OPS:
            mode = form.get(op, "none")
            if mode in FAULT_MODES and mode != "none":
                rt.faults.set(op, mode)
        return RedirectResponse("/playground?msg=Chaos switches updated.", status_code=303)

    @app.post("/playground/model")
    def playground_model(model: str = Form(...)):
        if model in MODELS:
            worker.model = model
        return RedirectResponse(f"/playground?msg=Default model is now {worker.model}.", status_code=303)

    @app.post("/playground/reset")
    def playground_reset(confirm: str = Form("")):
        if confirm != "yes":
            return RedirectResponse("/playground?msg=Reset cancelled.", status_code=303)
        if worker.current:
            return RedirectResponse("/playground?msg=The agent is busy; try again in a few seconds.", status_code=303)
        rt.store.reset()
        rt.faults.clear()
        if isinstance(rt.crm, FakeCRM):
            rt.crm.reset()
            return RedirectResponse("/playground?msg=Local inquiries and the fake CRM were reset.", status_code=303)
        return RedirectResponse("/playground?msg=Local inquiries were reset. HubSpot was not touched.", status_code=303)

    # ---- metrics ---------------------------------------------------------

    @app.get("/metrics", response_class=HTMLResponse)
    def metrics(request: Request):
        board_path = settings.data_dir.parent / "evals" / "scoreboard.jsonl"
        board = [json.loads(line) for line in board_path.read_text(encoding="utf-8").splitlines() if line.strip()] \
            if board_path.is_file() else []
        return page(request, "metrics.html", stats=rt.store.stats(), board=board)

    @app.get("/api/worker")
    def worker_status():
        return worker.status()

    return app
