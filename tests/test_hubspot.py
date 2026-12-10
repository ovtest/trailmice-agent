"""HubSpot adapter against an in-memory mock of the HubSpot API (httpx.MockTransport). No network."""

import json
import re
from itertools import count

import httpx
import pytest

from trailmice.adapters.faults import AdapterError
from trailmice.adapters.hubspot import HubSpotCRM
from trailmice.adapters.llm.scripted import ScriptedLLM
from trailmice.config import PROJECT_ROOT
from trailmice.domain import NewInquiry, State


class MockHubSpot:
    """Just enough of the CRM API for the adapter: objects, search (EQ), batch read, v4 associations, pipelines."""

    def __init__(self):
        self.objects = {t: {} for t in ("contacts", "notes", "tasks", "deals")}
        self.assoc = []  # (from_type, from_id, to_type, to_id)
        self.properties = {"email"}
        self.ids = count(5001)
        self.calls = []
        self.fail_next = []  # status codes to return before succeeding
        self.clock_ms = 1_800_000_000_000

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path))
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), json={"message": "mock failure"})
        if req.headers.get("Authorization") != "Bearer test-token":
            return httpx.Response(401, json={"message": "bad token"})
        path, body = req.url.path, json.loads(req.content) if req.content else None
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/search", path):
            items = list(self.objects[m[1]].values())
            for f in (body.get("filterGroups") or [{"filters": []}])[0]["filters"]:
                if f["operator"] == "GT":
                    items = [o for o in items if int(o["properties"].get(f["propertyName"], 0)) > int(f["value"])]
                else:
                    items = [o for o in items if str(o["properties"].get(f["propertyName"], "")).lower() == f["value"].lower()]
            return httpx.Response(200, json={"results": items[: body.get("limit", 10)]})
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/batch/read", path):
            return httpx.Response(200, json={"results": [self.objects[m[1]][i["id"]] for i in body["inputs"]]})
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)", path):
            oid = str(next(self.ids))
            obj = {"id": oid, "properties": {"hs_createdate": str(self.clock_ms), **body["properties"]}}
            self.clock_ms += 1000
            self.objects[m[1]][oid] = obj
            for a in body.get("associations", []):
                self.assoc.append((m[1], oid, "contacts", str(a["to"]["id"])))
            return httpx.Response(201, json=obj)
        if m := re.fullmatch(r"/crm/v3/objects/(\w+)/(\d+)", path):
            if req.method == "PATCH":
                self.objects[m[1]][m[2]]["properties"].update(body["properties"])
                return httpx.Response(200, json=self.objects[m[1]][m[2]])
            if req.method == "DELETE":
                self.objects[m[1]].pop(m[2])
                return httpx.Response(204)
        if m := re.fullmatch(r"/crm/v4/objects/notes/(\d+)/associations/contacts", path):
            ids = [tid for ft, fid, tt, tid in self.assoc if ft == "notes" and fid == m[1]]
            return httpx.Response(200, json={"results": [{"toObjectId": int(i)} for i in ids]})
        if m := re.fullmatch(r"/crm/v4/objects/contacts/(\d+)/associations/(\w+)", path):
            ids = [fid for ft, fid, tt, tid in self.assoc if tt == "contacts" and tid == m[1] and ft == m[2]
                   and fid in self.objects[m[2]]]
            return httpx.Response(200, json={"results": [{"toObjectId": int(i)} for i in ids]})
        if path == "/crm/v3/pipelines/deals":
            stages = [{"id": "presentationscheduled", "metadata": {"isClosed": "false", "probability": "0.6"}},
                      {"id": "closedwon", "metadata": {"isClosed": "true", "probability": "1.0"}},
                      {"id": "closedlost", "metadata": {"isClosed": "true", "probability": "0.0"}}]
            return httpx.Response(200, json={"results": [{"id": "default", "stages": stages}]})
        if m := re.fullmatch(r"/crm/v3/properties/contacts/(\w+)", path):
            return httpx.Response(200, json={"name": m[1]}) if m[1] in self.properties else httpx.Response(404, json={})
        if path == "/crm/v3/properties/contacts":
            self.properties.add(body["name"])
            return httpx.Response(201, json=body)
        return httpx.Response(404, json={"message": f"mock: no route {req.method} {path}"})


@pytest.fixture
def hub():
    return MockHubSpot()


@pytest.fixture
def crm(hub):
    return HubSpotCRM("test-token", transport=httpx.MockTransport(hub.handler), sleep=lambda s: None)


