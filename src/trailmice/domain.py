"""Core domain types: inquiry states, outcomes and the inquiry record."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class State(StrEnum):
    RECEIVED = "RECEIVED"
    PROCESSING = "PROCESSING"
    PENDING_REVIEW = "PENDING_REVIEW"
    ESCALATED = "ESCALATED"
    CLOSED_SPAM = "CLOSED_SPAM"
    FAILED = "FAILED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    HANDED_OFF = "HANDED_OFF"


class Outcome(StrEnum):
    PROPOSAL = "PROPOSAL"
    CLARIFY = "CLARIFY"
    DECLINE = "DECLINE"
    ESCALATE = "ESCALATE"
    SPAM = "SPAM"


class DraftType(StrEnum):
    PROPOSAL = "proposal"
    CLARIFY = "clarify"
    DECLINE = "decline"


class Priority(StrEnum):
    URGENT = "URGENT"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class Source(StrEnum):
    FORM = "form"
    HUBSPOT_POLL = "hubspot_poll"
    EVAL = "eval"
    CLI = "cli"


class NewInquiry(BaseModel):
    """What arrives from intake, before it is stored."""

    contact_email: str
    contact_name: str | None = None
    company: str | None = None
    subject: str | None = None
    body: str
    source: Source = Source.CLI
    external_ref: str | None = None


class Inquiry(BaseModel):
    id: str
    source: Source
    external_ref: str | None = None
    contact_email: str
    contact_name: str | None = None
    company: str | None = None
    contact_id: str | None = None
    subject: str | None = None
    body: str
    received_at: datetime
    state: State
    outcome: Outcome | None = None
    priority: Priority | None = None
    service_codes: list[str] = Field(default_factory=list)
    draft_subject: str | None = None
    draft_body: str | None = None
    reviewer_summary: str | None = None
    sources: list[str] = Field(default_factory=list)
    run_id: str | None = None
    attempts: int = 0
    locked_until: datetime | None = None
    last_error: str | None = None
    final_subject: str | None = None
    final_body: str | None = None
    edit_ratio: float | None = None
    review_note: str | None = None
