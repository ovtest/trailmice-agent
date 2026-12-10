"""SQLite-backed inquiry store: state machine, leases, transition log and run traces."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from trailmice.domain import Inquiry, NewInquiry, Outcome, Priority, State
from trailmice.store.state_machine import OUTCOME_TO_STATE, check_transition

Clock = Callable[[], datetime]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inquiries (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    external_ref TEXT UNIQUE,
    contact_email TEXT NOT NULL,
    contact_name TEXT,
    company TEXT,
    contact_id TEXT,
    subject TEXT,
    body TEXT NOT NULL,
    received_at TEXT NOT NULL,
    state TEXT NOT NULL,
    outcome TEXT,
    priority TEXT,
    service_codes TEXT NOT NULL DEFAULT '[]',
    draft_subject TEXT,
    draft_body TEXT,
    reviewer_summary TEXT,
    sources TEXT NOT NULL DEFAULT '[]',
    run_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inquiry_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    inquiry_id TEXT NOT NULL,
    model TEXT,
    prompt_version TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    kind TEXT NOT NULL,
    name TEXT,
    input TEXT,
    output TEXT,
    ok INTEGER NOT NULL,
    latency_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER
);
"""

_JSON_FIELDS = {"service_codes", "sources"}
_DT_FIELDS = {"received_at", "locked_until"}


def _utcnow() -> datetime:
    return datetime.now(UTC)


