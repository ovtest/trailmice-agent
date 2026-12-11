"""CRM adapter interface and an in-memory fake (HubSpot arrives in M5)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Protocol

import yaml

from trailmice.adapters.faults import Faults


class CRM(Protocol):
    def find_or_create_contact(self, email: str, name: str | None, company: str | None) -> str: ...

    def get_history(self, email: str, exclude_ids: tuple[str, ...] = ()) -> dict[str, Any] | None: ...

    def record_inquiry(self, contact_id: str, inquiry_id: str, subject: str | None, body: str, received_at: str) -> str:
        """Log the inquiry on the contact's timeline; returns its id (idempotent per inquiry)."""
        ...

    def save_draft(self, contact_id: str, draft: dict[str, Any], idempotency_key: str) -> str: ...

    def create_task(
        self, contact_id: str, title: str, body: str, priority: str, idempotency_key: str
    ) -> str: ...

    def add_note(self, contact_id: str, body: str, idempotency_key: str) -> str: ...


class FakeCRM:
    """HubSpot stand-in. Seeded from YAML; optionally persisted to a JSON file between CLI runs.

    Write operations are idempotent on `idempotency_key`: repeating one returns the first result.
    """

    def __init__(
        self,
        seed_path: Path | None = None,
        state_path: Path | None = None,
        faults: Faults | None = None,
    ) -> None:
        self.faults = faults or Faults()
        self._state_path = state_path
        self._seed_path = seed_path
        if state_path and state_path.is_file():
            self._db = json.loads(state_path.read_text(encoding="utf-8"))
        else:
            self.reset()

    def reset(self) -> None:
        """Back to the seed contacts (playground reset)."""
        seed = yaml.safe_load(self._seed_path.read_text(encoding="utf-8")) if self._seed_path else {}
        self._db = {"contacts": seed.get("contacts", []), "writes": {}, "next_id": 1000}
        self._save()

    # ---- reads -----------------------------------------------------------

    def get_history(self, email: str, exclude_ids: tuple[str, ...] = ()) -> dict[str, Any] | None:
        empty = self.faults.check("crm.get_history")
        contact = self._by_email(email)
        if empty or contact is None:
            return None
        c = copy.deepcopy(contact)
        closed = ("closed_won", "closed_lost")
        deals = c.get("deals", [])
        return {
            "contact": {k: c.get(k) for k in ("id", "email", "firstname", "lastname", "company", "jobtitle")},
            "previous_inquiries": [i for i in c.get("inquiries", []) if i.get("id") not in exclude_ids],
            "open_deals": [d for d in deals if d.get("stage") not in closed],
            "closed_deals": [d for d in deals if d.get("stage") in closed],
            "recent_notes": c.get("notes", [])[-5:],
        }

    # ---- writes ----------------------------------------------------------

    def find_or_create_contact(self, email: str, name: str | None, company: str | None) -> str:
        self.faults.check("crm.find_or_create_contact")
        contact = self._by_email(email)
        if contact:
            return contact["id"]
        first, _, last = (name or "").partition(" ")
        contact = {
            "id": self._new_id("c"), "email": email.lower(), "firstname": first or None,
            "lastname": last or None, "company": company, "jobtitle": None,
            "inquiries": [], "deals": [], "notes": [],
        }
        self._db["contacts"].append(contact)
        self._save()
        return contact["id"]

    def record_inquiry(self, contact_id: str, inquiry_id: str, subject: str | None, body: str, received_at: str) -> str:
        def do() -> str:
            ref = self._new_id("n")
            self._contact(contact_id).setdefault("inquiries", []).append(
                {"id": ref, "date": received_at[:10], "summary": (subject or body)[:200]}
            )
            return ref

        return self._idempotent("crm.record_inquiry", inquiry_id, do)

    def save_draft(self, contact_id: str, draft: dict[str, Any], idempotency_key: str) -> str:
        def do() -> str:
            self._contact(contact_id)["draft"] = draft
            return self._append_note(contact_id, f"AI draft ({draft.get('type')}): {draft.get('subject')}")

        return self._idempotent("crm.save_draft", idempotency_key, do)

    def create_task(self, contact_id: str, title: str, body: str, priority: str, idempotency_key: str) -> str:
        def do() -> str:
            task_id = self._new_id("t")
            self._contact(contact_id).setdefault("tasks", []).append(
                {"id": task_id, "title": title, "body": body, "priority": priority}
            )
            return task_id

        return self._idempotent("crm.create_task", idempotency_key, do)

    def add_note(self, contact_id: str, body: str, idempotency_key: str) -> str:
        return self._idempotent("crm.add_note", idempotency_key, lambda: self._append_note(contact_id, body))

    # ---- inspection (tests, playground) ----------------------------------

    def contact_by_email(self, email: str) -> dict[str, Any] | None:
        c = self._by_email(email)
        return copy.deepcopy(c) if c else None

    def write_count(self) -> int:
        return len(self._db["writes"])

    # ---- internals -------------------------------------------------------

    def _idempotent(self, op: str, key: str, do: Any) -> str:
        full_key = f"{op}:{key}"
        if full_key in self._db["writes"]:
            return self._db["writes"][full_key]
        self.faults.check(op)
        result = do()
        self._db["writes"][full_key] = result
        self._save()
        return result

    def _append_note(self, contact_id: str, body: str) -> str:
        note_id = self._new_id("n")
        self._contact(contact_id).setdefault("notes", []).append({"id": note_id, "body": body})
        return note_id

    def _by_email(self, email: str) -> dict[str, Any] | None:
        email = email.lower()
        return next((c for c in self._db["contacts"] if c["email"].lower() == email), None)

    def _contact(self, contact_id: str) -> dict[str, Any]:
        c = next((c for c in self._db["contacts"] if c["id"] == contact_id), None)
        if c is None:
            raise KeyError(f"no contact {contact_id}")
        return c

    def _new_id(self, prefix: str) -> str:
        self._db["next_id"] += 1
        return f"{prefix}{self._db['next_id']}"

    def _save(self) -> None:
        if self._state_path:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(json.dumps(self._db, indent=2), encoding="utf-8")
