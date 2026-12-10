"""Fault injection for fake adapters (SPEC §12): break things on purpose."""

from __future__ import annotations

import time
from enum import StrEnum


class FaultMode(StrEnum):
    NONE = "none"
    TIMEOUT = "timeout"
    ERROR = "error"  # e.g. HTTP 500
    RATE_LIMIT = "rate_limit"
    EMPTY = "empty"  # succeed, but return nothing
    SLOW = "slow"  # succeed after a delay


class AdapterError(Exception):
    """An external system failed. Tools turn this into a structured error for the model."""

    def __init__(self, system: str, kind: str, message: str) -> None:
        super().__init__(f"{system}: {kind}: {message}")
        self.system = system
        self.kind = kind


class Faults:
    """Per-operation fault switches, e.g. Faults({"crm.get_history": "error"})."""

    def __init__(self, modes: dict[str, FaultMode | str] | None = None, slow_seconds: float = 1.5) -> None:
        self.modes = {k: FaultMode(v) for k, v in (modes or {}).items()}
        self.slow_seconds = slow_seconds

    def set(self, op: str, mode: FaultMode | str) -> None:
        self.modes[op] = FaultMode(mode)

    def clear(self) -> None:
        self.modes.clear()

    def check(self, op: str) -> bool:
        """Raise for failing modes. Returns True if the op should return an empty result."""
        system = op.split(".", 1)[0]
        mode = self.modes.get(op, FaultMode.NONE)
        if mode is FaultMode.TIMEOUT:
            raise AdapterError(system, "timeout", f"{op} timed out")
        if mode is FaultMode.ERROR:
            raise AdapterError(system, "server_error", f"{op} returned HTTP 500")
        if mode is FaultMode.RATE_LIMIT:
            raise AdapterError(system, "rate_limited", f"{op} was rate limited (HTTP 429)")
        if mode is FaultMode.SLOW:
            time.sleep(self.slow_seconds)
        return mode is FaultMode.EMPTY
