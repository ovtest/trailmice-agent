"""HubSpot CRM adapter (SPEC §8.5), plus setup / seed / demo-only reset helpers.

Uses the CRM v3 object APIs and v4 association reads with a Service Key (Bearer token).
Every contact this app creates is tagged tm_demo=true; reset only ever deletes tagged contacts.
Writes are idempotent through a local key -> HubSpot id table.
"""

from __future__ import annotations

import html
import re
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from trailmice.adapters.faults import AdapterError, Faults

BASE_URL = "https://api.hubapi.com"

# Default HUBSPOT_DEFINED association type ids (HubSpot associations guide).
NOTE_TO_CONTACT = 202
TASK_TO_CONTACT = 204
DEAL_TO_CONTACT = 3

INQUIRY_PREFIX = "Customer Inquiry"
_SERVICE_RE = re.compile(r"Service:\s*([A-Z0-9_]+)")

CONTACT_PROPERTIES: list[dict[str, str]] = [
    {"name": "tm_demo", "label": "TrailMice demo record", "type": "bool", "fieldType": "booleancheckbox",
     "description": "Created by the TrailMice demo app. Demo reset deletes only these contacts."},
    {"name": "tm_inquiry_id", "label": "TrailMice inquiry ID", "type": "string", "fieldType": "text",
     "description": "Latest inquiry handled by the TrailMice agent."},
    {"name": "tm_outcome", "label": "TrailMice outcome", "type": "string", "fieldType": "text",
     "description": "PROPOSAL, CLARIFY, DECLINE, ESCALATE or SPAM."},
    {"name": "tm_priority", "label": "TrailMice priority", "type": "string", "fieldType": "text",
     "description": "URGENT, HIGH, MEDIUM or LOW."},
    {"name": "tm_draft_subject", "label": "TrailMice draft subject", "type": "string", "fieldType": "text",
     "description": "Subject of the latest AI draft awaiting review."},
    {"name": "tm_draft_body", "label": "TrailMice draft body", "type": "string", "fieldType": "textarea",
     "description": "Body of the latest AI draft awaiting review."},
]
_CONTACT_READ = ["email", "firstname", "lastname", "company", "jobtitle", "tm_demo"]


def _ms(dt: datetime | None = None) -> str:
    return str(int((dt or datetime.now(UTC)).timestamp() * 1000))


def _html(text: str) -> str:
    """Notes render HTML; keep line breaks readable."""
    return html.escape(text).replace("\n", "<br>")


def _plain(text: str | None) -> str:
    text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", text or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