class InquiryStore:
    def __init__(self, db_path: Path | str, clock: Clock = _utcnow) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._clock = clock

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # ---- inquiries -------------------------------------------------------

    def add(self, new: NewInquiry, contact_id: str | None = None) -> tuple[Inquiry, bool]:
        """Store a new inquiry. Returns (inquiry, created). Duplicate external_ref -> existing one."""
        if new.external_ref:
            existing = self._conn.execute(
                "SELECT * FROM inquiries WHERE external_ref = ?", (new.external_ref,)
            ).fetchone()
            if existing:
                return self._row_to_inquiry(existing), False
        inquiry_id = str(uuid.uuid4())
        now = self._clock()
        with self._tx() as c:
            c.execute(
                """INSERT INTO inquiries (id, source, external_ref, contact_email, contact_name,
                   company, contact_id, subject, body, received_at, state)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    inquiry_id, new.source.value, new.external_ref, new.contact_email,
                    new.contact_name, new.company, contact_id, new.subject, new.body,
                    now.isoformat(), State.RECEIVED.value,
                ),
            )
            self._log(c, inquiry_id, None, State.RECEIVED, "system", f"ingested from {new.source}")
        return self.get(inquiry_id), True

    def get(self, inquiry_id: str) -> Inquiry:
        row = self._conn.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
        if row is None:
            raise KeyError(inquiry_id)
        return self._row_to_inquiry(row)

    def find(self, prefix: str) -> Inquiry:
        """Look up by full id or unique id prefix (handy for the CLI)."""
        rows = self._conn.execute(
            "SELECT * FROM inquiries WHERE id LIKE ?", (prefix + "%",)
        ).fetchall()
        if len(rows) != 1:
            raise KeyError(f"{len(rows)} inquiries match {prefix!r}")
        return self._row_to_inquiry(rows[0])

    def list_inquiries(self, state: State | None = None) -> list[Inquiry]:
        if state:
            rows = self._conn.execute(
                "SELECT * FROM inquiries WHERE state = ? ORDER BY received_at", (state.value,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM inquiries ORDER BY received_at").fetchall()
        return [self._row_to_inquiry(r) for r in rows]

    def claim_next(self, lease_seconds: int, max_attempts: int) -> Inquiry | None:
        """Atomically pick the next workable inquiry and move it to PROCESSING with a lease."""
        now = self._clock()
        with self._tx() as c:
            row = c.execute(
                """SELECT * FROM inquiries
                   WHERE (state = 'RECEIVED')
                      OR (state = 'FAILED' AND attempts < ?)
                      OR (state = 'PROCESSING' AND locked_until < ? AND attempts < ?)
                   ORDER BY received_at LIMIT 1""",
                (max_attempts, now.isoformat(), max_attempts),
            ).fetchone()
            if row is None:
                return None
            current = State(row["state"])
            check_transition(current, State.PROCESSING)
            c.execute(
                "UPDATE inquiries SET state = ?, attempts = attempts + 1, locked_until = ? WHERE id = ?",
                (State.PROCESSING.value, (now + timedelta(seconds=lease_seconds)).isoformat(), row["id"]),
            )
            note = "lease expired, retaking" if current is State.PROCESSING else None
            self._log(c, row["id"], current, State.PROCESSING, "worker", note)
        return self.get(row["id"])

    def claim_specific(self, inquiry_id: str, lease_seconds: int) -> Inquiry:
        """Move one particular inquiry to PROCESSING (demo / playground / evals)."""
        now = self._clock()
        with self._tx() as c:
            current = State(c.execute("SELECT state FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()[0])
            check_transition(current, State.PROCESSING)
            c.execute(
                "UPDATE inquiries SET state = ?, attempts = attempts + 1, locked_until = ? WHERE id = ?",
                (State.PROCESSING.value, (now + timedelta(seconds=lease_seconds)).isoformat(), inquiry_id),
            )
            self._log(c, inquiry_id, current, State.PROCESSING, "worker", "claimed directly")
        return self.get(inquiry_id)

    def set_external_ref(self, inquiry_id: str, ref: str) -> None:
        self._conn.execute("UPDATE inquiries SET external_ref = ? WHERE id = ?", (ref, inquiry_id))

    def set_contact(self, inquiry_id: str, contact_id: str) -> None:
        self._conn.execute("UPDATE inquiries SET contact_id = ? WHERE id = ?", (contact_id, inquiry_id))

    def complete(
        self,
        inquiry_id: str,
        *,
        outcome: Outcome,
        run_id: str,
        reviewer_summary: str,
        priority: Priority | None = None,
        service_codes: list[str] | None = None,
        sources: list[str] | None = None,
        draft_subject: str | None = None,
        draft_body: str | None = None,
    ) -> Inquiry:
        target = OUTCOME_TO_STATE[outcome]
        with self._tx() as c:
            current = State(c.execute("SELECT state FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()[0])
            check_transition(current, target)
            c.execute(
                """UPDATE inquiries SET state=?, outcome=?, run_id=?, reviewer_summary=?, priority=?,
                   service_codes=?, sources=?, draft_subject=?, draft_body=?, locked_until=NULL,
                   last_error=NULL WHERE id=?""",
                (
                    target.value, outcome.value, run_id, reviewer_summary,
                    priority.value if priority else None,
                    json.dumps(service_codes or []), json.dumps(sources or []),
                    draft_subject, draft_body, inquiry_id,
                ),
            )
            self._log(c, inquiry_id, current, target, "agent", outcome.value)
        return self.get(inquiry_id)

    def fail(self, inquiry_id: str, error: str, run_id: str | None = None) -> Inquiry:
        with self._tx() as c:
            current = State(c.execute("SELECT state FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()[0])
            check_transition(current, State.FAILED)
            c.execute(
                "UPDATE inquiries SET state=?, last_error=?, run_id=COALESCE(?, run_id), locked_until=NULL WHERE id=?",
                (State.FAILED.value, error[:2000], run_id, inquiry_id),
            )
            self._log(c, inquiry_id, current, State.FAILED, "system", error[:200])
        return self.get(inquiry_id)

    def review(self, inquiry_id: str, target: State, reviewer: str, note: str | None = None) -> Inquiry:
        """Human decision: APPROVED / REJECTED (and later HANDED_OFF)."""
        with self._tx() as c:
            current = State(c.execute("SELECT state FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()[0])
            check_transition(current, target)
            c.execute("UPDATE inquiries SET state=? WHERE id=?", (target.value, inquiry_id))
            self._log(c, inquiry_id, current, target, f"reviewer:{reviewer}", note)
        return self.get(inquiry_id)

    def transitions(self, inquiry_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT from_state, to_state, actor, note, at FROM transitions WHERE inquiry_id=? ORDER BY id",
            (inquiry_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- runs / traces ---------------------------------------------------

    def start_run(self, inquiry_id: str, model: str, prompt_version: str) -> str:
        run_id = str(uuid.uuid4())
        self._conn.execute(
            "INSERT INTO runs (id, inquiry_id, model, prompt_version, started_at) VALUES (?,?,?,?,?)",
            (run_id, inquiry_id, model, prompt_version, self._clock().isoformat()),
        )
        return run_id

    def add_step(
        self,
        run_id: str,
        idx: int,
        kind: str,
        name: str | None,
        input: Any,
        output: Any,
        ok: bool,
        latency_ms: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        self._conn.execute(
            """INSERT INTO run_steps (run_id, idx, kind, name, input, output, ok, latency_ms,
               input_tokens, output_tokens) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id, idx, kind, name, json.dumps(input, default=str), json.dumps(output, default=str),
                int(ok), latency_ms, input_tokens, output_tokens,
            ),
        )

    def end_run(
        self, run_id: str, *, end_reason: str, steps: int, input_tokens: int, output_tokens: int, cost_usd: float
    ) -> None:
        self._conn.execute(
            """UPDATE runs SET ended_at=?, end_reason=?, steps=?, input_tokens=?, output_tokens=?, cost_usd=?
               WHERE id=?""",
            (self._clock().isoformat(), end_reason, steps, input_tokens, output_tokens, cost_usd, run_id),
        )

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            raise KeyError(run_id)
        steps = self._conn.execute("SELECT * FROM run_steps WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        result = dict(run)
        result["trace"] = [
            {**dict(s), "input": json.loads(s["input"]), "output": json.loads(s["output"]), "ok": bool(s["ok"])}
            for s in steps
        ]
        return result

    # ---- helpers ---------------------------------------------------------

    def _log(
        self, c: sqlite3.Connection, inquiry_id: str, from_state: State | None, to_state: State, actor: str,
        note: str | None,
    ) -> None:
        c.execute(
            "INSERT INTO transitions (inquiry_id, from_state, to_state, actor, note, at) VALUES (?,?,?,?,?,?)",
            (inquiry_id, from_state.value if from_state else None, to_state.value, actor, note,
             self._clock().isoformat()),
        )

    @staticmethod
    def _row_to_inquiry(row: sqlite3.Row) -> Inquiry:
        data = dict(row)
        for f in _JSON_FIELDS:
            data[f] = json.loads(data[f])
        for f in _DT_FIELDS:
            if data[f]:
                data[f] = datetime.fromisoformat(data[f])
        return Inquiry.model_validate(data)
