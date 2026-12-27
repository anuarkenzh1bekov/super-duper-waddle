"""Persistence of questions and answers (table agent.hypothesis)."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from af_agent.planner import Answer
from af_common.db import Database
from af_common.ids import new_id


class HypothesisStore(Protocol):
    def create(self, match_id: str, question: str, run_id: str | None) -> str: ...
    def finish(self, hypothesis_id: str, answer: Answer) -> bool: ...
    def fail(self, hypothesis_id: str, code: str) -> bool: ...


class PgStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, match_id: str, question: str, run_id: str | None) -> str:
        hid = new_id()
        with self.db.tx() as conn:
            conn.execute("insert into agent.hypothesis (id, match_id, question, run_id) values (%s,%s,%s,%s)",
                         [hid, match_id, question, run_id])
        return str(hid)

    def finish(self, hypothesis_id: str, a: Answer) -> bool:
        """False if the question was closed before (restart, sweeper): then nothing is changed."""
        with self.db.tx() as conn:
            cur = conn.execute(
                "update agent.hypothesis set status=%s, kind=%s, verdict=%s, reason=%s, answer_text=%s,"
                " text_source=%s, answer_status=%s, assumptions=%s, warnings=%s, results=%s, error=%s, llm_calls=%s,"
                " finished_at=now() where id=%s and status='running'",
                [
                    "failed" if a.status == "error" else "done",
                    a.kind,
                    a.verdict,
                    a.reason,
                    a.text,
                    a.text_source,
                    a.status,
                    Jsonb(a.assumptions),
                    Jsonb(a.warnings),
                    Jsonb(a.results),
                    Jsonb(a.error) if a.error else None,
                    a.llm_calls,
                    hypothesis_id,
                ],
            )
            return cur.rowcount == 1

    def fail(self, hypothesis_id: str, code: str) -> bool:
        with self.db.tx() as conn:
            cur = conn.execute(
                "update agent.hypothesis set status='failed', answer_status='error', error=%s,"
                " finished_at=now() where id=%s and status='running'",
                [Jsonb({"code": code}), hypothesis_id],
            )
            return cur.rowcount == 1

    def fail_stale(self, older_than_s: float) -> int:
        """Close questions that nobody works on any more: a restart loses the work in progress."""
        with self.db.tx() as conn:
            return conn.execute(
                "update agent.hypothesis set status='failed', answer_status='error', finished_at=now(),"
                " error='{\"code\": \"agent_restarted\"}' where status='running'"
                " and created_at <= now() - make_interval(secs => %s)", [older_than_s]).rowcount


@dataclasses.dataclass
class MemoryStore:
    rows: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)

    def create(self, match_id: str, question: str, run_id: str | None) -> str:
        hid = str(uuid.uuid4())
        self.rows[hid] = {"match_id": match_id, "question": question, "status": "running"}
        return hid

    def finish(self, hypothesis_id: str, answer: Answer) -> bool:
        if self.rows[hypothesis_id]["status"] != "running":
            return False
        self.rows[hypothesis_id].update(status="failed" if answer.status == "error" else "done",
                                        answer=dataclasses.asdict(answer))
        return True

    def fail(self, hypothesis_id: str, code: str) -> bool:
        if self.rows[hypothesis_id]["status"] != "running":
            return False
        self.rows[hypothesis_id].update(status="failed", error={"code": code})
        return True