class _KeyStore:
    """Local idempotency table: (operation, key) -> HubSpot id."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._conn.execute("CREATE TABLE IF NOT EXISTS writes (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    def get(self, k: str) -> str | None:
        row = self._conn.execute("SELECT v FROM writes WHERE k = ?", (k,)).fetchone()
        return row[0] if row else None

    def put(self, k: str, v: str) -> None:
        self._conn.execute("INSERT OR REPLACE INTO writes (k, v) VALUES (?, ?)", (k, v))

    def has_value(self, v: str) -> bool:
        return self._conn.execute("SELECT 1 FROM writes WHERE v = ?", (v,)).fetchone() is not None

    def forget_values(self, values: set[str]) -> None:
        for v in values:
            self._conn.execute("DELETE FROM writes WHERE v = ?", (v,))


class HubSpotCRM:
    def __init__(
        self,
        token: str,
        keys_path: Path | str = ":memory:",
        faults: Faults | None = None,
        base_url: str = BASE_URL,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 3,
        sleep: Any = time.sleep,
    ) -> None:
        self.faults = faults or Faults()
        self._http = httpx.Client(
            base_url=base_url, timeout=20.0, transport=transport,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        self._keys = _KeyStore(keys_path)
        self._max_retries = max_retries
        self._sleep = sleep
        self._closed_stages: set[str] | None = None

    # ---- HTTP ---------------------------------------------------------------

    def request(self, method: str, path: str, json: Any = None, params: dict[str, Any] | None = None) -> Any:
        for attempt in range(self._max_retries + 1):
            try:
                r = self._http.request(method, path, json=json, params=params)
            except httpx.TimeoutException as e:
                if attempt < self._max_retries:
                    self._sleep(2**attempt)
                    continue
                raise AdapterError("crm", "timeout", f"HubSpot {method} {path} timed out") from e
            except httpx.HTTPError as e:
                raise AdapterError("crm", "connection", f"HubSpot {method} {path}: {e}") from e
            if r.status_code == 429 or r.status_code >= 500:
                if attempt < self._max_retries:
                    self._sleep(float(r.headers.get("Retry-After", 2**attempt)))
                    continue
                kind = "rate_limited" if r.status_code == 429 else "server_error"
                raise AdapterError("crm", kind, f"HubSpot {method} {path} -> {r.status_code}")
            if r.status_code in (401, 403):
                raise AdapterError("crm", "auth", f"HubSpot {method} {path} -> {r.status_code}: {_msg(r)} "
                                   "(check HUBSPOT_TOKEN and the Service Key's scopes)")
            if r.status_code == 404:
                raise AdapterError("crm", "not_found", f"HubSpot {method} {path} -> 404")
            if r.status_code >= 400:
                raise AdapterError("crm", f"http_{r.status_code}", f"HubSpot {method} {path} -> {r.status_code}: {_msg(r)}")
            return r.json() if r.content else None
        raise AssertionError("unreachable")

    def _search(self, obj: str, filters: list[dict[str, str]], properties: list[str], limit: int = 100) -> Iterator[dict]:
        after = None
        while True:
            body: dict[str, Any] = {"filterGroups": [{"filters": filters}], "properties": properties, "limit": limit}
            if after:
                body["after"] = after
            data = self.request("POST", f"/crm/v3/objects/{obj}/search", json=body)
            yield from data.get("results", [])
            after = (data.get("paging") or {}).get("next", {}).get("after")
            if not after:
                return

    def _associated_ids(self, obj: str, obj_id: str, to: str) -> list[str]:
        data = self.request("GET", f"/crm/v4/objects/{obj}/{obj_id}/associations/{to}", params={"limit": 500})
        return [str(r["toObjectId"]) for r in data.get("results", [])]

    def _batch_read(self, obj: str, ids: list[str], properties: list[str]) -> list[dict]:
        if not ids:
            return []
        data = self.request("POST", f"/crm/v3/objects/{obj}/batch/read",
                            json={"inputs": [{"id": i} for i in ids], "properties": properties})
        return data.get("results", [])

    def _idempotent(self, op: str, key: str, do: Any) -> str:
        k = f"{op}:{key}"
        if existing := self._keys.get(k):
            return existing
        self.faults.check(op)
        result = do()
        self._keys.put(k, result)
        return result

    # ---- CRM protocol ---------------------------------------------------------

    def find_contact(self, email: str) -> dict[str, Any] | None:
        hits = self._search("contacts", [{"propertyName": "email", "operator": "EQ", "value": email.lower()}],
                            _CONTACT_READ, limit=1)
        return next(hits, None)

    def find_or_create_contact(self, email: str, name: str | None, company: str | None) -> str:
        self.faults.check("crm.find_or_create_contact")
        if existing := self.find_contact(email):
            return str(existing["id"])
        first, _, last = (name or "").partition(" ")
        props = {"email": email.lower(), "tm_demo": "true"}
        if first:
            props["firstname"] = first
        if last:
            props["lastname"] = last
        if company:
            props["company"] = company
        try:
            return str(self.request("POST", "/crm/v3/objects/contacts", json={"properties": props})["id"])
        except AdapterError as e:
            if e.kind == "http_409":  # created concurrently: use it
                found = self.find_contact(email)
                if found:
                    return str(found["id"])
            raise

    def get_history(self, email: str, exclude_ids: tuple[str, ...] = ()) -> dict[str, Any] | None:
        empty = self.faults.check("crm.get_history")
        contact = self.find_contact(email)
        if empty or contact is None:
            return None
        cid = str(contact["id"])
        notes = self._batch_read("notes", self._associated_ids("contacts", cid, "notes"), ["hs_note_body", "hs_timestamp"])
        notes = [n for n in notes if str(n["id"]) not in exclude_ids]
        notes.sort(key=lambda n: n["properties"].get("hs_timestamp") or "")
        deals = self._batch_read("deals", self._associated_ids("contacts", cid, "deals"),
                                 ["dealname", "dealstage", "amount", "description", "closedate"])
        closed = self._closed_stage_ids()
        deal_rows = []
        for d in deals:
            p = d["properties"]
            m = _SERVICE_RE.search(p.get("description") or "")
            deal_rows.append({
                "id": str(d["id"]), "name": p.get("dealname"), "stage": p.get("dealstage"),
                "amount_usd": float(p["amount"]) if p.get("amount") else None,
                "service": m.group(1) if m else None,
            })
        inquiries, other_notes = [], []
        for n in notes:
            body = _plain(n["properties"].get("hs_note_body"))
            row = {"id": str(n["id"]), "date": (n["properties"].get("hs_timestamp") or "")[:10], "body": body[:600]}
            if is_inquiry(body):
                inquiries.append({"id": row["id"], "date": row["date"], "summary": body[:300]})
            else:
                other_notes.append(row)
        p = contact["properties"]
        return {
            "contact": {"id": cid, **{k: p.get(k) for k in ("email", "firstname", "lastname", "company", "jobtitle")}},
            "previous_inquiries": inquiries,
            "open_deals": [d for d in deal_rows if d["stage"] not in closed],
            "closed_deals": [d for d in deal_rows if d["stage"] in closed],
            "recent_notes": other_notes[-5:],
        }

    def record_inquiry(self, contact_id: str, inquiry_id: str, subject: str | None, body: str, received_at: str) -> str:
        text = f"{INQUIRY_PREFIX} — {received_at[:10]}\n" + (f"Subject: {subject}\n\n" if subject else "\n") + body.strip()
        return self._idempotent("crm.record_inquiry", inquiry_id,
                                lambda: self._create_note(contact_id, text, received_at))

    def save_draft(self, contact_id: str, draft: dict[str, Any], idempotency_key: str) -> str:
        def do() -> str:
            self.request("PATCH", f"/crm/v3/objects/contacts/{contact_id}", json={"properties": {
                "tm_inquiry_id": draft.get("inquiry_id") or idempotency_key,
                "tm_outcome": str(draft.get("type", "")).upper(),
                "tm_priority": draft.get("priority") or "",
                "tm_draft_subject": draft.get("subject") or "",
                "tm_draft_body": draft.get("body") or "",
            }})
            text = (f"TrailMice AI draft ({draft.get('type')}, priority {draft.get('priority')}) — pending human review\n\n"
                    f"Subject: {draft.get('subject')}\n\n{draft.get('body')}")
            if draft.get("reviewer_summary"):
                text += f"\n\n— For the reviewer —\n{draft['reviewer_summary']}"
            return self._create_note(contact_id, text)

        return self._idempotent("crm.save_draft", idempotency_key, do)

    def create_task(self, contact_id: str, title: str, body: str, priority: str, idempotency_key: str) -> str:
        def do() -> str:
            due = datetime.now(UTC) + (timedelta(hours=1) if priority == "URGENT" else timedelta(days=1))
            props = {
                "hs_timestamp": _ms(due),
                "hs_task_subject": title[:250],
                "hs_task_body": _html(body),
                "hs_task_status": "NOT_STARTED",
                "hs_task_priority": "HIGH" if priority in ("URGENT", "HIGH") else priority if priority in ("MEDIUM", "LOW") else "MEDIUM",
                "hs_task_type": "TODO",
            }
            data = self.request("POST", "/crm/v3/objects/tasks", json={"properties": props, "associations": [
                {"to": {"id": contact_id}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": TASK_TO_CONTACT}]}
            ]})
            return str(data["id"])

        return self._idempotent("crm.create_task", idempotency_key, do)

    def add_note(self, contact_id: str, body: str, idempotency_key: str) -> str:
        return self._idempotent("crm.add_note", idempotency_key, lambda: self._create_note(contact_id, body))

    def new_inquiry_notes(self, since_ms: int) -> tuple[list[dict[str, Any]], int]:
        """Inquiry notes created after `since_ms` that this app did not write itself, oldest first.

        Returns (items, ignored): items are {"note_id", "created_ms", "body", "contact"}; `ignored` counts
        other new notes (not starting with "Customer Inquiry").
        """
        ignored = 0
        notes = self._search(
            "notes", [{"propertyName": "hs_createdate", "operator": "GT", "value": str(since_ms)}],
            ["hs_note_body", "hs_createdate"],
        )
        out = []
        for n in notes:
            nid = str(n["id"])
            body = _plain(n["properties"].get("hs_note_body"))
            if self._keys.has_value(nid):
                continue
            if not is_inquiry(body):
                ignored += 1
                continue
            contact_ids = self._associated_ids("notes", nid, "contacts")
            contact = None
            if contact_ids:
                rows = self._batch_read("contacts", contact_ids[:1], _CONTACT_READ)
                contact = rows[0] if rows else None
            out.append({"note_id": nid, "created_ms": _created_ms(n["properties"].get("hs_createdate")),
                        "body": body, "contact": contact})
        return sorted(out, key=lambda x: x["created_ms"]), ignored

    # ---- internals --------------------------------------------------------------

    def _create_note(self, contact_id: str, text: str, when_iso: str | None = None) -> str:
        when = datetime.fromisoformat(when_iso) if when_iso else None
        data = self.request("POST", "/crm/v3/objects/notes", json={
            "properties": {"hs_timestamp": _ms(when), "hs_note_body": _html(text)},
            "associations": [{"to": {"id": contact_id},
                              "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_CONTACT}]}],
        })
        return str(data["id"])

    def _closed_stage_ids(self) -> set[str]:
        if self._closed_stages is None:
            try:
                data = self.request("GET", "/crm/v3/pipelines/deals")
                self._closed_stages = {
                    s["id"] for p in data.get("results", []) for s in p.get("stages", [])
                    if str((s.get("metadata") or {}).get("isClosed", "")).lower() == "true"
                }
            except AdapterError:
                self._closed_stages = {"closedwon", "closedlost"}
        return self._closed_stages

    # ---- admin: check, setup, seed, reset ----------------------------------------------

    def check(self) -> list[tuple[str, bool, str]]:
        """Try one read per area the app needs. Returns (area, ok, detail)."""
        checks = [
            ("contacts: read", lambda: self.request("POST", "/crm/v3/objects/contacts/search", json={"limit": 1})),
            ("contact properties: read", lambda: self.request("GET", "/crm/v3/properties/contacts/email")),
            ("deals: read", lambda: self.request("POST", "/crm/v3/objects/deals/search", json={"limit": 1})),
            ("deal pipelines: read", lambda: self.request("GET", "/crm/v3/pipelines/deals")),
            ("notes: read", lambda: self.request("POST", "/crm/v3/objects/notes/search", json={"limit": 1})),
            ("tasks: read", lambda: self.request("POST", "/crm/v3/objects/tasks/search", json={"limit": 1})),
        ]
        out = []
        for name, fn in checks:
            try:
                fn()
                out.append((name, True, "ok"))
            except AdapterError as e:
                out.append((name, False, str(e)))
        return out

    def setup_properties(self) -> list[tuple[str, str]]:
        """Create the tm_* contact properties that don't exist yet."""
        results = []
        for prop in CONTACT_PROPERTIES:
            try:
                self.request("GET", f"/crm/v3/properties/contacts/{prop['name']}")
                results.append((prop["name"], "exists"))
                continue
            except AdapterError as e:
                if e.kind != "not_found":
                    raise
            body = {**prop, "groupName": "contactinformation"}
            if prop["type"] == "bool":
                body["options"] = [{"label": "Yes", "value": "true"}, {"label": "No", "value": "false"}]
            self.request("POST", "/crm/v3/properties/contacts", json=body)
            results.append((prop["name"], "created"))
        return results

    def seed(self, contacts: list[dict[str, Any]], stage_map: dict[str, str]) -> list[tuple[str, str]]:
        """Create fictional contacts with their deals, notes and past inquiries. Skips emails that exist."""
        out = []
        for c in contacts:
            if self.find_contact(c["email"]):
                out.append((c["email"], "skipped (exists)"))
                continue
            props = {k: c[k] for k in ("email", "firstname", "lastname", "company", "jobtitle") if c.get(k)}
            props["tm_demo"] = "true"
            cid = str(self.request("POST", "/crm/v3/objects/contacts", json={"properties": props})["id"])
            for inq in c.get("inquiries", []):
                self._create_note(cid, f"{INQUIRY_PREFIX} — {inq['date']}\n\n{inq['summary']}",
                                  f"{inq['date']}T12:00:00+00:00")
            for n in c.get("notes", []):
                self._create_note(cid, n["body"], f"{n['date']}T12:00:00+00:00" if n.get("date") else None)
            for d in c.get("deals", []):
                self.request("POST", "/crm/v3/objects/deals", json={
                    "properties": {
                        "dealname": d["name"], "pipeline": "default",
                        "dealstage": stage_map.get(d["stage"], d["stage"]),
                        "amount": str(d.get("amount_usd", "")),
                        "description": f"Service: {d['service']}",
                    },
                    "associations": [{"to": {"id": cid}, "types": [
                        {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": DEAL_TO_CONTACT}]}],
                })
            out.append((c["email"], "created"))
        return out

    def demo_contacts(self) -> list[dict[str, Any]]:
        return list(self._search("contacts", [{"propertyName": "tm_demo", "operator": "EQ", "value": "true"}], _CONTACT_READ))

    def delete_demo_contact(self, contact: dict[str, Any]) -> dict[str, int]:
        """Delete one tm_demo contact plus its notes, tasks and deals. Refuses anything not tagged."""
        if str(contact.get("properties", {}).get("tm_demo", "")).lower() != "true":
            raise ValueError(f"refusing to delete contact {contact.get('id')}: not tagged tm_demo")
        cid = str(contact["id"])
        counts = {}
        deleted: set[str] = set()
        for obj in ("notes", "tasks", "deals"):
            ids = self._associated_ids("contacts", cid, obj)
            for i in ids:
                self.request("DELETE", f"/crm/v3/objects/{obj}/{i}")
            deleted.update(ids)
            counts[obj] = len(ids)
        self.request("DELETE", f"/crm/v3/objects/contacts/{cid}")
        self._keys.forget_values(deleted | {cid})
        counts["contacts"] = 1
        return counts


def _created_ms(value: Any) -> int:
    """hs_createdate may come back as epoch ms or an ISO string."""
    if value is None:
        return 0
    s = str(value)
    if s.isdigit():
        return int(s)
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def is_inquiry(body: str) -> bool:
    return body.lstrip().lower().startswith(INQUIRY_PREFIX.lower())


def strip_inquiry_header(body: str) -> tuple[str | None, str]:
    """'Customer Inquiry — date\nSubject: X\n\ntext' -> (subject, text)."""
    lines = body.strip().splitlines()
    if lines and is_inquiry(lines[0]):
        # Drop the marker and an optional "— 2026-12-10" / ":" after it; keep any text on the same line.
        rest = lines[0].lstrip()[len(INQUIRY_PREFIX):]
        rest = re.sub(r"^[\s:—–-]*(\d{4}-\d{2}-\d{2})?[\s:—–-]*", "", rest)
        lines = ([rest] if rest else []) + lines[1:]
    subject = None
    while lines and not lines[0].strip():
        lines = lines[1:]
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip() or None
        lines = lines[1:]
    return subject, "\n".join(lines).strip()


def _msg(r: httpx.Response) -> str:
    try:
        return str(r.json().get("message", ""))[:300]
    except ValueError:
        return r.text[:300]
