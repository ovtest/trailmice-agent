"""HubSpot poller (SPEC §9): turns new 'Customer Inquiry' notes into queued inquiries."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from trailmice.adapters.hubspot import HubSpotCRM, strip_inquiry_header
from trailmice.domain import NewInquiry, Source
from trailmice.store.sqlite_store import InquiryStore


@dataclass
class PollResult:
    queued: int
    skipped: list[str]
    ignored: int = 0


class Cursor:
    """Remembers the creation time of the newest note already seen."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def get(self) -> int | None:
        if not self.path.is_file():
            return None
        return int(json.loads(self.path.read_text(encoding="utf-8"))["since_ms"])

    def set(self, since_ms: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"since_ms": since_ms}), encoding="utf-8")


def now_ms() -> int:
    return int(time.time() * 1000)


def poll_once(crm: HubSpotCRM, store: InquiryStore, cursor: Cursor) -> PollResult:
    """Queue inquiry notes created since the cursor. First run starts from 'now' (old notes are ignored)."""
    since = cursor.get()
    if since is None:
        cursor.set(now_ms())
        return PollResult(0, ["first run: watching for notes created from now on"])
    queued, skipped = 0, []
    newest = since
    items, ignored = crm.new_inquiry_notes(since)
    for item in items:
        newest = max(newest, item["created_ms"])
        contact = item["contact"]
        email = (contact or {}).get("properties", {}).get("email")
        if not email:
            skipped.append(f"note {item['note_id']}: not linked to a contact with an email")
            continue
        p = contact["properties"]
        subject, text = strip_inquiry_header(item["body"])
        if not text:
            skipped.append(f"note {item['note_id']}: empty inquiry")
            continue
        name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x) or None
        _, created = store.add(
            NewInquiry(contact_email=email, contact_name=name, company=p.get("company"), subject=subject,
                       body=text, source=Source.HUBSPOT_POLL, external_ref=item["note_id"]),
            contact_id=str(contact["id"]),
        )
        queued += int(created)
    cursor.set(newest)
    return PollResult(queued, skipped, ignored)
