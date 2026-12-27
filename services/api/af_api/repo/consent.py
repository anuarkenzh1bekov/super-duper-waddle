from __future__ import annotations

from typing import Any
from uuid import UUID

from af_common.db import Conn, one


def add(conn: Conn, match_id: UUID, *, terms_version: str, scope: list[str], accepted_by: str, guardian_consent: bool,
        has_minors: bool, note: str | None) -> None:
    conn.execute("insert into core.consent_record (match_id, terms_version, scope, accepted_by, guardian_consent,"
                 " has_minors, note) values (%s,%s,%s,%s,%s,%s,%s)",
                 [match_id, terms_version, scope, accepted_by, guardian_consent, has_minors, note])


def names_minors(conn: Conn, match_id: UUID) -> bool:
    """Whether any consent of the match says that players are under 18. They are, whatever a later record leaves out."""
    return conn.execute("select 1 from core.consent_record where match_id=%s and has_minors limit 1",
                        [match_id]).fetchone() is not None


def valid_scope(conn: Conn, match_id: UUID) -> list[str]:
    """What the recorded consents allow now, without those that were taken back."""
    return one(conn.execute("select core.consent_scope(%s) as s", [match_id]))["s"]


def withdraw(conn: Conn, match_id: UUID, *, scope: list[str], requested_by: str, note: str | None,
             actor: str) -> dict[str, Any]:
    """Cancels active runs and closes share links when processing is no longer allowed. Writes the audit log itself."""
    return one(conn.execute("select core.withdraw_consent(%s,%s,%s,%s,%s) as r",
                            [match_id, scope, requested_by, note, actor]))["r"]


def records(conn: Conn, match_id: UUID) -> list[Any]:
    return conn.execute("select id, scope, terms_version, accepted_by, guardian_consent, has_minors, note, accepted_at"
                        " from core.consent_record where match_id=%s order by id", [match_id]).fetchall()


def withdrawals(conn: Conn, match_id: UUID) -> list[Any]:
    return conn.execute("select id, scope, last_consent_id, requested_by, note, author, withdrawn_at"
                        " from core.consent_withdrawal where match_id=%s order by id", [match_id]).fetchall()
