"""Calendar adapter: free discovery-call slots. The fake reads a JSON file with a fixed 'now'."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Protocol

from trailmice.adapters.faults import Faults


class Calendar(Protocol):
    def free_slots(self, duration_min: int, within_days: int, limit: int) -> list[str]: ...


class FakeCalendar:
    def __init__(self, path: Path, faults: Faults | None = None, now: datetime | None = None) -> None:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        self.faults = faults or Faults()
        self.now = now or datetime.fromisoformat(cfg["now"])
        self.tz = self.now.tzinfo
        self.day_start = time.fromisoformat(cfg["working_hours"]["start"])
        self.day_end = time.fromisoformat(cfg["working_hours"]["end"])
        self.working_days = set(cfg["working_days"])  # 0 = Monday
        self.min_notice = timedelta(hours=cfg.get("min_notice_hours", 24))
        self.booked = [
            (datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in cfg.get("booked", [])
        ]

    def free_slots(self, duration_min: int = 30, within_days: int = 10, limit: int = 4) -> list[str]:
        """Return up to `limit` free slots, at most one per day so options are spread out."""
        if self.faults.check("calendar.free_slots"):
            return []
        duration = timedelta(minutes=duration_min)
        earliest = self.now + self.min_notice
        slots: list[str] = []
        for day_offset in range(within_days + 1):
            day = (self.now + timedelta(days=day_offset)).date()
            if day.weekday() not in self.working_days:
                continue
            start = datetime.combine(day, self.day_start, self.tz)
            end_of_day = datetime.combine(day, self.day_end, self.tz)
            while start + duration <= end_of_day:
                if start >= earliest and not self._overlaps(start, start + duration):
                    slots.append(start.isoformat())
                    break
                start += timedelta(minutes=30)
            if len(slots) >= limit:
                break
        return slots

    def _overlaps(self, start: datetime, end: datetime) -> bool:
        return any(start < b_end and b_start < end for b_start, b_end in self.booked)
