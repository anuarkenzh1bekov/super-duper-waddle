from __future__ import annotations

from uuid import UUID

from af_common.db import Conn, Row

_COLS = ("id, match_id, question, status, kind, verdict, reason, answer_text, text_source, answer_status,"
         " assumptions, warnings, error, llm_calls, created_at, finished_at")


def get(conn: Conn, hypothesis_id: UUID) -> Row | None:
    return conn.execute(f"select {_COLS}, results from agent.hypothesis where id=%s", [hypothesis_id]).fetchone()


def of_match(conn: Conn, match_id: UUID) -> list[Row]:
    return conn.execute(f"select {_COLS} from agent.hypothesis where match_id=%s"
                        " order by created_at desc limit 100", [match_id]).fetchall()
