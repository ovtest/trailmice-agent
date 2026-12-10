"""Wires the pieces together. Every external system here is a fake until M5 (HubSpot)."""

from __future__ import annotations

from dataclasses import dataclass, field

from trailmice.adapters.calendar import FakeCalendar
from trailmice.adapters.crm import FakeCRM
from trailmice.adapters.faults import Faults
from trailmice.adapters.kb import KnowledgeBase
from trailmice.adapters.llm.base import LLMClient
from trailmice.agent.runner import AgentRunner
from trailmice.config import Settings
from trailmice.domain import Inquiry, NewInquiry
from trailmice.store.sqlite_store import InquiryStore


@dataclass
class Runtime:
    settings: Settings
    store: InquiryStore
    crm: FakeCRM
    kb: KnowledgeBase
    calendar: FakeCalendar
    faults: Faults = field(default_factory=Faults)

    @classmethod
    def build(cls, settings: Settings, faults: Faults | None = None, persist_crm: bool = True) -> "Runtime":
        faults = faults or Faults()
        data = settings.data_dir
        return cls(
            settings=settings,
            store=InquiryStore(settings.db_path),
            crm=FakeCRM(
                seed_path=data / "seed" / "contacts.yaml",
                state_path=settings.var_dir / "fake_crm.json" if persist_crm else None,
                faults=faults,
            ),
            kb=KnowledgeBase(data / "kb", faults=faults),
            calendar=FakeCalendar(data / "calendar.json", faults=faults),
            faults=faults,
        )

    def ingest(self, new: NewInquiry) -> tuple[Inquiry, bool]:
        return self.store.add(new)

    def runner(self, llm: LLMClient) -> AgentRunner:
        return AgentRunner(self.settings, self.store, self.crm, self.kb, self.calendar, llm)