def test_contact_created_once_and_tagged_demo(crm, hub):
    a = crm.find_or_create_contact("Pat@Example.com", "Pat Lee", "Lee Co")
    b = crm.find_or_create_contact("pat@example.com", None, None)
    assert a == b
    props = hub.objects["contacts"][a]["properties"]
    assert props["tm_demo"] == "true" and props["firstname"] == "Pat" and props["company"] == "Lee Co"


def test_writes_are_idempotent(crm, hub):
    cid = crm.find_or_create_contact("p@example.com", None, None)
    n1 = crm.record_inquiry(cid, "inq-1", "Help", "Our backups fail", "2026-12-10T10:00:00+00:00")
    n2 = crm.record_inquiry(cid, "inq-1", "Help", "Our backups fail", "2026-12-10T10:00:00+00:00")
    t1 = crm.create_task(cid, "Review", "summary", "URGENT", idempotency_key="inq-1")
    t2 = crm.create_task(cid, "Review", "summary", "URGENT", idempotency_key="inq-1")
    assert n1 == n2 and t1 == t2
    assert len(hub.objects["notes"]) == 1 and len(hub.objects["tasks"]) == 1
    assert hub.objects["tasks"][t1]["properties"]["hs_task_priority"] == "HIGH"  # URGENT maps to HIGH


def test_history_splits_inquiries_notes_and_deals(crm, hub):
    contacts = [{"email": "priya@example.com", "firstname": "Priya", "company": "Harbor",
                 "inquiries": [{"date": "2026-09-08", "summary": "Wi-Fi drops"}],
                 "notes": [{"date": "2026-09-12", "body": "Discovery call held."}],
                 "deals": [{"name": "Harbor - Network", "service": "NETWORK_ASSESSMENT", "stage": "proposal_sent", "amount_usd": 4800},
                           {"name": "Harbor - old", "service": "MANAGED_IT", "stage": "closed_lost", "amount_usd": 1000}]}]
    crm.seed(contacts, {"proposal_sent": "presentationscheduled", "closed_lost": "closedlost"})
    cid = crm.find_contact("priya@example.com")["id"]
    current = crm.record_inquiry(cid, "inq-now", None, "Still having Wi-Fi problems", "2026-12-10T10:00:00+00:00")
    h = crm.get_history("priya@example.com", exclude_ids=(current,))
    assert [i["summary"] for i in h["previous_inquiries"]] == ["Customer Inquiry — 2026-09-08\n\nWi-Fi drops"]
    assert h["recent_notes"][0]["body"] == "Discovery call held."
    assert [d["service"] for d in h["open_deals"]] == ["NETWORK_ASSESSMENT"]
    assert [d["name"] for d in h["closed_deals"]] == ["Harbor - old"]


def test_retries_rate_limit_then_succeeds(crm, hub):
    hub.fail_next = [429, 502]
    assert crm.find_contact("nobody@example.com") is None


def test_gives_up_after_retries(crm, hub):
    hub.fail_next = [500] * 10
    with pytest.raises(AdapterError) as e:
        crm.find_contact("nobody@example.com")
    assert e.value.kind == "server_error"


def test_bad_token_is_auth_error(hub):
    bad = HubSpotCRM("wrong", transport=httpx.MockTransport(hub.handler), sleep=lambda s: None)
    with pytest.raises(AdapterError) as e:
        bad.find_contact("x@example.com")
    assert e.value.kind == "auth"


def test_setup_creates_missing_properties_only(crm, hub):
    first = dict(crm.setup_properties())
    second = dict(crm.setup_properties())
    assert set(first.values()) == {"created"} and set(second.values()) == {"exists"}


def test_reset_deletes_only_demo_contacts_and_their_records(crm, hub):
    real = str(next(hub.ids))
    hub.objects["contacts"][real] = {"id": real, "properties": {"email": "real.person@company.com"}}
    cid = crm.find_or_create_contact("demo@example.com", "Demo User", None)
    crm.add_note(cid, "hello", idempotency_key="k1")
    crm.create_task(cid, "t", "b", "LOW", idempotency_key="k1")
    demo = crm.demo_contacts()
    assert [c["properties"]["email"] for c in demo] == ["demo@example.com"]
    counts = crm.delete_demo_contact(demo[0])
    assert counts == {"notes": 1, "tasks": 1, "deals": 0, "contacts": 1}
    assert list(hub.objects["contacts"]) == [real]
    with pytest.raises(ValueError):
        crm.delete_demo_contact(hub.objects["contacts"][real])


