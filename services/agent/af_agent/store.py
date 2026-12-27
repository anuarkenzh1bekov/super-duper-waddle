"""Persistence of questions and answers (table agent.hypothesis).

The role of the agent sees and changes only questions about the match in the scope of the transaction, and only while they are
open. So every write names its match.
"""

from __future__ import annotations

from typing import Protocol

from psycopg.types.json import Jsonb

from af_agent.planner import Answer
from af_common.db import Database, one
from af_common.ids import new_id


class HypothesisStore(Protocol):
    def create(self, match_id: str, question: str, run_id: str | None, hypothesis_id: str | None = None) -> str | None: ...
    def finish(self, match_id: str, hypothesis_id: str, answer: Answer) -> bool: ...
    def fail(self, match_id: str, hypothesis_id: str, code: str) -> bool: ...


class PgStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, match_id: str, question: str, run_id: str | None, hypothesis_id: str | None = None) -> str | None:
        """The id of the stored question. None: there is a question with ``hypothesis_id`` already."""
        hid = hypothesis_id or str(new_id())
        with self.db.tx([match_id]) as conn:
            cur = conn.execute("insert into agent.hypothesis (id, match_id, question, run_id) values (%s,%s,%s,%s)"
                               " on conflict (id) do nothing", [hid, match_id, question, run_id])
            return hid if cur.rowcount == 1 else None

    def finish(self, match_id: str, hypothesis_id: str, a: Answer) -> bool:
        """False if the question was closed before (restart, sweeper): then nothing is changed."""
        with self.db.tx([match_id]) as conn:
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

    def fail(self, match_id: str, hypothesis_id: str, code: str) -> bool:
        with self.db.tx([match_id]) as conn:
            cur = conn.execute(
                "update agent.hypothesis set status='failed', answer_status='error', error=%s,"
                " finished_at=now() where id=%s and status='running'",
                [Jsonb({"code": code}), hypothesis_id],
            )
            return cur.rowcount == 1

    def fail_stale(self, older_than_s: float) -> int:
        """Close questions that nobody works on any more: a restart loses the work in progress."""
        with self.db.tx() as conn:
            return one(conn.execute("select agent.close_stale(%s) as n", [older_than_s]))["n"]
