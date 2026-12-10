from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from trailmice.adapters.faults import Faults
from trailmice.config import PROJECT_ROOT, Settings
from trailmice.domain import NewInquiry
from trailmice.runtime import Runtime
from trailmice.store.sqlite_store import InquiryStore


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(var_dir=tmp_path, db_path=tmp_path / "test.db")


@pytest.fixture
def rt(settings: Settings, clock: FakeClock) -> Runtime:
    runtime = Runtime.build(settings, faults=Faults(), persist_crm=False)
    runtime.store = InquiryStore(settings.db_path, clock=clock)
    return runtime


@pytest.fixture
def samples() -> dict[str, dict]:
    return yaml.safe_load((PROJECT_ROOT / "data" / "samples" / "inquiries.yaml").read_text(encoding="utf-8"))["samples"]


@pytest.fixture
def ingest(rt: Runtime, samples: dict[str, dict]):
    def _ingest(name: str):
        inq, _ = rt.ingest(NewInquiry(**samples[name]))
        return inq

    return _ingest


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    """Tests must never read the developer's real .env (keys, local DB paths)."""
    from trailmice import config

    monkeypatch.setattr(config, "_load_dotenv", lambda path: None)
    for var in ("TRAILMICE_DB_PATH", "TRAILMICE_VAR_DIR", "TRAILMICE_MODEL", "TRAILMICE_PROMPT", "TRAILMICE_CRM",
                "HUBSPOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