def test_full_agent_run_writes_to_hubspot(rt, crm, hub, samples):
    rt.crm = crm
    inq, _ = rt.ingest(NewInquiry(**samples["greenfield"]))
    llm = ScriptedLLM.from_file(PROJECT_ROOT / "scripts" / "greenfield_proposal.yaml")
    res = rt.runner(llm).process(rt.store.claim_specific(inq.id, 300))
    assert res.inquiry.state is State.PENDING_REVIEW
    contact = next(iter(hub.objects["contacts"].values()))["properties"]
    assert contact["tm_outcome"] == "PROPOSAL" and contact["tm_priority"] == "HIGH"
    assert "Greenfield" in contact["tm_draft_subject"]
    bodies = [n["properties"]["hs_note_body"] for n in hub.objects["notes"].values()]
    assert bodies[0].startswith("Customer Inquiry") and "TrailMice AI draft" in bodies[1]
    assert len(hub.objects["tasks"]) == 1
    assert res.inquiry.external_ref == next(iter(hub.objects["notes"]))


def _human_note(hub, contact_id, text):
    """A note typed by a person in HubSpot (not through the adapter)."""
    nid = str(next(hub.ids))
    hub.objects["notes"][nid] = {"id": nid, "properties": {"hs_note_body": text, "hs_createdate": str(hub.clock_ms)}}
    hub.clock_ms += 1000
    hub.assoc.append(("notes", nid, "contacts", contact_id))
    return nid


def test_poller_queues_new_human_inquiry_notes_only(rt, crm, hub, tmp_path):
    from trailmice.poller import Cursor, poll_once

    cursor = Cursor(tmp_path / "cursor.json")
    from trailmice.poller import now_ms

    hub.clock_ms = now_ms() - 3_600_000  # an hour ago
    cid = crm.find_or_create_contact("lena@example.com", "Lena Park", "Park Bakery")
    _human_note(hub, cid, "Customer Inquiry — old one from before the poller started")
    assert poll_once(crm, rt.store, cursor).queued == 0  # first run only sets the cursor
    hub.clock_ms = now_ms() + 1000  # everything after this was created after the first poll

    crm.record_inquiry(cid, "inq-x", None, "written by the app itself", "2026-12-10T10:00:00+00:00")
    _human_note(hub, cid, "Just a call log, not an inquiry")
    nid = _human_note(hub, cid, "Customer Inquiry — 2026-12-11<br>Subject: Backups<br><br>Our backups failed twice.")
    orphan = str(next(hub.ids))
    hub.objects["notes"][orphan] = {"id": orphan, "properties": {"hs_note_body": "Customer Inquiry — no contact", "hs_createdate": str(hub.clock_ms)}}

    res = poll_once(crm, rt.store, cursor)
    assert res.queued == 1 and len(res.skipped) == 1 and res.ignored == 1
    inq = rt.store.list_inquiries()[0]
    assert (inq.external_ref, inq.subject, inq.body, inq.contact_id) == (nid, "Backups", "Our backups failed twice.", cid)
    assert inq.contact_name == "Lena Park" and inq.company == "Park Bakery"
    assert poll_once(crm, rt.store, cursor).queued == 0  # nothing new


def test_polled_inquiry_is_not_logged_twice(rt, crm, hub, tmp_path):
    from trailmice.poller import Cursor, poll_once

    rt.crm = crm
    cursor = Cursor(tmp_path / "cursor.json")
    cursor.set(0)
    cid = crm.find_or_create_contact("lena@example.com", "Lena Park", None)
    _human_note(hub, cid, "Customer Inquiry — 2026-12-11<br><br>Do you bake wedding cakes?")
    assert poll_once(crm, rt.store, cursor).queued == 1
    notes_before = len(hub.objects["notes"])
    spam = ScriptedLLM([{"tool_calls": [{"name": "mark_spam", "arguments": {"reason": "cake order", "reviewer_summary": "Not an IT inquiry."}}]}])
    res = rt.runner(spam).run_next()
    assert res.inquiry.state is State.CLOSED_SPAM
    assert len(hub.objects["notes"]) == notes_before + 1  # only the spam note; the inquiry note already existed


@pytest.mark.parametrize("body, expected", [
    ("Customer Inquiry — 2026-12-11\nSubject: Backups\n\nOur backups failed.", ("Backups", "Our backups failed.")),
    ("Customer Inquiry We operate three warehouses.", (None, "We operate three warehouses.")),
    ("customer inquiry: Need help\nwith Wi-Fi", (None, "Need help\nwith Wi-Fi")),
    ("Customer Inquiry", (None, "")),
])
def test_strip_inquiry_header(body, expected):
    from trailmice.adapters.hubspot import strip_inquiry_header
    assert strip_inquiry_header(body) == expected
