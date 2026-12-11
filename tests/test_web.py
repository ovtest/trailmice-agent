"""M6 web app: contact form -> agent -> review, playground, safety checks. Offline (scripted model)."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.config import PROJECT_ROOT
from trailmice.domain import State
from trailmice.store.sqlite_store import InquiryStore
from trailmice.web.app import create_app

SCRIPT = PROJECT_ROOT / "scripts" / "greenfield_proposal.yaml"


@pytest.fixture
def app(rt):
    return create_app(rt, llm_factory=lambda model: ScriptedLLM.from_file(SCRIPT), start_worker=False)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def greenfield_form(samples):
    s = samples["greenfield"]
    return {"name": s["contact_name"], "email": s["contact_email"], "company": s["company"],
            "subject": s["subject"], "message": s["body"]}


def submit_and_process(client, app, samples):
    r = client.post("/contact", data=greenfield_form(samples))
    assert r.status_code == 200 and "Thanks" in r.text
    assert app.state.worker.run_once() is not None
    (inq,) = app.state.rt.store.list_inquiries()
    return inq


def test_contact_form_to_review_to_approval(client, app, samples):
    inq = submit_and_process(client, app, samples)
    assert inq.state is State.PENDING_REVIEW

    inbox = client.get("/review")
    assert "Michael Brown" in inbox.text and "PROPOSAL" in inbox.text
    page = client.get(f"/inquiries/{inq.id}")
    assert "Draft email" in page.text and "search_services" in page.text and "files to the cloud" in page.text

    edited = inq.draft_body + "\n\nP.S. Happy to come on site."
    r = client.post(f"/inquiries/{inq.id}/approve", data={"subject": inq.draft_subject, "body": edited, "note": "added PS"})
    assert r.status_code == 200 and "Nothing was sent" in r.text
    done = app.state.rt.store.get(inq.id)
    assert done.state is State.APPROVED and done.final_body.endswith("on site.") and 0 < done.edit_ratio < 0.2
    contact = app.state.rt.crm.contact_by_email(inq.contact_email)
    assert any("Reviewer approved the AI draft" in n["body"] for n in contact["notes"])

    again = client.post(f"/inquiries/{inq.id}/approve", data={"subject": "x", "body": "y"})
    assert "cannot move inquiry" in again.text  # approving twice is refused by the state machine


def test_reject(client, app, samples):
    inq = submit_and_process(client, app, samples)
    client.post(f"/inquiries/{inq.id}/reject", data={"note": "wrong service"})
    done = app.state.rt.store.get(inq.id)
    assert done.state is State.REJECTED and done.review_note == "wrong service"


def test_inquiry_text_is_escaped(client, app):
    client.post("/contact", data={"email": "x@example.com", "message": "<script>alert('pwned')</script>"})
    (inq,) = app.state.rt.store.list_inquiries()
    page = client.get(f"/inquiries/{inq.id}").text
    assert "<script>alert" not in page and "&lt;script&gt;alert" in page


def test_cross_site_post_is_blocked(client, app, samples):
    r = client.post("/contact", data=greenfield_form(samples), headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 403 and app.state.rt.store.list_inquiries() == []
    ok = client.post("/contact", data=greenfield_form(samples), headers={"Origin": "http://testserver"})
    assert ok.status_code == 200


def test_honeypot_and_validation(client, app):
    client.post("/contact", data={"email": "bot@example.com", "message": "buy", "website": "http://spam"})
    bad = client.post("/contact", data={"email": "not-an-email", "message": "hi"})
    assert "valid email" in bad.text and app.state.rt.store.list_inquiries() == []


def test_playground_faults_rerun_compare_and_reset(client, app, samples):
    r = client.post("/playground/faults", data={"calendar.free_slots": "error", "kb.search_services": "none"})
    assert "Chaos switches updated" in r.text and app.state.rt.faults.modes == {"calendar.free_slots": "error"}
    client.post("/playground/faults", data={})
    assert app.state.rt.faults.modes == {}

    r = client.post("/playground/run", data={"sample": "greenfield", "model": "gpt-4.1"})
    (inq,) = app.state.rt.store.list_inquiries()
    assert app.state.worker.model_overrides == {inq.id: "gpt-4.1"}
    assert "data-live-trace" in r.text  # queued: the page polls for live steps
    app.state.worker.run_once()

    r = client.post(f"/inquiries/{inq.id}/rerun", data={"model": "gpt-4.1-mini"})
    assert r.status_code == 200 and "Same inquiry, two runs" in r.text
    assert len(app.state.rt.store.list_inquiries()) == 2
    app.state.worker.run_once()
    assert client.get(f"/api/inquiries/{inq.id}").json()["active"] is False

    assert client.get("/metrics").status_code == 200
    assert "Reset cancelled" in client.post("/playground/reset", data={}).text
    assert "fake CRM were reset" in client.post("/playground/reset", data={"confirm": "yes"}).text
    assert app.state.rt.store.list_inquiries() == []


def test_worker_without_api_key_claims_nothing(rt):
    def no_key(model):
        raise RuntimeError("OPENAI_API_KEY is not set")

    app = create_app(rt, llm_factory=no_key, start_worker=False)
    with TestClient(app) as c:
        c.post("/contact", data={"email": "a@example.com", "message": "help"})
        with pytest.raises(RuntimeError):
            app.state.worker.run_once()
        (inq,) = rt.store.list_inquiries()
        assert inq.state is State.RECEIVED and inq.attempts == 0


def test_old_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE inquiries (id TEXT PRIMARY KEY, source TEXT NOT NULL, external_ref TEXT UNIQUE, "
                "contact_email TEXT NOT NULL, contact_name TEXT, company TEXT, contact_id TEXT, subject TEXT, "
                "body TEXT NOT NULL, received_at TEXT NOT NULL, state TEXT NOT NULL, outcome TEXT, priority TEXT, "
                "service_codes TEXT NOT NULL DEFAULT '[]', draft_subject TEXT, draft_body TEXT, reviewer_summary TEXT, "
                "sources TEXT NOT NULL DEFAULT '[]', run_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, "
                "locked_until TEXT, last_error TEXT)")
    con.commit()
    con.close()
    store = InquiryStore(path)
    cols = {r["name"] for r in store._conn.execute("PRAGMA table_info(inquiries)").fetchall()}
    assert {"final_body", "edit_ratio", "review_note"} <= cols
