"""Background worker for the web app: claims queued inquiries and runs the agent, one at a time."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from trailmice.adapters.llm.base import LLMClient
from trailmice.agent.runner import RunResult
from trailmice.runtime import Runtime

log = logging.getLogger("trailmice.worker")

LLMFactory = Callable[[str], LLMClient]


class Worker:
    """Runs in a daemon thread. `wake()` makes it look at the queue immediately (e.g. after a form post)."""

    def __init__(self, rt: Runtime, llm_factory: LLMFactory, idle_seconds: float = 2.0,
                 hubspot_poll_seconds: float = 60.0) -> None:
        self.rt = rt
        self.llm_factory = llm_factory
        self.model = rt.settings.model
        self.idle_seconds = idle_seconds
        self.hubspot_poll_seconds = hubspot_poll_seconds
        self.model_overrides: dict[str, str] = {}  # inquiry id -> model, for playground replays
        self.current: str | None = None
        self.last_error: str | None = None
        self.last_poll: str | None = None
        self._next_poll = 0.0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="trailmice-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def status(self) -> dict[str, Any]:
        return {"running": bool(self._thread and self._thread.is_alive()), "model": self.model,
                "current": self.current, "last_error": self.last_error, "last_poll": self.last_poll}

    # ---- work ------------------------------------------------------------

    def run_once(self) -> RunResult | None:
        """Process at most one inquiry. Returns None when the queue is empty."""
        self._maybe_poll_hubspot()
        llm = self.llm_factory(self.model)  # fails fast (e.g. no API key) before anything is claimed
        s = self.rt.settings
        inq = self.rt.store.claim_next(s.lease_seconds, s.max_attempts)
        if inq is None:
            return None
        model = self.model_overrides.pop(inq.id, self.model)
        if model != llm.model:
            llm = self.llm_factory(model)
        self.current = inq.id
        try:
            return self.rt.runner(llm).process(inq)
        finally:
            self.current = None

    def _maybe_poll_hubspot(self) -> None:
        if self.rt.settings.crm != "hubspot" or time.monotonic() < self._next_poll:
            return
        from trailmice.poller import Cursor, poll_once

        self._next_poll = time.monotonic() + self.hubspot_poll_seconds
        try:
            res = poll_once(self.rt.crm, self.rt.store, Cursor(self.rt.settings.var_dir / "hubspot_poll_cursor.json"))
            self.last_poll = f"{time.strftime('%H:%M:%S')}: {res.queued} queued"
        except Exception as e:  # noqa: BLE001 - keep the worker alive, show the problem in the UI
            self.last_poll = f"{time.strftime('%H:%M:%S')}: failed ({e})"

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                result = self.run_once()
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                log.exception("worker step failed")
                self.last_error = str(e)
                result = None
            if result is None:
                self._wake.wait(self.idle_seconds if self.last_error is None else 10)
                self._wake.clear()
